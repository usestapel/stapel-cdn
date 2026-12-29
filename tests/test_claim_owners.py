"""Whose release makes a file collectable: only the uploader's own claim's
(``stapel_cdn.claims``). And the lawful cases that have to go on working."""
from datetime import timedelta
from unittest.mock import MagicMock

import pytest
from django.utils import timezone
from stapel_core.comm import call

from stapel_cdn.collection import collect_released
from stapel_cdn.models import File
from stapel_cdn.services import apply_ref_sync, describe_refs, sweep_unclaimed
from stapel_cdn.tests.test_collection import (  # noqa: F401
    HASH, MODELS, TTL, age, exists, media_root, store, user,
)

pytestmark = pytest.mark.django_db

REF = f"file/{HASH}"
LATER = timedelta(days=400)


def hold(entity="1", owner=None, ref=REF):
    return apply_ref_sync("shop", "item", entity, [], [ref], owner and owner.pk)


def let_go(entity="1", owner=None, ref=REF):
    return apply_ref_sync("shop", "item", entity, [ref], [], owner and owner.pk)


def may_use(refs, person, held=()):
    """What a holder asks before it stores refs from a request."""
    asked = [ref for ref in refs if ref not in held]
    items = call("cdn.ownership", {"refs": asked, "owner_id": str(person.pk)})["items"]
    return all(item["owned"] or item["shared"] for item in items)


def both_jobs(row):
    """Both, long after every period; whether ``row`` is still there."""
    model = type(row)
    stamped = model.objects.filter(pk=row.pk, unreferenced_since__isnull=False)
    stamped.update(unreferenced_since=timezone.now() - LATER)
    collect_released()
    sweep_unclaimed()
    return exists(row)


class TestWhoseRelease:
    @pytest.mark.parametrize("prefix", list(MODELS))
    @pytest.mark.parametrize("declared,kept", [("uploader", False), ("other", True), (None, True)])
    def test_only_the_uploaders_own(self, prefix, declared, kept):
        people = {"uploader": user("uploader"), "other": user("other"), None: None}
        row = store(prefix, owner=people["uploader"])
        ref = f"{prefix}/{HASH}"
        assert hold(owner=people[declared], ref=ref)["added"] == 1
        assert let_go(ref=ref) == {"added": 0, "removed": 1, "errors": []}
        row.refresh_from_db()
        assert row.refs == [] and row.declared_claims is None
        assert both_jobs(row) is kept

    @pytest.mark.parametrize("job", [collect_released, sweep_unclaimed])
    def test_each_job_takes_the_uploaders_own(self, job):
        row = store(owner=user())
        hold(owner=user())
        let_go()
        assert job()["objects_removed"] == 0
        age(row, TTL + 1)
        assert job()["objects_removed"] == 1

    def test_the_last_claim_decides(self):
        mine, other = user("mine"), user("other")
        row = store(owner=mine)
        hold("1", mine)
        hold("2", other)
        let_go("1")
        let_go("2")
        assert both_jobs(row)
        hold("1", mine)
        hold("2", other)
        let_go("2")
        let_go("1")
        assert not both_jobs(row)

    def test_a_release_in_another_owners_name_is_not_the_uploaders(self):
        row = store(owner=user("mine"))
        hold(owner=user("mine"))
        let_go(owner=user("other"))
        assert both_jobs(row)

    def test_an_owner_can_be_declared_later(self):
        """How the claims from before an upgrade get one: sent again."""
        row = store(owner=user())
        hold()
        assert hold(owner=user())["added"] == 0
        hold()  # says nothing, changes nothing
        row.refresh_from_db()
        assert row.refs == ["shop/item/1"] and row.declared_claims == {"shop/item/1": True}
        let_go()
        assert not both_jobs(row)

    def test_a_claim_made_anew_does_not_inherit_the_owner(self):
        row = store(owner=user())
        hold(owner=user())
        let_go()
        hold()
        let_go()
        assert both_jobs(row)

    def test_no_id_is_stored(self):
        owner = user()
        row = store(owner=user("somebody"))
        hold(owner=owner)
        row.refresh_from_db()
        assert row.declared_claims == {"shop/item/1": False}

    @pytest.mark.parametrize("bad", ["", "not-an-id", 0, "00000000-0000-0000-0000-000000000000"])
    def test_an_id_of_nobody_never_matches(self, bad):
        row = store(owner=user())
        service = store(name="pool.pdf")
        assert apply_ref_sync("shop", "item", "1", [], [REF], bad)["added"] == 1
        let_go()
        assert both_jobs(row)
        service.refresh_from_db()
        assert service.refs == []

    def test_a_release_recorded_by_the_previous_version(self):
        """It writes ``released_at`` and does not know the other column."""
        row = store(owner=user())
        hold(owner=user())
        stamp = timezone.now() - LATER
        File.objects.filter(pk=row.pk).update(
            refs=[], released_at=stamp, unreferenced_since=stamp
        )
        assert both_jobs(row)


