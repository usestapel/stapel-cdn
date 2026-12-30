"""Files that a service imported and nobody uploaded (``cdn.import_from_url``):
they go with their last claim, whoever made it."""
import hashlib
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.files.base import ContentFile
from django.utils import timezone
from stapel_core.comm import call

from stapel_cdn import marks
from stapel_cdn.claim_audit import (
    kept_for_want_of_an_owner, released_counts, repair_released, unowned_files,
)
from stapel_cdn.collection import collect_released, kept_q
from stapel_cdn.erasure import erase, erase_entity
from stapel_cdn.gdpr import MediaErasureIncomplete
from stapel_cdn.models import Image, PendingErasure
from stapel_cdn.ownership import adopt_left_behind, create_media
from stapel_cdn.services import apply_ref_sync, sweep_unclaimed
from stapel_cdn.tests.test_collection import files_under, media_root, user  # noqa: F401
from stapel_cdn.tests.test_import_from_url import _png_bytes
from stapel_cdn.tests.test_marks import ask, commit, receipts  # noqa: F401

pytestmark = pytest.mark.django_db

DATA = _png_bytes()
HASH = hashlib.sha256(DATA).hexdigest()
REF = f"avatar/{HASH}"
PROFILE = ("profiles", "profile")


@pytest.fixture(autouse=True)
def _nothing_rendered(settings, media_root):  # noqa: F811
    settings.STAPEL_CDN = {**getattr(settings, "STAPEL_CDN", {}), "STRIP_LOCATION_METADATA": False}
    with patch("stapel_cdn.tasks.process_image_async"):
        yield


def imported(owner=None, data=DATA):
    fetched = SimpleNamespace(data=data, provenance=lambda: {})
    payload = {"url": "https://provider.example/a.png", "image_type": "avatar"}
    if owner is not None:
        payload["owner_id"] = str(owner.pk)
    with patch("stapel_cdn.fetch.fetch_image", return_value=fetched), \
            patch("stapel_cdn.fetch.enforce_rate_limit"):
        ref = call("cdn.import_from_url", payload)["ref"]
    return ref


def uploaded(owner, name="jane.png"):
    return create_media(
        Image, file_hash=HASH, original_filename=name, file_extension=".png", type="avatar",
        original=ContentFile(DATA, name=name), original_size=len(DATA), uploaded_by=owner,
    )


def hold(entity="1", owner=None, kind=PROFILE):
    assert apply_ref_sync(*kind, entity, [], [REF], owner and owner.pk)["errors"] == []


def let_go(entity="1", owner=None, kind=PROFILE):
    return apply_ref_sync(*kind, entity, [REF], [], owner and owner.pk)


def later(days=400):
    return timezone.now() + timedelta(days=days)


def stamped_by_0362(days=30):
    then = timezone.now() - timedelta(days=days)
    Image.objects.update(released_at=then, unreferenced_since=then, owner_released_at=None)


class TestTheLastClaimGoes:
    @pytest.mark.parametrize("declared", [False, True], ids=["ownerless", "with an owner"])
    def test_the_file_goes_after_the_grace_period(self, commit, media_root, declared):  # noqa: F811
        jane = user("jane")
        imported()
        hold(owner=jane if declared else None)
        assert collect_released(now=later())["objects_removed"] == 0
        commit(let_go, owner=jane if declared else None)
        assert collect_released()["objects_removed"] == 0  # not at once
        assert collect_released(now=later())["objects_removed"] == 1
        assert files_under(media_root) == []

    def test_not_while_another_claim_is_there(self, commit):  # noqa: F811
        imported()
        hold()
        hold("9", kind=("shop", "item"))
        commit(let_go)
        assert collect_released(now=later())["objects_removed"] == 0

    def test_an_entity_erasure_ends_the_claim_too(self, commit):  # noqa: F811
        imported()
        hold("7", kind=("team", "workspace"))
        commit(erase_entity, "workspace", "7")
        assert collect_released()["objects_removed"] == 0
        assert collect_released(now=later())["objects_removed"] == 1

    def test_imported_again_meanwhile_the_grace_starts_anew(self, commit):  # noqa: F811
        imported()
        hold()
        commit(let_go)
        Image.objects.update(unreferenced_since=timezone.now() - timedelta(days=60))
        assert imported() == REF
        assert collect_released()["objects_removed"] == 0

    def test_an_upload_of_the_same_bytes_stays(self, commit, media_root):  # noqa: F811
        imported()
        theirs = uploaded(user("bob"))
        hold()
        commit(let_go)
        collect_released(now=later())
        assert list(Image.objects.all()) == [theirs]
        assert theirs.original.storage.exists(theirs.original.name)

    def test_a_claim_that_moves_to_its_owners_upload_leaves_the_import(self, commit):  # noqa: F811
        bob = user("bob")
        imported()
        hold()
        theirs = uploaded(bob)
        commit(hold, owner=bob)
        assert collect_released(now=later())["objects_removed"] == 1
        theirs.refresh_from_db()
        assert theirs.refs == ["profiles/profile/1"]

    def test_an_import_nothing_claimed_is_left_to_the_other_job(self):
        imported()
        assert collect_released(now=later())["objects_removed"] == 0
        assert sweep_unclaimed(now=later())["objects_removed"] == 1

    def test_no_file_of_a_person_passes_for_an_import(self, commit):  # noqa: F811
        """A name is the client's to choose; an upload has an uploader."""
        jane = user("jane")
        uploaded(jane, name=f"import_{HASH[:16]}.png")
        hold()
        commit(let_go)
        assert collect_released(now=later())["objects_removed"] == 0
        commit(jane.delete)
        assert collect_released(now=later())["objects_removed"] == 0


