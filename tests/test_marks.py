"""An erased account's file that something still references: deleted with the
account when the claim was the account's own, kept without its name for any other;
and an erasure is not reported as complete while a file of it waits."""
import os
from unittest.mock import MagicMock, patch

import pytest

from stapel_cdn import marks
from stapel_cdn.gdpr import CDNGDPRProvider, MediaErasureIncomplete, MediaStillReferenced
from stapel_cdn.models import ErasedUpload, ErasureSalt, File, Image, PendingErasure
from stapel_cdn.services import apply_ref_sync, describe_refs
from stapel_cdn.storage import OverwriteStorage
from stapel_cdn.tests.test_erasure import deliver
from stapel_cdn.tests.test_collection import (
    HASH,
    MODELS,
    claim,
    exists,
    files_under,
    media_root,  # noqa: F401 - an autouse fixture
    release,
    store,
    user,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def commit(django_capture_on_commit_callbacks):
    """Run a callable and then its on_commit callbacks, nested ones too."""

    def run(fn, *args, **kwargs):
        with django_capture_on_commit_callbacks(execute=True):
            return fn(*args, **kwargs)

    return run


@pytest.fixture
def receipts(commit):
    """Everything ``media`` receipts, while ``ask`` and ``release`` run."""
    with patch("stapel_core.comm.emit") as emit:
        yield lambda: [c.args[1] for c in emit.call_args_list if c.args[0] == "gdpr.section.erased"]


@pytest.fixture
def stuck():
    """The storage deletes nothing until ``stuck()`` is called."""
    patcher = patch.object(OverwriteStorage, "delete", side_effect=PermissionError)
    patcher.start()
    yield patcher.stop
    patch.stopall()


@pytest.fixture
def retained(settings, receipts):  # receipts: nothing is sent for real
    settings.STAPEL_CDN = {**settings.STAPEL_CDN, "ERASURE_RETAINED_REFS": ["chat/message"]}


def ask_in_vain(commit, owner, correlation_id="corr-1"):
    with pytest.raises(MediaErasureIncomplete):
        commit(ask, owner, correlation_id)


def ask(owner, correlation_id="corr-1"):
    """``gdpr.erasure.requested`` to every subscriber, in their real order."""
    event = MagicMock(
        payload={"correlation_id": correlation_id, "subject_type": "account",
                 "subject_key": str(owner.pk), "request_id": 1},
        event_id="evt", event_type="gdpr.erasure.requested",
    )
    deliver(event)


class TestReferenced:
    @pytest.mark.parametrize("prefix", list(MODELS))
    def test_goes_with_the_account(self, prefix, commit, receipts, media_root, caplog):  # noqa: F811
        """The holder is left with a ref that resolves to nothing."""
        owner = user()
        row = store(prefix, owner=owner)
        ref = f"{prefix}/{HASH}"
        claim(ref, 1, owner)
        claim(ref, 2, owner)
        commit(ask, owner)
        assert not exists(row) and files_under(media_root) == []
        assert describe_refs([ref]) == {"items": {}, "missing": [ref]}
        (receipt,) = receipts()
        assert receipt["owner"] == "media" and receipt["correlation_id"] == "corr-1"
        assert receipt["subject_type"] == "account" and receipt["subject_key"] == str(owner.pk)
        assert receipt["counts"] == {
            "objects_removed": 1, "objects_anonymized": 0, "objects_retained": 0,
        }
        assert not ErasedUpload.objects.exists() and not PendingErasure.objects.exists()
        (line,) = [r.getMessage() for r in caplog.records if r.name == "stapel_cdn.erasure"]
        assert "chat/message" in line and HASH not in line
        # The holder lets go later, of nothing.
        assert release(ref, 1)["errors"] == [ref]

    def test_one_left_open_by_an_earlier_release_is_finished(self, commit, receipts, media_root):  # noqa: F811
        """0.36.2 cut the uploader, marked the row and waited for the holder."""
        from stapel_cdn.collection import collect_released

        owner = user()
        row = store(owner=owner)
        claim(f"file/{HASH}")
        marks.mark(row, marks.subject_name("account", owner.pk))
        File.objects.filter(pk=row.pk).update(uploaded_by=None)
        PendingErasure.objects.create(
            subject=marks.subject_name("account", owner.pk), subject_type="account",
            subject_key=str(owner.pk), correlation_id="old",
        )
        assert collect_released(dry_run=True)["candidates"] == 0
        assert commit(collect_released)["objects_removed"] == 0
        # Still the holder's, and nothing of the account is on it any more.
        assert files_under(media_root) == [f"private/file/{HASH}/media-{row.pk}.pdf"]
        (receipt,) = receipts()
        assert receipt["correlation_id"] == "old"
        assert [left["ref"] for left in receipt["counts"]["not_deleted"]] == [f"file/{HASH}"]
        commit(release, f"file/{HASH}")
        assert not exists(row) and files_under(media_root) == []

    def test_asked_again_after_an_earlier_release(self, commit, media_root):  # noqa: F811
        owner = user()
        row = store(owner=owner)
        claim(f"file/{HASH}")
        marks.mark(row, marks.subject_name("account", owner.pk))
        File.objects.filter(pk=row.pk).update(uploaded_by=None)
        counts = CDNGDPRProvider().delete(owner.pk)
        assert (counts["objects_removed"], counts["objects_retained"]) == (0, 1)
        commit(release, f"file/{HASH}")
        assert files_under(media_root) == []


class TestReleaseDeletes:
    """What a holder in ``ERASURE_RETAINED_REFS`` kept."""

    @pytest.fixture(autouse=True)
    def _retained(self, retained):
        pass

    @pytest.mark.parametrize("prefix", list(MODELS))
    def test_on_the_last_release_at_once(self, prefix, commit, receipts, media_root):  # noqa: F811
        owner = user()
        row = store(prefix, owner=owner)
        claim(f"{prefix}/{HASH}", 1)
        claim(f"{prefix}/{HASH}", 2)

        commit(ask, owner)
        row.refresh_from_db()
        assert row.uploaded_by is None and os.path.exists(row.original.path)
        assert receipts()[0]["counts"] == {
            "objects_removed": 0, "objects_anonymized": 1, "objects_retained": 1,
            "not_deleted": [{
                "ref": f"{prefix}/{HASH}", "reason": "retained_holder", "holders": ["chat/message"],
            }],
        }

        commit(release, f"{prefix}/{HASH}", 1)
        assert exists(row)
        commit(release, f"{prefix}/{HASH}", 2)
        assert not exists(row) and files_under(media_root) == []
        assert not ErasedUpload.objects.exists() and not PendingErasure.objects.exists()

    def test_a_rolled_back_release_deletes_nothing(self, commit):
        from django.db import transaction

        owner = user()
        row = store(owner=owner)
        claim(f"file/{HASH}")
        commit(ask, owner)

        def rolled_back():
            with pytest.raises(RuntimeError), transaction.atomic():
                release(f"file/{HASH}")
                raise RuntimeError

        commit(rolled_back)
        row.refresh_from_db()
        assert row.refs == ["chat/message/1"] and os.path.exists(row.original.path)

    def test_released_and_claimed_in_one_transaction_stays(self, commit):
        owner = user()
        row = store(owner=owner)
        claim(f"file/{HASH}")
        commit(ask, owner)

        def swap():
            release(f"file/{HASH}", 1)
            claim(f"file/{HASH}", 2)

        commit(swap)
        assert exists(row)

    def test_a_deletion_that_fails_is_tried_again(self, commit, caplog):
        from stapel_cdn.collection import collect_released

        owner = user()
        row = store(owner=owner)
        claim(f"file/{HASH}")
        commit(ask, owner)
        with patch.object(OverwriteStorage, "delete", side_effect=PermissionError):
            commit(release, f"file/{HASH}")  # the releasing side does not fail
        assert exists(row)
        assert "could not be deleted" in caplog.text
        # No grace period for these, and never-claimed rows are still safe.
        assert commit(collect_released)["objects_removed"] == 1

    def test_the_holder_released_first(self, commit, receipts, media_root):  # noqa: F811
        owner = user()
        store(owner=owner)
        claim(f"file/{HASH}")
        release(f"file/{HASH}")
        commit(ask, owner)
        assert files_under(media_root) == []
        assert len(receipts()) == 1  # core's, and not a second one from here


class TestReport:
    def test_the_provider_raises_while_a_file_is_left(self, commit, stuck):
        owner = user()
        row = store(owner=owner)
        claim(f"file/{HASH}", owner=owner)
        for _ in range(2):  # asked again, still the truth
            with pytest.raises(MediaErasureIncomplete):
                CDNGDPRProvider().delete(owner.pk)
        assert exists(row)
        stuck()
        assert CDNGDPRProvider().delete(owner.pk)["objects_removed"] == 1
        assert CDNGDPRProvider().delete(owner.pk) == {
            "objects_removed": 0, "objects_anonymized": 0, "objects_retained": 0,
        }

    def test_two_requests_are_both_answered(self, commit, receipts, stuck):
        from stapel_cdn.collection import collect_released

        owner = user()
        store(owner=owner)
        claim(f"file/{HASH}", owner=owner)
        for name in ("one", "two", "two"):
            ask_in_vain(commit, owner, name)
        assert receipts() == [] and PendingErasure.objects.count() == 2
        stuck()
        commit(collect_released)
        assert sorted(r["correlation_id"] for r in receipts()) == ["one", "two"]

    def test_the_mark_does_not_name_the_account(self, commit, retained):
        owner = user()
        store(owner=owner)
        claim(f"file/{HASH}")
        commit(ask, owner)
        assert str(owner.pk) not in ErasedUpload.objects.get().subject

    def test_an_account_without_media_is_receipted_at_once(self, commit, receipts):
        commit(ask, user())
        assert len(receipts()) == 1 and not PendingErasure.objects.exists()

    def test_a_retained_holder_does_not_hold_the_erasure_open(self, settings, commit, receipts):
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "ERASURE_RETAINED_REFS": ["workspaces/workspace"]}
        owner = user()
        row = store(owner=owner)
        apply_ref_sync("workspaces", "workspace", "1", [], [f"file/{HASH}"])
        commit(ask, owner)
        row.refresh_from_db()
        assert row.uploaded_by is None and os.path.exists(row.original.path)
        (receipt,) = receipts()
        assert receipt["counts"]["objects_retained"] == 1


