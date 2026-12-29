"""An object its uploader released is deleted after a grace period; one that
nothing ever claimed is not (``stapel_cdn.collection``). Whose release counts is
tested in ``test_claim_owners``."""
import hashlib
import json
import os
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.files.base import ContentFile
from django.core.management import CommandError, call_command
from django.utils import timezone
from stapel_core.django.users.models import User

from stapel_cdn import collection
from stapel_cdn.collection import collect_released
from stapel_cdn.conf import cdn_settings
from stapel_cdn.gdpr import MediaErasureIncomplete
from stapel_cdn.models import Audio, File, Image, Video
from stapel_cdn.services import ImageProcessingService, apply_ref_sync
from stapel_cdn.storage import OverwriteStorage

pytestmark = pytest.mark.django_db

HASH = "c" * 64
TTL = cdn_settings.RELEASED_TTL_HOURS
MODELS = {"avatar": Image, "video": Video, "file": File, "audio": Audio}


@pytest.fixture(autouse=True)
def media_root(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path / "media")
    return tmp_path / "media"


def user(name="u"):
    return User.objects.get_or_create(username=name, defaults={"email": f"{name}@example.com"})[0]


def store(prefix="file", file_hash=HASH, name="cv.pdf", owner=None, data=b"bytes", **fields):
    model = MODELS[prefix]
    if model is Image:
        fields = {"type": "avatar", "original_width": 1, "original_height": 1, **fields}
    with patch("stapel_cdn.tasks.process_image_async"):
        return model.objects.create(
            file_hash=file_hash, original_filename=name,
            file_extension=os.path.splitext(name)[1], original=ContentFile(data, name=name),
            original_size=len(data), uploaded_by=owner, **fields,
        )


def claim(ref, entity=1, owner=None):
    declared = {} if owner is None else {"owner_id": owner.pk}
    assert apply_ref_sync("chat", "message", str(entity), [], [ref], **declared)["added"] == 1


def release(ref, entity=1):
    return apply_ref_sync("chat", "message", str(entity), [ref], [])


def age(row, hours):
    type(row).objects.filter(pk=row.pk).update(
        unreferenced_since=timezone.now() - timedelta(hours=hours)
    )


def exists(row):
    return type(row).objects.filter(pk=row.pk).exists()


def files_under(root):
    """Media files; not the storage's marker (``storage_identity.MARKER_NAME``)."""
    return sorted(
        os.path.relpath(os.path.join(d, f), root)
        for d, _s, names in os.walk(root) for f in names if f != ".stapel-cdn-storage"
    )


def released(prefix="file", owner="u", **kw):
    """Claimed and released by its uploader, longer ago than the TTL. With
    ``owner=None``, by one whose user row is gone since."""
    who = user(owner) if isinstance(owner, str) else owner or user("gone")
    row = store(prefix, owner=who, **kw)
    claim(f"{prefix}/{row.file_hash}", owner=who)
    release(f"{prefix}/{row.file_hash}")
    age(row, TTL + 1)
    if owner is None:
        type(row).objects.filter(pk=row.pk).update(uploaded_by=None)
        row.refresh_from_db()
    return row


