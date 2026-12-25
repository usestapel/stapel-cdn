"""A deletion is confirmed only against the storage the files are served from.

``served`` and ``elsewhere`` are two media roots: a process that has the volume
and one that does not. The rows are one database.
"""
import json
import logging
import os
import shutil
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.checks import ERROR, WARNING, run_checks
from django.core.files.storage import InMemoryStorage
from django.core.management import CommandError, call_command

from stapel_cdn import collection
from stapel_cdn.collection import collect_released
from stapel_cdn.gdpr import CDNGDPRProvider, MediaErasureIncomplete
from stapel_cdn.models import ErasedUpload, File, PendingErasure, Video
from stapel_cdn.services import sweep_unclaimed
from stapel_cdn.tests.test_collection import (  # noqa: F401
    HASH, MODELS, TTL, age, claim, exists, files_under, release, released, store, user,
)
from stapel_cdn.tests.test_marks import ask, commit, receipts  # noqa: F401

pytestmark = pytest.mark.django_db
MARKER = ".stapel-cdn-storage"


@pytest.fixture(autouse=True)
def _fresh_process():
    try:
        from stapel_cdn import storage_identity
    except ImportError:
        yield
        return
    for memory in (storage_identity._reported, storage_identity._settled, storage_identity._tried):
        memory.clear()
    yield


@pytest.fixture
def served(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path / "served")
    return tmp_path / "served"


@pytest.fixture
def elsewhere(settings, served, tmp_path):
    """Call it to become the other process; call with True to come back."""
    other = tmp_path / "elsewhere"
    other.mkdir()

    def go(back=False):
        settings.MEDIA_ROOT = str(served if back else other)

    return go


def held(caplog):
    return [r for r in caplog.records if r.levelno == logging.ERROR
            and "reason=storage_not_verified" in r.getMessage()]