class TestReleasedByAnEarlierVersion:
    def test_the_stamp_counts(self):
        imported()
        stamped_by_0362()
        assert repair_released(dry_run=False) == {"candidates": 0, "repaired": 0}
        assert released_counts() == {"by_owner": 1, "by_others": 0}
        assert collect_released()["objects_removed"] == 1

    def test_not_on_an_upload_of_that_name(self):
        uploaded(user("jane"), name=f"import_{HASH[:16]}.png")
        stamped_by_0362()
        assert collect_released()["objects_removed"] == 0
        assert repair_released(dry_run=False)["repaired"] == 1

    def test_so_does_the_other_job(self):
        imported()
        stamped_by_0362(days=300)
        assert sweep_unclaimed()["objects_removed"] == 1

    def test_the_audit_does_not_call_it_kept(self):
        imported()
        hold()
        assert kept_for_want_of_an_owner()["held_files"] == 0
        let_go()
        stamped_by_0362()
        assert kept_for_want_of_an_owner()["kept_files"] == 0
        assert not Image.objects.filter(kept_q()).exists()
        assert unowned_files() == []


class TestAnErasureOfAPersonLeavesIt:
    @pytest.mark.parametrize("named", [False, True], ids=["as documented", "with owner_id"])
    def test_until_its_holder_lets_go(self, commit, receipts, media_root, named):  # noqa: F811
        """``owner_id`` is no parameter of the import: accepted, as every other
        unknown one, and nothing is recorded."""
        jane = user("jane")
        assert imported(jane if named else None) == REF
        hold()
        commit(ask, jane)
        (receipt,) = receipts()
        assert receipt["counts"]["objects_removed"] == 0 and "not_deleted" not in receipt["counts"]
        assert not marks.is_marked(Image.objects.get())
        commit(let_go)
        assert collect_released()["objects_removed"] == 0
        assert collect_released(now=later())["objects_removed"] == 1
        assert files_under(media_root) == []

    def test_an_answered_import_is_there_for_the_claim(self, commit):  # noqa: F811
        jane, bob = user("jane"), user("bob")
        imported(jane)
        assert imported(bob) == REF
        commit(erase, "account", jane.pk)
        hold(owner=bob)
        row = Image.objects.get()
        assert row.original.storage.exists(row.original.name)