class TestCollect:
    @pytest.mark.parametrize("prefix", list(MODELS))
    def test_released_goes_after_the_grace_period_and_not_before(self, prefix, media_root):
        row = store(prefix, owner=user())
        claim(f"{prefix}/{HASH}", owner=user())
        row.refresh_from_db()
        assert row.released_at is None and row.unreferenced_since is None
        release(f"{prefix}/{HASH}")
        row.refresh_from_db()
        assert row.released_at is not None

        age(row, TTL - 1)
        assert collect_released()["candidates"] == 0
        assert exists(row) and os.path.exists(row.original.path)

        age(row, TTL + 1)
        report = collect_released()
        assert (report["objects_removed"], report["blobs_unlinked"], report["remaining"]) == (1, 1, 0)
        assert not exists(row) and files_under(media_root) == []
        assert collect_released()["candidates"] == 0

    def test_every_rendition_goes_too(self, media_root):
        from stapel_cdn.tests.test_erasure_renditions import _jpeg

        row = store("avatar", name="pic.jpg", data=_jpeg(), owner=user())
        ImageProcessingService.process_image(row)
        assert len(files_under(media_root)) > 1
        claim(f"avatar/{HASH}", owner=user())
        release(f"avatar/{HASH}")
        age(row, TTL + 1)
        collect_released()
        assert files_under(media_root) == []

    def test_one_of_two_references_released(self):
        row = store()
        claim(f"file/{HASH}", 1)
        claim(f"file/{HASH}", 2)
        release(f"file/{HASH}", 1)
        row.refresh_from_db()
        assert row.released_at is None
        age(row, TTL * 10)
        collect_released()
        assert exists(row)

    def test_referenced_again_within_the_grace_period_stays(self):
        row = store()
        claim(f"file/{HASH}", 1)
        release(f"file/{HASH}", 1)
        claim(f"file/{HASH}", 2)
        row.refresh_from_db()
        assert row.released_at is None and row.unreferenced_since is None
        collect_released(now=timezone.now() + timedelta(days=1000))
        assert exists(row)

    def test_a_reference_that_lands_after_the_selection(self):
        """The collector asks again under the lock."""
        row = released()
        real = collection._in_batches

        def late(rows):
            for found in real(rows):
                claim(f"file/{HASH}", 2)
                yield found

        with patch("stapel_cdn.collection._in_batches", late):
            report = collect_released()
        assert (report["candidates"], report["objects_removed"]) == (1, 0)
        assert exists(row) and os.path.exists(row.original.path)

    @pytest.mark.parametrize("prefix", list(MODELS))
    def test_never_claimed_is_never_touched(self, prefix):
        row = store(prefix)
        age(row, 24 * 3650)
        report = collect_released(now=timezone.now() + timedelta(days=3650))
        assert report["candidates"] == 0
        assert exists(row) and os.path.exists(row.original.path)

    def test_a_release_recorded_by_the_previous_version_restarts_the_clock(self):
        """It restamps ``unreferenced_since`` and leaves ``released_at`` alone."""
        row = released()
        File.objects.filter(pk=row.pk).update(
            released_at=timezone.now() - timedelta(days=400), unreferenced_since=timezone.now()
        )
        assert collect_released()["candidates"] == 0