class TestTheUnclaimedSweep:
    def test_what_its_uploader_never_claimed_goes_as_before(self):
        row = store(owner=user())
        age(row, 47)
        assert sweep_unclaimed()["candidates"] == 0
        age(row, 49)
        assert sweep_unclaimed()["objects_removed"] == 1

    def test_a_clock_started_by_an_unknown_release_is_not_an_upload(self):
        """0.35 and earlier restamped the one clock they had."""
        row = store(owner=user())
        File.objects.filter(pk=row.pk).update(created_at=timezone.now() - LATER)
        age(row, 24 * 30)
        assert sweep_unclaimed()["candidates"] == 0


class TestTheWaysIn:
    PAYLOAD = {
        "service": "shop", "entity_type": "item", "entity_id": "1",
        "old_hashes": [], "new_hashes": [REF],
    }

    def _declared(self, row):
        row.refresh_from_db()
        return row.declared_claims

    def test_comm(self):
        row = store(owner=user())
        call("cdn.refs_sync", {**self.PAYLOAD, "owner_id": str(user().pk)})
        assert self._declared(row) == {"shop/item/1": True}

    def test_http(self, monkeypatch):
        from rest_framework.test import APIClient

        from stapel_cdn import views

        monkeypatch.setattr(views.RefSyncView, "permission_classes", [])
        row = store(owner=user())
        response = APIClient().post(
            "/cdn/api/v1/refs/sync/", {**self.PAYLOAD, "owner_id": str(user().pk)}, format="json"
        )
        assert response.status_code == 200, response.content
        assert self._declared(row) == {"shop/item/1": True}

    def test_bus(self):
        from stapel_cdn.intake import apply_ref_sync_event

        row = store(owner=user())
        apply_ref_sync_event(MagicMock(event_type="cdn.ref.sync", payload={**self.PAYLOAD, "owner_id": str(user().pk)}))
        assert self._declared(row) == {"shop/item/1": True}