class TestWhatAnErasedAccountLeftAndTheServiceImports:
    def test_it_is_an_import_from_then_on(self, commit, receipts, media_root):  # noqa: F811
        jane = user("jane")
        uploaded(jane)
        hold("5", kind=("shop", "item"))
        commit(ask, jane)
        commit(imported)
        row = Image.objects.get()
        assert not marks.is_marked(row) and "jane" not in row.original.name
        hold()
        commit(let_go, "5", kind=("shop", "item"))
        commit(let_go)
        assert len(files_under(media_root)) == 1  # the grace period of an import
        assert collect_released(now=later())["objects_removed"] == 1
        assert not PendingErasure.objects.exists()

    def test_not_before_its_name_is_gone(self, commit, receipts):  # noqa: F811
        """No receipt over a file that still has it."""
        jane = user("jane")
        uploaded(jane)
        hold()
        with patch("stapel_cdn.erasure._unlink", side_effect=MediaErasureIncomplete):
            with pytest.raises(MediaErasureIncomplete):
                commit(ask, jane)
            commit(imported)
        assert marks.is_marked(Image.objects.get()) and receipts() == []
        commit(imported)
        assert not marks.is_marked(Image.objects.get()) and len(receipts()) == 1

    @pytest.mark.parametrize("going", ["marked", "being deleted"])
    def test_not_one_that_is_on_its_way_out(self, going):
        imported()
        row = Image.objects.get()
        if going == "marked":
            marks.mark(row, "somebody")
        else:
            Image.objects.update(original_filename="media-1.png", deleting_since=timezone.now())
            row.refresh_from_db()
        before = Image.objects.values().get()
        assert adopt_left_behind(row) is None
        assert Image.objects.values().get() == before and marks.is_marked(row) is (going == "marked")

    @pytest.mark.django_db(transaction=True)  # what waits for a commit runs at once
    def test_an_erasure_that_waited_for_it_is_receipted(self, receipts):  # noqa: F811
        jane = user("jane")
        imported()
        hold()
        subject = marks.account_pseudonym(jane.pk)
        marks.mark(Image.objects.get(), subject)
        PendingErasure.objects.create(
            subject=subject, subject_type="account", subject_key=str(jane.pk), correlation_id="1",
        )
        imported()
        assert len(receipts()) == 1 and not PendingErasure.objects.exists()

    def test_an_uploader_of_what_was_imported(self, commit, media_root):  # noqa: F811
        jane = user("jane")
        imported()
        uploaded(jane)
        hold()
        commit(erase, "account", jane.pk)
        assert [r.uploaded_by_id for r in Image.objects.all()] == [None]
        commit(let_go)
        assert collect_released(now=later())["objects_removed"] == 1
        assert files_under(media_root) == []


class TestTheUserRowOfAnUploaderWasDeletedDirectly:
    """The service has the bytes itself once it imports them."""

    @pytest.fixture
    def left(self, commit):  # noqa: F811
        def run(claims, earlier=False):
            jane = user("jane")
            row = uploaded(jane, name="jane-doe.png")
            if claims:
                hold("5", kind=("shop", "item"))
            if claims == "released":
                commit(let_go, "5", kind=("shop", "item"))
            commit(jane.delete)
            if earlier:  # 0.36.2 left the name
                row.refresh_from_db()
                storage, new = row.original.storage, row.original.name.replace(f"media-{row.pk}", "jane-doe")
                storage.save(new, ContentFile(DATA))
                storage.delete(row.original.name)
                Image.objects.update(original=new, original_filename="jane-doe.png")
        return run

    @pytest.mark.parametrize("earlier", [False, True], ids=["by this version", "by 0.36.2"])
    @pytest.mark.parametrize("claims", ["", "held", "released"])
    def test_it_goes_after_its_last_claim(self, left, commit, media_root, claims, earlier):  # noqa: F811
        left(claims, earlier)
        commit(imported)
        row = Image.objects.get()
        assert "jane" not in row.original_filename + "".join(files_under(media_root))
        assert row.old_name is None and row.original.storage.exists(row.original.name)
        assert unowned_files() == [] and (row.released_at is None) is (claims != "released")
        hold()
        assert collect_released(now=later())["objects_removed"] == 0
        commit(let_go)
        if claims == "held":
            assert collect_released(now=later())["objects_removed"] == 0
            commit(let_go, "5", kind=("shop", "item"))
        assert collect_released()["objects_removed"] == 0
        assert collect_released(now=later())["objects_removed"] == 1
        assert files_under(media_root) == []

    def test_released_before_and_never_claimed_again(self, left, commit, media_root):  # noqa: F811
        left("released")
        commit(imported)
        assert collect_released()["objects_removed"] == 0
        assert collect_released(now=later())["objects_removed"] == 1
        assert files_under(media_root) == []

    def test_a_renaming_that_fails_is_finished_and_it_stays_an_import(self, left, commit, media_root):  # noqa: F811
        left("held", earlier=True)
        with patch("stapel_cdn.erasure._unlink", side_effect=MediaErasureIncomplete):
            commit(imported)
        assert Image.objects.get().old_name
        collect_released()
        assert [f for f in files_under(media_root) if "jane" in f] == []
        commit(let_go, "5", kind=("shop", "item"))
        assert collect_released(now=later())["objects_removed"] == 1
        assert files_under(media_root) == []

    def test_one_that_nothing_ever_claimed_is_left_to_the_other_job(self, left, commit):  # noqa: F811
        """A holder that sends no claims may use it."""
        left("")
        commit(imported)
        assert collect_released(now=later())["objects_removed"] == 0
        assert sweep_unclaimed(now=later())["objects_removed"] == 1