class TestReuse:
    """The bytes are asked for again when their row is about to be collected."""

    def test_an_upload_of_the_same_bytes_restarts_the_clock(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from rest_framework.test import APIClient

        data = b"%PDF-1.4 the same document"
        owner = user()
        row = released(file_hash=hashlib.sha256(data).hexdigest(), data=data, owner=owner)
        client = APIClient()
        client.force_authenticate(owner)
        response = client.post(
            "/cdn/api/v1/upload/file/",
            {"file": SimpleUploadedFile("cv.pdf", data, content_type="application/pdf")},
        )
        assert response.status_code == 200, response.content
        assert collect_released()["candidates"] == 0
        assert exists(row)

    def test_a_row_deleted_meanwhile_is_not_reused(self):
        from stapel_cdn.ownership import still_there

        row = File.objects.get(pk=released().pk)
        collect_released()
        assert still_there(row) is None

    def test_an_object_nothing_claimed_keeps_its_clock(self):
        from stapel_cdn.ownership import still_there

        row = store()
        age(row, 40)
        before = File.objects.get(pk=row.pk).unreferenced_since
        assert still_there(File.objects.get(pk=row.pk)) == row
        assert File.objects.get(pk=row.pk).unreferenced_since == before


class TestSharedObjects:
    def test_two_owners_of_one_file(self):
        """The same bytes and the same name: one stored file, two rows."""
        gone = released(owner=user("a"))
        kept = store(owner=user("b"))
        assert gone.original.name == kept.original.name
        report = collect_released()
        assert (report["objects_removed"], report["blobs_unlinked"]) == (1, 0)
        assert exists(kept) and os.path.exists(kept.original.path)

    def test_two_owners_two_names_one_directory(self, media_root):
        """The same bytes under two names: each row has a file of its own, and
        the last one leaves nothing behind."""
        gone = released(owner=user("a"), name="mine.pdf")
        kept = store(owner=user("b"), name="yours.pdf")
        collect_released()
        assert not os.path.exists(gone.original.path)
        assert os.path.exists(kept.original.path)
        claim(f"file/{HASH}", owner=user("b"))
        release(f"file/{HASH}")
        age(kept, TTL + 1)
        collect_released()
        assert files_under(media_root) == []

    def test_a_row_of_another_model_over_the_same_path(self):
        row = released()
        other = store("audio", file_hash="d" * 64, name="x.m4a")
        Audio.objects.filter(pk=other.pk).update(original=row.original.name)
        report = collect_released()
        assert (report["objects_removed"], report["blobs_unlinked"]) == (1, 0)
        assert os.path.exists(row.original.path)

    def test_a_row_inside_the_directory_of_another(self):
        row = released()
        directory = os.path.dirname(row.original.path)
        guest = store("audio", file_hash="d" * 64, name="x.m4a")
        os.rename(guest.original.path, os.path.join(directory, "x.m4a"))
        name = f"{os.path.dirname(row.original.name)}/x.m4a"
        Audio.objects.filter(pk=guest.pk).update(original=name)
        assert collect_released()["objects_removed"] == 1
        assert os.listdir(directory) == ["x.m4a"]

    def test_another_spelling_of_the_name_is_the_same_file(self):
        """On a storage where ``CV.pdf`` and ``cv.pdf`` are one file."""
        real = OverwriteStorage.path

        def folded(self, name):
            directory, base = os.path.split(real(self, name))
            return os.path.join(directory, base.lower())

        with patch.object(OverwriteStorage, "path", folded):
            row = released()
            other = store("audio", file_hash="d" * 64, name="x.m4a")
            Audio.objects.filter(pk=other.pk).update(
                original=row.original.name.replace("cv.pdf", "CV.pdf")
            )
            assert collect_released()["blobs_unlinked"] == 0
            assert os.path.exists(row.original.path)

    def test_a_reference_recorded_on_two_rows_is_released_on_both(self):
        one, two = store(owner=user("a")), store(owner=user("b"))
        File.objects.update(refs=["chat/message/1"], unreferenced_since=None)
        assert release(f"file/{HASH}")["removed"] == 1
        for row in (one, two):
            row.refresh_from_db()
            assert row.refs == []


class TestBounds:
    def test_limit_then_resume(self):
        rows = [released(file_hash=str(i) * 64) for i in range(5)]
        first = collect_released(limit=2)
        assert (first["objects_removed"], first["remaining"], first["stopped"]) == (2, 3, "limit")
        assert collect_released()["objects_removed"] == 3
        assert not any(exists(r) for r in rows)

    def test_time_budget(self):
        for i in range(3):
            released(file_hash=str(i) * 64)
        with patch("stapel_cdn.collection.time.monotonic", side_effect=[0, 1, 11, 12, 13]):
            report = collect_released(time_budget=10)
        assert (report["objects_removed"], report["remaining"]) == (1, 2)
        assert report["stopped"] == "time budget"

    def test_a_file_that_cannot_be_deleted_does_not_hold_up_the_rest(self, caplog):
        stuck = released(file_hash="1" * 64)
        fine = released(file_hash="2" * 64)
        real = OverwriteStorage.delete

        def delete(self, name):
            if "1" * 64 in name:
                raise PermissionError(name)
            return real(self, name)

        with patch.object(OverwriteStorage, "delete", delete):
            report = collect_released(limit=1)
        assert (report["objects_removed"], report["failed"], report["remaining"]) == (1, 1, 1)
        assert exists(stuck) and not exists(fine)

    def test_a_delete_that_deletes_nothing_is_a_failure(self):
        row = released()
        with patch.object(OverwriteStorage, "delete", lambda self, name: None):
            assert collect_released()["failed"] == 1
        assert exists(row)


class TestCommandAndTask:
    def test_dry_run_then_real(self):
        row = released()
        out = StringIO()
        call_command("cdn_collect_released", "--dry-run", stdout=out)
        assert out.getvalue() == (
            "cdn_collect_released summary: candidates=1 removed=0 blobs=0 failed=0 "
            "remaining=1 dry_run=1\n"
        )
        assert exists(row)
        out = StringIO()
        call_command("cdn_collect_released", "--json", stdout=out)
        assert json.loads(out.getvalue())["objects_removed"] == 1
        assert not exists(row)

    @pytest.mark.parametrize("args", [("--limit", "0"), ("--time-budget", "0")])
    def test_bad_bounds(self, args):
        with pytest.raises(CommandError):
            call_command("cdn_collect_released", *args)

    def test_the_beat_entry_names_the_task_and_is_not_in_the_old_set(self):
        pytest.importorskip("celery")
        from stapel_cdn import tasks

        entry = tasks.get_cdn_collect_beat_schedule(limit=7)["cdn-collect-released"]
        assert entry["task"] == tasks.COLLECT_TASK_NAME
        assert entry["kwargs"] == {"limit": 7, "time_budget": 900}
        assert tasks.COLLECT_TASK_NAME not in {
            e["task"] for e in tasks.get_cdn_beat_schedule().values()
        }
        row = released()
        assert tasks.collect_released(**entry["kwargs"])["objects_removed"] == 1
        assert not exists(row)


class TestAudit:
    """What earlier versions left: no ``released_at``, only the clock."""

    SINCE = timezone.now() - timedelta(days=100)

    def _row(self, digit, created_days, stamp_days):
        row = store(file_hash=digit * 64)
        now = timezone.now()
        File.objects.filter(pk=row.pk).update(
            created_at=now - timedelta(days=created_days),
            unreferenced_since=now - timedelta(days=stamp_days),
        )
        return row

    def _audit(self, *args):
        out = StringIO()
        if "--apply" in args:
            args += ("--created-at-is-upload-time",)
        call_command("cdn_audit_orphans", "--claims-since", self.SINCE.isoformat(), "--json",
                     *args, stdout=out)
        return json.loads(out.getvalue())

    def test_dry_run_and_apply(self):
        orphan = self._row("1", created_days=50, stamp_days=20)
        kept = [
            self._row("2", created_days=50, stamp_days=50),    # stamped by its upload
            self._row("3", created_days=300, stamp_days=100.5),  # stamped by migration 0008
            self._row("4", created_days=50, stamp_days=2),     # released, within the TTL
        ]
        report = self._audit()
        assert (report["candidates"], report["objects_removed"], report["undecided"]) == (1, 0, 3)
        assert exists(orphan)
        report = self._audit("--apply")
        assert (report["objects_removed"], report["remaining"], report["undecided"]) == (1, 0, 3)
        assert not exists(orphan) and not os.path.exists(orphan.original.path)
        assert all(exists(r) and os.path.exists(r.original.path) for r in kept)
        assert self._audit("--apply")["candidates"] == 0

    def test_bounded(self):
        for digit in "123":
            self._row(digit, 50, 20)
        assert self._audit("--apply", "--limit", "2")["remaining"] == 1

    def test_apply_needs_the_statement_about_created_at(self):
        """An imported row with its original date looks released."""
        row = self._row("1", created_days=900, stamp_days=20)
        with pytest.raises(CommandError, match="--created-at-is-upload-time"):
            call_command("cdn_audit_orphans", "--apply", "--claims-since", self.SINCE.isoformat())
        assert exists(row)

    def test_the_start_comes_from_the_migration_history(self):
        from django.db import connection
        from django.db.migrations.recorder import MigrationRecorder

        recorder = MigrationRecorder(connection)
        with pytest.raises(CommandError, match="--claims-since"):
            call_command("cdn_audit_orphans")
        recorder.ensure_schema()
        recorder.record_applied("cdn", "0008_media_unreferenced_since")
        assert timezone.now() - collection.claims_recorded_since() < timedelta(minutes=1)

    def test_a_bad_moment_is_refused(self):
        for bad in ("yesterday", "2026-13-45T00:00:00"):
            with pytest.raises(CommandError, match="ISO-8601"):
                call_command("cdn_audit_orphans", "--claims-since", bad)


class TestAnInterruptedDeletion:
    """The files went and the commit of the row's deletion was lost."""

    def _interrupted(self, **fields):
        from stapel_cdn import erasure

        real = erasure._unlink

        def then_lost(*args):
            real(*args)
            raise OSError("connection lost")

        row = released(**fields)
        with patch("stapel_cdn.erasure._unlink", then_lost), pytest.raises(OSError):
            collection.collect_released()
        row.refresh_from_db()
        assert not os.path.exists(row.original.path)
        return row

    def test_a_claim_does_not_land_on_it(self):
        from stapel_cdn.services import apply_ref_sync

        row = self._interrupted()
        ref = f"file/{HASH}"
        assert apply_ref_sync("chat", "message", "1", [], [ref])["errors"] == [ref]
        other = store(owner=user("other"), name="other.pdf")
        assert apply_ref_sync("chat", "message", "1", [], [ref])["added"] == 1
        other.refresh_from_db()
        assert other.refs == ["chat/message/1"]
        row.refresh_from_db()
        assert row.refs == []

    @pytest.mark.parametrize("owned", [True, False])
    def test_the_same_bytes_uploaded_again_are_stored(self, owned):
        from django.core.files.uploadedfile import SimpleUploadedFile

        from stapel_cdn.ownership import create_media, still_there
        from stapel_cdn.services import apply_ref_sync

        owner = user("again") if owned else None  # None: cdn.import_from_url
        row = self._interrupted(owner=owner)
        assert still_there(row) is None
        new = create_media(
            File, original=SimpleUploadedFile("again.pdf", b"bytes"), file_hash=HASH,
            uploaded_by=owner, original_filename="again.pdf",
        )
        assert not File.objects.filter(pk=row.pk).exists()
        assert new.deleting_since is None and os.path.exists(new.original.path)
        apply_ref_sync("chat", "message", "1", [], [f"file/{HASH}"])
        collection.collect_released()
        assert exists(new) and os.path.exists(new.original.path)

    def test_an_upload_is_never_answered_with_it(self):
        """Claimed by a process of the previous release, it cannot be finished."""
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.db import IntegrityError

        from stapel_cdn.ownership import create_media
        from stapel_cdn.stripping import bind_upload

        row = self._interrupted(owner=None)
        assert bind_upload(row, None) is None
        File.objects.filter(pk=row.pk).update(refs=["chat/message/1"])
        with pytest.raises(IntegrityError):
            create_media(
                File, original=SimpleUploadedFile("again.pdf", b"bytes"), file_hash=HASH,
                uploaded_by=None, original_filename="again.pdf",
            )

    def test_a_claim_of_the_previous_release_is_kept_and_reported(self, caplog):
        row = self._interrupted()
        File.objects.filter(pk=row.pk).update(refs=["chat/message/1"])
        with caplog.at_level("ERROR", logger="stapel_cdn.erasure"):
            collection.collect_released()
        row.refresh_from_db()
        assert row.deleting_since is None and row.refs == ["chat/message/1"]
        assert f"File {row.pk} was claimed" in caplog.text

    def test_nothing_serves_it(self, client):
        from stapel_cdn.access import owners_by_ref
        from stapel_cdn.services import _batch_resolve_media
        from stapel_cdn.views import _batch_resolve_media as in_views

        self._interrupted(owner=user("s"))
        ref = f"file/{HASH}"
        assert owners_by_ref([ref]) == {}
        assert _batch_resolve_media([ref]) == {} and in_views([ref]) == {}

    @pytest.mark.parametrize("works", [True, False])
    def test_an_ownerless_one_does_not_stop_another_accounts_erasure(self, works, settings):
        """The database allows one ownerless row per content."""
        from stapel_cdn.gdpr import CDNGDPRProvider, MediaStillReferenced
        from stapel_cdn.services import apply_ref_sync

        old = self._interrupted(owner=None)
        owner = user("second")
        mine = store(owner=owner, name="mine.pdf")
        apply_ref_sync("chat", "message", "1", [], [f"file/{HASH}"])
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "ERASURE_RETAINED_REFS": ["chat/message"]}
        failing = patch("stapel_cdn.erasure._unlink", side_effect=MediaErasureIncomplete("x"))
        if works:
            assert CDNGDPRProvider().delete(owner.pk)["objects_retained"] == 1
        else:
            with failing, pytest.raises(MediaStillReferenced):
                CDNGDPRProvider().delete(owner.pk)
        mine.refresh_from_db()
        assert exists(old) is not works and (mine.uploaded_by_id is None) is works
        assert mine.refs == ["chat/message/1"] and os.path.exists(mine.original.path)

    @pytest.mark.parametrize("job", ["collect", "sweep", "erasure"])
    def test_a_later_run_finishes_it(self, job, media_root):
        from stapel_cdn.gdpr import CDNGDPRProvider
        from stapel_cdn.services import sweep_unclaimed

        owner = user("later")
        self._interrupted(owner=owner)
        run = {
            "collect": collection.collect_released, "sweep": sweep_unclaimed,
            "erasure": lambda: CDNGDPRProvider().delete(owner.pk),
        }[job]
        assert run()["objects_removed"] == 1
        assert not File.objects.exists() and files_under(media_root) == []