class TestSharedBytes:
    def test_somebody_elses_copy_takes_over_the_references(self, commit, receipts):
        """It has every claim that may be anybody's already."""
        owner, other = user("a"), user("b")
        row = store(owner=owner, name="mine.pdf")
        copy = store(owner=other, name="yours.pdf")
        claim(f"file/{HASH}")
        commit(ask, owner)
        assert not exists(row) and not os.path.exists(row.original.path)
        copy.refresh_from_db()
        assert copy.uploaded_by == other and copy.refs == ["chat/message/1"]
        assert os.path.exists(copy.original.path)
        assert len(receipts()) == 1  # nothing of the erased account is left
        commit(release, f"file/{HASH}")
        assert exists(copy)

    def test_two_erased_accounts_over_the_same_bytes(self, commit, receipts, media_root):  # noqa: F811
        one, two = user("a"), user("b")
        store(owner=one)
        store(owner=two)
        claim(f"file/{HASH}", owner=one)
        commit(ask, one, "one")
        commit(ask, two, "two")
        assert files_under(media_root) == [] and not File.objects.exists()
        assert [r["correlation_id"] for r in receipts()] == ["one", "two"]

    def test_beside_a_row_without_an_owner(self, commit, receipts):
        """``(hash, no owner)`` is unique for images; cutting the uploader of a
        second row used to break on it."""
        owner = user()
        service = store("avatar", name="s.jpg")
        mine = store("avatar", owner=owner, name="m.jpg")
        Image.objects.filter(pk=mine.pk).update(refs=["chat/message/1"], unreferenced_since=None)
        commit(ask, owner)
        assert not exists(mine) and exists(service)
        service.refresh_from_db()
        assert service.refs == ["chat/message/1"]