class TestWithoutTheStorage:
    @pytest.mark.parametrize("prefix", list(MODELS))
    def test_an_erasure_keeps_the_row_until_the_files_are_gone(
        self, prefix, served, elsewhere, commit, receipts, caplog,  # noqa: F811
    ):
        owner = user()
        row = store(prefix, owner=owner)
        before = files_under(served)
        elsewhere()
        commit(ask, owner)
        assert exists(row) and files_under(served) == before
        assert receipts() == []
        assert ErasedUpload.objects.count() == PendingErasure.objects.count() == 1
        (line,) = held(caplog)
        assert f"{MODELS[prefix].__name__} {row.pk} " in line.getMessage()
        assert "cv" not in line.getMessage() and owner.username != "" and str(owner.pk) not in line.getMessage()

        elsewhere(back=True)
        commit(collect_released)
        assert not exists(row) and files_under(served) == []
        (receipt,) = receipts()
        assert receipt["counts"]["objects_removed"] == 1
        assert not PendingErasure.objects.exists()
        commit(collect_released)
        assert len(receipts()) == 1

    @pytest.mark.parametrize("prefix", list(MODELS))
    def test_the_last_release_keeps_the_row_until_the_files_are_gone(
        self, prefix, served, elsewhere, commit, receipts,  # noqa: F811
    ):
        owner = user()
        row = store(prefix, owner=owner)
        claim(f"{prefix}/{HASH}")
        commit(ask, owner)
        before = files_under(served)
        elsewhere()
        commit(release, f"{prefix}/{HASH}")
        assert exists(row) and files_under(served) == before and receipts() == []

        elsewhere(back=True)
        commit(collect_released)
        assert not exists(row) and files_under(served) == [] and len(receipts()) == 1

    def test_the_repeated_request_finishes_it_too(self, served, elsewhere, commit, receipts):  # noqa: F811
        owner = user()
        row = store(owner=owner)
        elsewhere()
        commit(ask, owner)
        assert exists(row)
        elsewhere(back=True)
        commit(ask, owner)
        assert not exists(row) and files_under(served) == []
        assert [r["counts"]["objects_removed"] for r in receipts()] == [1]

    def test_the_collector(self, served, elsewhere):
        row = released()
        elsewhere()
        report = collect_released()
        assert (report["objects_removed"], report["failed"], report["remaining"]) == (0, 1, 1)
        assert report["deferred"] == 1
        row.refresh_from_db()
        assert row.deleting_since is None and files_under(served)
        assert collection.deletes_deferred() == 0  # it may still be claimed
        elsewhere(back=True)
        assert collect_released()["objects_removed"] == 1
        assert files_under(served) == []

    def test_the_sweep(self, served, elsewhere):
        row = store()
        age(row, 24 * 60)
        elsewhere()
        report = sweep_unclaimed()
        assert (report["objects_removed"], report["stranded"]) == (0, 1)
        assert exists(row) and files_under(served)

    def test_a_file_erasure(self, served, elsewhere):
        from stapel_cdn.erasure import erase

        row = store()
        elsewhere()
        with pytest.raises(MediaErasureIncomplete) as caught:
            erase("file", f"file/{HASH}")
        assert caught.value.reason == "storage_not_verified"
        assert exists(row) and files_under(served)

    def test_the_provider_names_the_reason(self, served, elsewhere):
        """In process the orchestrator records ``media:<class of the exception>``."""
        owner = user()
        store(owner=owner)
        elsewhere()
        with pytest.raises(MediaErasureIncomplete) as caught:
            CDNGDPRProvider().delete(owner.pk)
        assert type(caught.value).__name__ == "StorageNotVerified"
        assert "storage_not_verified" in str(caught.value) and "cv.pdf" not in str(caught.value)

    def test_the_grace_period_purge_does_not_stop_the_consumer(self, served, elsewhere):
        from unittest.mock import MagicMock

        from stapel_cdn.actions import handle_user_deletion_initiated

        owner = user()
        row = store(owner=owner)
        elsewhere()
        handle_user_deletion_initiated(MagicMock(payload={"user_id": str(owner.pk)}))
        assert exists(row) and files_under(served)

    def test_another_volume_with_files_of_its_own(self, served, elsewhere, commit, receipts):  # noqa: F811
        """Marked storage, and a process that stores imports on its own disk."""
        owner = user()
        row = store(owner=owner)
        others = [store(file_hash=f"{i:064d}") for i in range(3)]
        self._state()
        elsewhere()
        store(file_hash="e" * 64, name="import.pdf")
        commit(ask, owner)
        assert exists(row) and os.path.exists(served / row.original.name) and receipts() == []
        assert all(os.path.exists(served / o.original.name) for o in others)

    @staticmethod
    def _state():
        from stapel_cdn.storage import cdn_storage
        from stapel_cdn.storage_identity import state

        return state(cdn_storage)

    def test_a_copy_of_the_file_elsewhere_is_not_the_served_one(self, served, elsewhere, tmp_path):
        row = released()
        assert self._state() == "verified"
        shutil.copytree(served, tmp_path / "elsewhere", dirs_exist_ok=True)
        os.unlink(tmp_path / "elsewhere" / "private" / MARKER)
        elsewhere()
        assert collect_released()["deferred"] == 1
        assert exists(row) and files_under(tmp_path / "elsewhere") == files_under(served) != []

    def test_an_unmounted_volume(self, served, elsewhere):
        """The same process, after the volume went away."""
        row = released()
        assert self._state() == "verified"
        os.rename(served, f"{served}-away")
        os.mkdir(served)
        assert collect_released()["deferred"] == 1 and exists(row)

    def test_an_object_is_reported_once(self, served, elsewhere, caplog):
        released()
        elsewhere()
        collect_released()
        collect_released()
        assert len(held(caplog)) == 1