class TestLawfulUse:
    """Each on the holder's side as well: the ref is accepted, the file stays."""

    def test_an_operator_edits_somebody_elses_listing(self):
        """Adds a photo of their own, keeps the seller's, and the seller takes the
        operator's off again later."""
        seller, operator = user("seller"), user("operator")
        theirs = store(owner=seller)
        added = store(owner=operator, file_hash="d" * 64)
        new = f"file/{'d' * 64}"
        hold("9", seller)
        assert may_use([REF, new], operator, held=[REF])
        assert apply_ref_sync("shop", "item", "9", [REF], [REF, new], seller.pk)["added"] == 1
        assert may_use([REF], seller, held=[REF, new])
        apply_ref_sync("shop", "item", "9", [REF, new], [REF], seller.pk)
        assert both_jobs(added) and exists(theirs)

    def test_an_entity_moves_to_another_owner(self):
        """The new owner edits it, declares themself, and discards it: the picture
        is still the first owner's."""
        first, second = user("first"), user("second")
        row = store(owner=first)
        hold("9", first)
        assert may_use([REF], second, held=[REF])
        hold("9", second)
        row.refresh_from_db()
        assert row.refs == ["shop/item/9"] and row.declared_claims == {"shop/item/9": False}
        let_go("9", second)
        assert both_jobs(row)

    def test_a_service_claims_for_a_user(self):
        """A draft made by a service attaches the user's photo."""
        customer = user("customer")
        row = store(owner=customer)
        assert may_use([REF], customer)
        call("cdn.refs_sync", {
            "service": "drafts", "entity_type": "draft", "entity_id": "1",
            "old_hashes": [], "new_hashes": [REF], "owner_id": str(customer.pk),
        })
        assert both_jobs(row)
        apply_ref_sync("drafts", "draft", "1", [REF], [])
        assert not both_jobs(row)

    def test_two_people_upload_identical_bytes(self):
        """Each claim is on its owner's row, and neither release takes the other's."""
        one, two = user("one"), user("two")
        first = store(owner=one, name="one.pdf")
        second = store(owner=two, name="two.pdf")
        for person in (one, two):
            assert may_use([REF], person)
        hold("1", one)
        hold("2", two)
        first.refresh_from_db()
        second.refresh_from_db()
        assert (first.refs, second.refs) == (["shop/item/1"], ["shop/item/2"])
        let_go("1")
        assert not both_jobs(first)
        assert exists(second) and second.original.storage.exists(second.original.name)
        assert describe_refs([REF])["missing"] == []

    @pytest.mark.parametrize("declared", [True, False])
    def test_a_shared_file(self, declared):
        """Without an uploader: anybody uses it, nobody's release deletes it."""
        shared = store("avatar")
        ref = f"avatar/{HASH}"
        for name in ("a", "b"):
            assert may_use([ref], user(name))
            hold(name, user(name) if declared else None, ref)
        for name in ("a", "b"):
            let_go(name, user(name) if declared else None, ref)
        assert both_jobs(shared)

    def test_a_claim_is_moved_to_the_owners_row_when_it_declares_one(self):
        """An ownerless one is on every row; a proven one on its owner's alone."""
        first, second = store(owner=user("a"), name="a.pdf"), store(owner=user("b"), name="b.pdf")
        hold()
        for row in (first, second):
            row.refresh_from_db()
            assert row.refs == ["shop/item/1"] and row.declared_claims is None
        assert hold(owner=user("b"))["added"] == 0
        first.refresh_from_db()
        second.refresh_from_db()
        assert (first.refs, second.refs) == ([], ["shop/item/1"])
        assert both_jobs(first)  # nobody released it


class TestErasures:
    def test_an_entity_erasure_leaves_a_file_of_another_owner(self):
        from stapel_cdn.erasure import erase

        theirs, own = store(owner=user("a")), store(owner=user("b"), file_hash="d" * 64)
        apply_ref_sync("rec", "recording", "5", [], [REF], user("b").pk)
        apply_ref_sync("rec", "recording", "5", [], [f"file/{'d' * 64}"], user("b").pk)
        counts = erase("recording", "5")
        assert (counts["objects_removed"], counts["objects_kept_referenced"]) == (1, 1)
        assert exists(theirs) and not exists(own)
        assert both_jobs(theirs)

    def test_a_merge_keeps_what_the_claims_declared(self):
        from stapel_cdn.actions import handle_user_merged

        guest, survivor = user("guest"), user("survivor")
        kept = store(owner=survivor)
        store(owner=guest)
        hold("1", guest)
        hold("2", survivor)
        handle_user_merged(MagicMock(
            payload={"from_user_id": str(guest.pk), "into_user_id": str(survivor.pk)}
        ))
        kept.refresh_from_db()
        assert sorted(kept.refs) == ["shop/item/1", "shop/item/2"]
        assert kept.declared_claims == {"shop/item/1": True, "shop/item/2": True}