class TestTheSubjectsName:
    def _open(self):
        owner = user()
        row = store(owner=owner)
        claim(f"file/{HASH}", owner=owner)
        return owner, row

    @pytest.mark.parametrize("fallbacks", [False, True])
    def test_a_rotated_secret_key_loses_nothing(self, settings, commit, receipts, stuck, fallbacks):
        """Asked again after the rotation, in process and over comm."""
        from stapel_cdn.collection import collect_released

        owner, row = self._open()
        with pytest.raises(MediaErasureIncomplete):
            CDNGDPRProvider().delete(owner.pk)
        ask_in_vain(commit, owner, "one")
        if fallbacks:
            settings.SECRET_KEY_FALLBACKS = [settings.SECRET_KEY]
        settings.SECRET_KEY = "another-key-of-more-than-fifty-characters-for-this-test"
        with pytest.raises(MediaErasureIncomplete):
            CDNGDPRProvider().delete(owner.pk)
        ask_in_vain(commit, owner, "one")
        ask_in_vain(commit, owner, "two")
        assert receipts() == [] and exists(row)
        stuck()
        commit(collect_released)
        assert not exists(row)
        assert sorted(r["correlation_id"] for r in receipts()) == ["one", "two"]

    def test_a_lost_salt_is_not_replaced_while_an_erasure_is_open(self, commit, receipts, stuck):
        """Under a new one the marks are not found: "done" over the file."""
        from stapel_cdn.collection import collect_released

        owner, row = self._open()
        ask_in_vain(commit, owner)
        salt = ErasureSalt.objects.get()
        ErasureSalt.objects.all().delete()
        with pytest.raises(marks.ErasureSaltMissing):
            CDNGDPRProvider().delete(owner.pk)
        with pytest.raises(marks.ErasureSaltMissing):
            commit(ask, owner)
        assert receipts() == [] and exists(row) and not ErasureSalt.objects.exists()
        salt.save()  # restored
        stuck()
        commit(collect_released)
        assert not exists(row) and len(receipts()) == 1
        ErasureSalt.objects.all().delete()  # nothing is open: a new one is no loss
        commit(ask, user("later"), "later")
        assert len(receipts()) == 2 and ErasureSalt.objects.count() == 1


