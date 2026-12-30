"""Files that a service imported and nobody uploaded (``cdn.import_from_url``):
they go with their last claim, and with the person they were imported for."""
import hashlib
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.files.base import ContentFile
from django.utils import timezone
from stapel_core.comm import call

from stapel_cdn import actions, marks
from stapel_cdn.claim_audit import (
    kept_for_want_of_an_owner, released_counts, repair_released, unowned_files,
)
from stapel_cdn.collection import collect_released, kept_q
from stapel_cdn.erasure import erase, erase_entity
from stapel_cdn.models import Image, ImportedFor, PendingErasure
from stapel_cdn.ownership import create_media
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


class TestThePersonItIsFor:
    def test_their_erasure_finds_it(self, commit, receipts, media_root):  # noqa: F811
        jane = user("jane")
        imported(jane)
        assert commit(ask, jane) is None
        assert files_under(media_root) == [] and not ImportedFor.objects.exists()
        (receipt,) = receipts()
        assert receipt["counts"]["objects_removed"] == 1

    def test_held_it_is_listed_and_goes_with_the_claim(self, commit, receipts, media_root):  # noqa: F811
        jane = user("jane")
        imported(jane)
        hold(owner=jane)
        commit(ask, jane)
        (receipt,) = receipts()
        assert receipt["counts"]["not_deleted"] == [{
            "ref": REF, "reason": "claim_without_proven_owner", "holders": ["profiles/profile"],
        }]
        commit(let_go, owner=jane)
        assert files_under(media_root) == []  # at once, no grace period

    def test_the_holder_lets_go_first(self, commit, receipts, media_root):  # noqa: F811
        jane = user("jane")
        imported(jane)
        hold(owner=jane)
        commit(let_go, owner=jane)
        commit(ask, jane)
        assert files_under(media_root) == [] and len(receipts()) == 1

    @pytest.mark.parametrize("other", [None, "bob"], ids=["for nobody named", "for somebody else"])
    @pytest.mark.parametrize("first", [True, False], ids=["jane first", "jane second"])
    def test_imported_for_others_as_well_it_stays(self, commit, media_root, other, first):  # noqa: F811
        jane, bob = user("jane"), other and user(other)
        for owner in (jane, bob) if first else (bob, jane):
            imported(owner)
        commit(erase, "account", jane.pk)
        assert len(files_under(media_root)) == 1
        assert not ImportedFor.objects.filter(account=str(jane.pk)).exists()
        if bob:
            commit(erase, "account", bob.pk)
            assert files_under(media_root) == []

    def test_one_an_earlier_version_imported_is_not_theirs_alone(self, commit, media_root):  # noqa: F811
        jane = user("jane")
        imported()
        ImportedFor.objects.all().delete()  # as 0.36.2 left it
        imported(jane)
        commit(erase, "account", jane.pk)
        assert len(files_under(media_root)) == 1

    def test_beside_an_upload_of_somebody_else(self, commit):  # noqa: F811
        jane, bob = user("jane"), user("bob")
        imported(jane)
        theirs = uploaded(bob)
        hold()
        commit(erase, "account", jane.pk)
        assert list(Image.objects.all()) == [theirs]
        theirs.refresh_from_db()
        assert theirs.refs == ["profiles/profile/1"]
        assert theirs.original.storage.exists(theirs.original.name)

    def test_a_merge_takes_it_along(self, commit, media_root):  # noqa: F811
        jane, bob = user("jane"), user("bob")
        imported(jane)
        event = SimpleNamespace(
            payload={"from_user_id": jane.pk, "into_user_id": bob.pk}, event_id="1",
        )
        commit(actions.handle_user_merged, event)
        commit(erase, "account", jane.pk)
        assert len(files_under(media_root)) == 1
        commit(erase, "account", bob.pk)
        assert files_under(media_root) == []

    def test_a_merge_of_two_it_was_imported_for(self, commit, media_root):  # noqa: F811
        jane, bob = user("jane"), user("bob")
        imported(jane)
        imported(bob)
        event = SimpleNamespace(
            payload={"from_user_id": jane.pk, "into_user_id": bob.pk}, event_id="1",
        )
        commit(actions.handle_user_merged, event)
        assert [n.account for n in ImportedFor.objects.all()] == [str(bob.pk)]
        commit(erase, "account", bob.pk)
        assert files_under(media_root) == []

    def test_nobody_is_not_a_person(self):
        from stapel_cdn.service_imports import made_for

        imported()
        assert ImportedFor.objects.count() == 1 and made_for(None) == made_for("") == 0

    def test_one_that_is_being_deleted_is_stored_again(self, media_root):  # noqa: F811
        from stapel_cdn.service_imports import note

        imported()
        row = Image.objects.get()
        Image.objects.update(deleting_since=timezone.now())
        assert note(row, None) is False
        assert imported() == REF
        assert Image.objects.get().pk != row.pk

    @pytest.mark.parametrize("there", [False, True], ids=["a copy", "a row that was there"])
    def test_a_row_of_another_type_stands_for_it(self, commit, there):  # noqa: F811
        from io import StringIO

        from django.core.management import call_command

        jane = user("jane")
        imported(jane)
        hold()
        hold("9", kind=("shop", "item"))
        if there:  # without a note, as an earlier version imported it
            Image.objects.create(
                file_hash=HASH, type="product", original_filename=f"import_{HASH[:16]}.png",
                file_extension=".png", original=ContentFile(DATA, name=f"import_{HASH[:16]}.png"),
                original_size=len(DATA),
            )
        call_command(
            "retype_images", "--from", "avatar", "--to", "product", "--claimed-by", "shop/item",
            stdout=StringIO(),
        )
        row = Image.objects.get(type="product")
        accounts = {n.account for n in ImportedFor.objects.filter(image_id=row.pk)}
        assert accounts == ({"", str(jane.pk)} if there else {str(jane.pk)})

    def test_a_merge_waits_for_the_other_account(self):
        jane = user("jane")
        imported(jane)
        event = SimpleNamespace(payload={"from_user_id": jane.pk, "into_user_id": 987654}, event_id="1")
        with pytest.raises(actions.MergeTargetNotReady):
            actions.handle_user_merged(event)

    def test_an_import_that_lands_meanwhile_keeps_the_erasure_open(self):
        jane = user("jane")
        imported(jane)
        subject = marks.account_pseudonym(jane.pk)
        assert marks.remains("account", str(jane.pk), subject)[0] == 1

    def test_the_answer_does_not_name_them(self):
        jane = user("jane")
        imported(jane)
        (item,) = call("cdn.ownership", {"refs": [REF], "owner_id": str(jane.pk)})["items"]
        assert item["owner_id"] is None and item["owned"] is False and item["shared"] is True

    def test_the_user_row_deleted_directly(self, commit):  # noqa: F811
        jane = user("jane")
        imported(jane)
        hold()
        commit(jane.delete)
        assert not ImportedFor.objects.exists()
        commit(let_go)
        assert collect_released(now=later())["objects_removed"] == 1

    def test_the_row_goes_and_the_note_with_it(self, commit):  # noqa: F811
        imported(user("jane"))
        hold()
        commit(let_go)
        collect_released(now=later())
        assert not ImportedFor.objects.exists()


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