class TestTheMarker:
    def _state(self):
        return TestWithoutTheStorage._state()

    def test_appears_by_itself_where_the_files_are(self, served, elsewhere):
        """An upgraded deployment: files, and no marker yet."""
        for i in range(3):
            store(file_hash=f"{i:064d}")
        assert not os.path.exists(served / "private" / MARKER)
        elsewhere()
        assert self._state() == "unpinned"
        elsewhere(back=True)
        assert self._state() == "verified" and os.path.exists(served / "private" / MARKER)
        elsewhere()
        assert self._state() == "mismatch"

    def test_an_upload_writes_it(self, served, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            store()
            store("avatar")
        assert os.path.exists(served / "private" / MARKER) and os.path.exists(served / MARKER)
        assert not os.path.exists(served / "protected")

    def test_an_upload_does_not_fail_over_it(self, served, django_capture_on_commit_callbacks):
        with patch("stapel_cdn.storage_identity.storages", side_effect=RuntimeError):
            with django_capture_on_commit_callbacks(execute=True):
                row = store()
        assert exists(row)

    def test_an_interrupted_marking_is_finished(self, served):
        """The id is committed first: whatever file it left is known."""
        from stapel_cdn.models import StorageIdentity

        store()
        with patch("stapel_cdn.storage_identity._write", side_effect=OSError):
            assert self._state() == "unreadable"
        assert self._state() == "verified"
        StorageIdentity.objects.update(trees=[])
        assert self._state() == "verified"
        assert StorageIdentity.objects.get().trees == ["private/"]

    def test_none_is_written_inside_a_transaction(self, served, monkeypatch):
        from stapel_cdn import storage_identity

        store()
        monkeypatch.setattr(storage_identity, "_may_pin", lambda: False)
        assert self._state() == "unpinned" and not os.path.exists(served / "private" / MARKER)

    def test_not_where_most_files_are_missing(self, served):
        rows = [store(file_hash=f"{i:064d}") for i in range(5)]
        for row in rows[:3]:
            os.unlink(row.original.path)
        assert self._state() == "unpinned"

    def test_before_there_is_one_a_file_seen_and_then_gone_is_enough(self, served):
        """And one that was missing to begin with is not."""
        rows = [released(file_hash=f"{i:064d}") for i in range(5)]
        for row in rows[:4]:
            os.unlink(row.original.path)
        report = collect_released()
        assert not exists(rows[4])
        assert report["deferred"] == 4 and all(exists(r) for r in rows[:4])

    def test_a_file_lost_long_ago_holds_nothing_up_once_the_storage_is_known(self, served):
        store(file_hash="1" * 64)
        row = released()
        os.unlink(row.original.path)
        assert collect_released()["objects_removed"] == 1 and not exists(row)

    def test_a_failed_commit_is_finished_by_the_next_run(self, served, commit, receipts):  # noqa: F811
        from stapel_cdn import erasure

        owner = user()
        row = store(owner=owner)
        real = erasure._unlink

        def then_lost(*args):
            real(*args)
            raise OSError("connection lost")

        with patch("stapel_cdn.erasure._unlink", then_lost), pytest.raises(OSError):
            commit(ask, owner)
        assert exists(row) and not os.path.exists(row.original.path)
        commit(ask, owner)
        assert not exists(row) and len(receipts()) == 1

    def test_a_row_without_a_file(self, served, elsewhere):
        """Nothing was ever stored, so nothing has to be found."""
        row = File.objects.create(file_hash=HASH, original_filename="x", file_extension=".x", original_size=1)
        age(row, 24 * 60)
        elsewhere()
        assert sweep_unclaimed()["objects_removed"] == 1 and not exists(row)


class TestVideoInAnotherStorage:
    @pytest.fixture
    def remote(self, served):
        storage = InMemoryStorage()
        with patch.object(Video._meta.get_field("original"), "storage", storage):
            yield storage

    def _released(self):
        return released("video", name="clip.mp4")

    def test_deleted_when_seen(self, remote):
        row = self._released()
        assert remote.exists(row.original.name)
        assert collect_released()["objects_removed"] == 1
        assert not remote.exists(row.original.name)

    def test_kept_when_that_storage_is_not_the_one(self, remote):
        row = self._released()
        with patch.object(Video._meta.get_field("original"), "storage", InMemoryStorage()):
            assert collect_released()["deferred"] == 1
        assert exists(row) and remote.exists(row.original.name)

    def test_kept_when_it_does_not_answer(self, remote):
        row = self._released()
        with patch.object(remote, "exists", side_effect=ConnectionError):
            assert collect_released()["deferred"] == 1
        assert exists(row)


class TestTheLogLine:
    def test_names_the_objects_and_their_number(self, served, commit, receipts, caplog):  # noqa: F811
        caplog.set_level(logging.INFO, logger="stapel_cdn")
        owner = user()
        rows = [store(owner=owner, file_hash=f"{i:064d}", name=f"secret{i}.pdf") for i in range(3)]
        for row in rows[1:]:
            claim(f"file/{row.file_hash}")
        commit(ask, owner)
        for row in rows[1:]:
            commit(release, f"file/{row.file_hash}")
        (line,) = [r.getMessage() for r in caplog.records if "erasure completed" in r.getMessage()]
        assert "3 object(s) removed" in line
        assert all(f"file {row.pk}" in line for row in rows)
        assert "secret" not in line and str(owner.pk) not in line and "removed" not in receipts()[0]["counts"]


class TestProbe:
    def _run(self, *args):
        out = StringIO()
        try:
            call_command("cdn_probe_storage", "--json", *args, stdout=out)
        except CommandError as exc:
            assert "storage_not_verified" in str(exc)
        return json.loads(out.getvalue())

    def test_a_deployment_without_files(self, served):
        report = self._run()
        assert report["ok"] and report["storages"]["media"] == {"state": "empty", "writable": True}

    def test_both_processes(self, served, elsewhere, commit):  # noqa: F811
        owner = user()
        store(owner=owner)
        report = self._run()
        assert report["ok"] and report["storages"] == {
            "media": {"state": "empty", "writable": True},
            "media/private": {"state": "verified", "writable": True},
            "media/protected": {"state": "empty", "writable": None},
        }
        assert (report["deletes_deferred"], report["erasures_open"]) == (0, 0)
        elsewhere()
        commit(ask, owner)
        report = self._run()
        assert not report["ok"] and report["storages"]["media/private"]["state"] == "mismatch"
        assert (report["deletes_deferred"], report["erasures_open"]) == (1, 1)
        assert sorted(os.listdir(served)) == ["private"]  # nothing of the probe is left
        assert sorted(os.listdir(served / "private")) == [MARKER, "file"]

    def test_not_writable(self, served):
        store()
        with patch("stapel_cdn.storage.OverwriteStorage._save", side_effect=PermissionError):
            assert self._run()["storages"]["media"]["writable"] is False

    def test_files_that_come_with_a_container_mark_nothing(
        self, served, elsewhere, tmp_path, commit, receipts, monkeypatch,  # noqa: F811
    ):
        """The volume is empty at first; the container without it has a public file."""
        assert self._run()["storages"]["media"]["state"] == "empty"
        (tmp_path / "elsewhere" / "defaults").mkdir()
        (tmp_path / "elsewhere" / "defaults" / "avatar.png").touch()
        elsewhere()
        assert self._run()["storages"]["media"]["state"] == "empty"
        elsewhere(back=True)
        owner = user()
        row = store("avatar", owner=owner)
        assert self._run()["storages"]["media"]["state"] == "verified"
        elsewhere()
        assert self._run()["storages"]["media"]["state"] == "mismatch"
        commit(ask, owner)
        assert exists(row) and files_under(served) and receipts() == []
        elsewhere(back=True)
        assert self._run()["ok"]
        monkeypatch.setattr("sys.argv", ["manage.py", "check"])
        assert "stapel_cdn.storage.W026" not in [m.id for m in run_checks(databases=["default"])]
        commit(collect_released)
        assert not exists(row) and len(receipts()) == 1

    def test_adopt(self, served, elsewhere, tmp_path):
        store()
        assert self._run()["ok"]
        elsewhere()
        with pytest.raises(CommandError, match="not adopted"):
            call_command("cdn_probe_storage", "--adopt")
        shutil.copytree(served / "private", tmp_path / "elsewhere" / "private")
        os.unlink(tmp_path / "elsewhere" / "private" / MARKER)
        assert not self._run()["ok"]
        assert self._run("--adopt")["ok"]
        elsewhere(back=True)
        assert self._run()["storages"]["media/private"]["state"] == "mismatch"

    def test_most_files_are_lost(self, served, elsewhere, commit, receipts):  # noqa: F811
        """No marker, and an erasure of a file that is not there."""
        owner = user()
        rows = [store(file_hash=f"{i:064d}", owner=owner if i == 0 else None) for i in range(14)]
        for row in rows[:10]:
            os.unlink(row.original.path)
        commit(ask, owner)
        report = self._run()
        assert not report["ok"] and report["erasures_open"] == 1 and receipts() == []
        with pytest.raises(CommandError, match="--assert-serving-volume"):
            call_command("cdn_probe_storage", "--adopt")
        report = self._run("--adopt", "--assert-serving-volume")
        assert report["ok"] and report["sampled"] == {"present": 4, "of": 13}
        commit(collect_released)
        assert not exists(rows[0]) and len(receipts()) == 1
        assert self._run()["ok"] and self._run()["erasures_open"] == 0
        with pytest.raises(CommandError, match="--sole-database"):
            call_command("cdn_audit_orphans", "--claims-since", "2020-01-01T00:00:00Z", "--delete-rowless")

    def test_the_adoption_says_how_many_files_are_here(self, served, elsewhere):
        for i in range(3):
            store(file_hash=f"{i:064d}")
        elsewhere()
        out = StringIO()
        call_command("cdn_probe_storage", "--adopt", "--assert-serving-volume", stdout=out)
        lines = out.getvalue().splitlines()
        assert "0 of 3 sampled files are here" in lines
        assert "media/private: 0 of 3 sampled files are here" in lines

    def test_the_assertion_belongs_to_the_adoption(self, served):
        with pytest.raises(CommandError, match="--adopt"):
            call_command("cdn_probe_storage", "--assert-serving-volume")

    def test_another_tree_is_not_adopted(self, served):
        store("avatar")
        store()
        assert self._run()["ok"]
        shutil.copy(served / "private" / MARKER, served / MARKER)
        assert self._run()["storages"]["media"]["state"] == "mismatch"
        with pytest.raises(CommandError, match="written for media/private"):
            call_command("cdn_probe_storage", "--adopt", "--assert-serving-volume")

    def test_trees_of_two_storages_are_not_adopted(self, served):
        store("avatar")
        store()
        (served / MARKER).write_text("ab" * 16 + " media")
        (served / "private" / MARKER).write_text("cd" * 16 + " media/private")
        with pytest.raises(CommandError, match="different storages"):
            call_command("cdn_probe_storage", "--adopt", "--assert-serving-volume")


class TestTrees:
    """The private and the protected prefix may be volumes of their own."""

    @pytest.fixture
    def without(self, served):
        """Take one tree away, as in a process that mounts only the root."""
        def take(prefix, back=False):
            here, away = served / prefix, served.parent / f"{prefix}-volume"
            os.rename(*((away, here) if back else (here, away)))
        return take

    def test_a_private_file_needs_the_private_tree(self, served, without, commit, receipts, caplog):  # noqa: F811
        owner = user()
        store("avatar", file_hash="1" * 64)
        row = store(owner=owner)
        call_command("cdn_probe_storage", stdout=StringIO())
        assert os.path.exists(served / MARKER)
        without("private")
        commit(ask, owner)
        assert exists(row) and receipts() == []
        assert "media/private storage: mismatch" in held(caplog)[0].getMessage()
        with pytest.raises(CommandError, match="storage_not_verified"):
            call_command("cdn_probe_storage", stdout=StringIO())
        without("private", back=True)
        commit(collect_released)
        assert not exists(row) and len(receipts()) == 1 and len(files_under(served)) == 1

    def test_a_public_object_does_not_need_it(self, served, without):
        store()
        row = released("avatar", name="p.jpg", file_hash="1" * 64)
        call_command("cdn_probe_storage", stdout=StringIO())
        without("private")
        assert collect_released()["objects_removed"] == 1 and not exists(row)

    @pytest.mark.parametrize("missing", ["", "protected"])
    def test_a_marked_image_needs_the_public_and_the_protected_tree(self, served, without, missing):
        """Its original is in one of them, its renditions are in the other."""
        from stapel_cdn.models import Image

        row = released("avatar", name="p.jpg")
        name = f"protected/avatar/{HASH}/p.jpg"
        os.makedirs((served / name).parent)
        os.rename(row.original.path, served / name)
        (served / "avatar" / HASH / "64.webp").write_bytes(b"x")
        Image.objects.update(original=name, is_processed=True)
        call_command("cdn_probe_storage", stdout=StringIO())
        if missing:
            without(missing)
        else:
            without("avatar")
            os.unlink(served / MARKER)
        assert collect_released()["deferred"] == 1 and exists(row)
        without(missing or "avatar", back=True)
        if not missing:
            call_command("cdn_probe_storage", "--adopt", stdout=StringIO())
        assert collect_released()["objects_removed"] == 1 and files_under(served) == []

    def test_before_there_is_a_marker_too(self, served, without):
        """The root was never marked: no process has found the private files."""
        store("avatar", file_hash="1" * 64)
        rows = [released(file_hash=f"{i:064d}") for i in range(3)]
        without("private")
        assert collect_released()["deferred"] == 3 and all(map(exists, rows))
        without("private", back=True)
        assert collect_released()["objects_removed"] == 3

    def test_an_empty_tree_blocks_nothing(self, served):
        row = released("avatar", name="p.jpg")
        assert collect_released()["objects_removed"] == 1 and not exists(row)

    def test_a_prefix_that_was_configured_before(self, served, settings, without):
        row = released()
        call_command("cdn_probe_storage", stdout=StringIO())
        settings.STAPEL_CDN = {**getattr(settings, "STAPEL_CDN", {}), "PRIVATE_MEDIA_PREFIX": "closed"}
        without("private")
        assert collect_released()["deferred"] == 1 and exists(row)


def test_a_receipt_that_was_not_sent_follows(served, commit, receipts):  # noqa: F811
    """The process stopped between the deletion of the row and the receipt."""
    owner = user()
    row = store(owner=owner)
    with patch("stapel_cdn.marks.settle"):
        commit(ask, owner)
    assert not exists(row) and receipts() == [] and PendingErasure.objects.exists()
    commit(collect_released, dry_run=True)
    assert receipts() == []
    commit(collect_released)
    assert len(receipts()) == 1 and not PendingErasure.objects.exists()


class TestChecks:
    def _found(self, check_id, databases=None):
        return [m for m in run_checks(databases=databases) if m.id == check_id]

    def test_e006(self, settings, tmp_path):
        assert self._found("stapel_cdn.storage.E006") == []
        settings.MEDIA_ROOT = ""
        assert [m.level for m in self._found("stapel_cdn.storage.E006")] == [ERROR]
        assert self._found("stapel_cdn.storage.W027") == []

    @pytest.mark.parametrize("name", ["a-file", "missing"])
    def test_w027(self, settings, tmp_path, name):
        settings.MEDIA_ROOT = str(tmp_path)
        assert self._found("stapel_cdn.storage.W027") == []
        (tmp_path / "a-file").write_text("")
        settings.MEDIA_ROOT = str(tmp_path / name)
        assert [m.level for m in self._found("stapel_cdn.storage.W027")] == [WARNING]
        assert self._found("stapel_cdn.storage.E006") == []

    @pytest.mark.parametrize("command,kwargs,fires", [
        ("consume_cdn_events", {}, True), ("consume_actions", {}, True), ("serve_functions", {}, True),
        ("check", {"databases": ["default"]}, True),
        ("check", {}, False), ("migrate", {"databases": ["default"]}, False),
    ])
    def test_w026(self, served, elsewhere, monkeypatch, caplog, command, kwargs, fires):
        store()
        TestWithoutTheStorage._state()
        monkeypatch.setattr("sys.argv", ["manage.py", command])
        assert self._found("stapel_cdn.storage.W026", **kwargs) == []
        elsewhere()
        messages = self._found("stapel_cdn.storage.W026", **kwargs)
        assert [m.level for m in messages] == ([WARNING] if fires else [])
        assert bool(held(caplog)) is fires

    def test_w026_names_the_command_for_an_unpinned_tree(self, served, elsewhere, monkeypatch):
        monkeypatch.setattr("sys.argv", ["manage.py", "check"])
        store()
        elsewhere()
        (message,) = self._found("stapel_cdn.storage.W026", databases=["default"])
        assert "--adopt --assert-serving-volume" in message.hint

    def test_a_starting_worker_says_so_and_goes_on(self, served, elsewhere, caplog):
        from stapel_cdn.storage_identity import on_worker_ready

        store()
        TestWithoutTheStorage._state()
        on_worker_ready()
        assert not held(caplog)
        elsewhere()
        on_worker_ready()
        assert len(held(caplog)) == 1