class TestNothingIsMissed:
    def test_a_failed_deletion_and_then_the_user_row_goes(self, commit):
        owner = user()
        row = store(owner=owner)
        held = store(owner=owner, file_hash="d" * 64)
        claim(f"file/{'d' * 64}", owner=owner)
        pk = owner.pk
        with patch.object(OverwriteStorage, "delete", side_effect=OSError):
            with pytest.raises(MediaErasureIncomplete):
                CDNGDPRProvider().delete(pk)
        owner.delete()  # uploaded_by is SET_NULL
        assert CDNGDPRProvider().delete(pk)["objects_removed"] == 2
        assert not exists(row) and not exists(held)

    def test_an_upload_that_lands_during_the_erasure(self, commit, receipts):
        owner = user()
        real = marks.still_held

        def late(subject):
            if not File.objects.exists():
                store(owner=owner)
            return real(subject)

        with patch("stapel_cdn.marks.still_held", late):
            with pytest.raises(MediaStillReferenced, match="uploaded meanwhile"):
                CDNGDPRProvider().delete(owner.pk)
        assert CDNGDPRProvider().delete(owner.pk)["objects_removed"] == 1


class TestInsideACallersTransaction:
    """A rollback brings a row back and not its file, so no file goes before
    the commit."""

    @pytest.mark.parametrize("subject", ["account", "file", "recording"])
    def test_a_rollback_loses_no_file(self, commit, subject):
        from django.db import transaction

        from stapel_cdn.erasure import erase

        owner, other = user("a"), user("b")
        rows = [store(owner=owner, name="a.pdf"), store(owner=other, name="b.pdf")]
        apply_ref_sync("rec", "recording", "7", [], [f"file/{HASH}"], owner.pk)
        key = {"account": owner.pk, "file": f"file/{HASH}", "recording": "7"}[subject]

        def rolled_back():
            with pytest.raises(RuntimeError), transaction.atomic():
                assert erase(subject, key) is None
                raise RuntimeError

        commit(rolled_back)
        for row in rows:
            row.refresh_from_db()
            assert os.path.exists(row.original.path)
        assert rows[0].refs == ["rec/recording/7"] and not ErasedUpload.objects.exists()

    def test_deleted_after_the_commit(self, commit, media_root):  # noqa: F811
        from django.db import transaction

        from stapel_cdn.erasure import erase

        owner = user()
        row = store(owner=owner)

        def erased():
            with transaction.atomic():
                assert erase("account", owner.pk) is None
                assert os.path.exists(row.original.path)

        commit(erased)
        assert not exists(row) and files_under(media_root) == []

    def test_a_failure_repeats_the_delivery_and_sends_no_receipt(self, commit, receipts):
        owner = user()
        row = store(owner=owner)
        with patch.object(OverwriteStorage, "delete", side_effect=OSError):
            with pytest.raises(MediaErasureIncomplete):
                commit(ask, owner)
        assert exists(row) and receipts() == []
        commit(ask, owner)
        (receipt,) = receipts()
        assert receipt["counts"]["objects_removed"] == 1 and not exists(row)


class TestWhereAClaimIsRecorded:
    def test_an_ownerless_claim_does_not_make_somebody_elses_copy_collectable(self, commit):
        owner, other = user("a"), user("b")
        store(owner=owner, name="a.pdf")
        claim(f"file/{HASH}")
        theirs = store(owner=other, name="b.pdf")
        commit(ask, owner)
        theirs.refresh_from_db()
        assert theirs.refs == ["chat/message/1"]
        commit(release, f"file/{HASH}")
        theirs.refresh_from_db()
        assert theirs.unreferenced_since is None and theirs.released_at is None

    def test_not_on_an_erased_accounts_row_when_there_is_another(self, commit, retained):  # noqa: F811
        """Else a message sent later keeps what the erased account left."""
        owner, other = user("a"), user("b")
        theirs = store(owner=owner, name="a.pdf")
        claim(f"file/{HASH}", 1)
        commit(ask, owner)
        mine = store(owner=other, name="b.pdf")
        claim(f"file/{HASH}", 2)
        theirs.refresh_from_db()
        mine.refresh_from_db()
        assert theirs.refs == ["chat/message/1"]
        assert sorted(mine.refs) == ["chat/message/1", "chat/message/2"]
        # Asserted again (cdn_claims_sync): nothing changes.
        assert apply_ref_sync("chat", "message", "1", [], [f"file/{HASH}"])["added"] == 0
        commit(release, f"file/{HASH}", 1)
        assert not exists(theirs)
        assert exists(mine) and os.path.exists(mine.original.path)


def test_apps_ready_subscribed_after_the_owner():
    from stapel_core.comm import action_registry
    from stapel_core.gdpr import ERASURE_REQUESTED

    names = [h.__name__ for h in action_registry.handlers(ERASURE_REQUESTED)]
    assert names.index("handle_erasure_requested") < names.index("note_open_request")
