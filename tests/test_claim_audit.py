"""``cdn_audit_claims`` counts, ``cdn_repair_released`` unstamps."""
import json
from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import CommandError, call_command
from django.utils import timezone

from stapel_cdn import claim_audit, marks
from stapel_cdn.collection import collect_released
from stapel_cdn.erasure import media_models
from stapel_cdn.models import File
from stapel_cdn.services import apply_ref_sync, sweep_unclaimed
from stapel_cdn.tests.test_collection import (  # noqa: F401
    HASH, age, exists, media_root, released, store, user,
)

pytestmark = pytest.mark.django_db


def run(command, *args):
    out = StringIO()
    call_command(command, *args, stdout=out)
    return out.getvalue()


def as_json(command, *args):
    return json.loads(run(command, "--json", *args))


def everything():
    return [list(m.objects.order_by("pk").values()) for m in media_models()]


def held(number, uploader, entity, declared=None, kind=("shop", "item")):
    digest = f"{number:064x}"
    row = store(file_hash=digest, owner=uploader)
    apply_ref_sync(*kind, str(entity), [], [f"file/{digest}"], declared and declared.pk)
    return row


def released_before(number=1, **fields):
    """As 0.36.2 left it: stamped, whoever released it."""
    row = store(file_hash=f"{number:064x}", owner=user())
    stamp = timezone.now() - timedelta(days=30)
    File.objects.filter(pk=row.pk).update(
        **{"released_at": stamp, "unreferenced_since": stamp, **fields}
    )
    return row


class TestAudit:
    def test_counts_and_changes_nothing(self):
        a, b = user("a"), user("b")
        held(1, a, 1, declared=a)
        held(2, a, 2, declared=b)
        held(3, a, 3)
        held(4, None, 4)
        released_before(5)
        released(file_hash="6" * 64)
        before = everything()
        report = as_json("cdn_audit_claims")
        assert report == {
            "own": 1, "other": 1, "shared": 1, "unknown": 1,
            "released_by_owner": 1, "released_by_others": 1,
            "held_files": 3, "held_bytes": 15, "kept_files": 1, "kept_bytes": 5,
            "unowned_files": 1, "holders": {"shop/item": {"own": 1, "other": 1, "shared": 1, "unknown": 1}},
        }
        text = run("cdn_audit_claims")
        assert text == (
            "shop/item: own=1 other=1 shared=1 unknown=1\n"
            "cdn_audit_claims summary: own=1 other=1 shared=1 unknown=1 "
            "released_by_owner=1 released_by_others=1 held_files=3 held_bytes=15 "
            "kept_files=1 kept_bytes=5 unowned_files=1\n"
        )
        assert everything() == before

    def test_what_was_released_without_an_owner_is_counted_with_its_size(self):
        """No reference, no clock and no other sign on the row."""
        a = user("a")
        for number in (1, 2, 3):
            held(number, a, number)
            apply_ref_sync("shop", "item", str(number), [f"file/{number:064x}"], [])
        row = store(file_hash="e" * 64, owner=a, data=b"joined")  # collection.keep
        File.objects.filter(pk=row.pk).update(uncollectable_since=timezone.now())
        store(file_hash="f" * 64, owner=a)  # never claimed: the sweep's
        report = as_json("cdn_audit_claims")
        assert (report["kept_files"], report["kept_bytes"]) == (4, 21)
        assert (report["held_files"], report["released_by_others"]) == (0, 0)

    def test_a_claim_on_two_uploads_counts_once(self, monkeypatch):
        monkeypatch.setattr(claim_audit, "BATCH", 1)
        store(owner=user("a"))
        store(owner=user("b"), name="b.pdf")
        apply_ref_sync("shop", "item", "1", [], [f"file/{HASH}"])
        report = as_json("cdn_audit_claims")
        assert report["unknown"] == 1
        assert (report["held_files"], report["held_bytes"]) == (2, 5)

    @pytest.mark.parametrize("batch", [1, 500])
    def test_the_same_bytes_under_two_types_with_one_claimed(self, monkeypatch, batch):
        monkeypatch.setattr(claim_audit, "BATCH", batch)
        owner = user("a")
        for kind, refs in (("avatar", []), ("listing", ["shop/item/1"]), ("cover", [])):
            store("avatar", name=f"{kind}.png", owner=owner, type=kind, refs=refs)
        report = as_json("cdn_audit_claims")
        assert report["holders"] == {"shop/item": {"own": 0, "other": 0, "shared": 0, "unknown": 1}}
        assert "unknown=1" in run("cdn_audit_claims", "--unowned")
        assert run("cdn_repair_released")

    def test_the_owner_of_an_entity_read_from_its_model(self):
        """Here an entity is another file and its owner that file's uploader."""
        a, b = user("a"), user("b")
        entity = {who: store(file_hash=c * 64, owner=who).pk for who, c in ((a, "e"), (b, "f"))}
        held(1, a, entity[a])
        held(2, a, entity[b])
        held(3, a, 10**6)
        held(4, a, "not-a-key")
        report = as_json("cdn_audit_claims", "--owner", "shop/item=cdn.File.uploaded_by")
        assert (report["own"], report["other"], report["unknown"]) == (1, 1, 2)

    def test_an_entity_that_is_the_account(self):
        a, b = user("a"), user("b")
        held(1, a, a.pk, kind=("profiles", "profile"))
        held(2, a, b.pk, kind=("profiles", "profile"))
        report = as_json("cdn_audit_claims", "--owner", "profiles/profile=id")
        assert (report["own"], report["other"]) == (1, 1)

    @pytest.mark.parametrize("bad", [
        "shop/item", "shop=id", "shop/item=", "shop/item=cdn.File", "shop/item=no.Such.field",
        "shop/item=cdn.File.no_such",
    ])
    def test_a_bad_owner_option(self, bad):
        with pytest.raises(CommandError, match="--owner"):
            run("cdn_audit_claims", "--owner", bad)


class TestRepair:
    def test_dry_run_by_default_then_apply_then_nothing(self):
        row = released_before()
        before = everything()
        assert run("cdn_repair_released") == (
            "cdn_repair_released summary: candidates=1 repaired=0 dry_run=1\n"
        )
        assert everything() == before
        assert as_json("cdn_repair_released", "--apply") == {
            "candidates": 1, "repaired": 1, "dry_run": False,
        }
        row.refresh_from_db()
        assert (row.released_at, row.unreferenced_since, row.owner_released_at) == (None,) * 3
        assert as_json("cdn_repair_released", "--apply")["candidates"] == 0
        collect_released(now=timezone.now() + timedelta(days=4000))
        sweep_unclaimed(now=timezone.now() + timedelta(days=4000))
        assert exists(row)

    def test_only_what_its_uploader_did_not_release(self):
        own = released(file_hash="a" * 64)
        restamped = released_before(2, owner_released_at=timezone.now() - timedelta(days=60))
        never = store(file_hash="c" * 64, owner=user())
        erased = released_before(4)
        marks.mark(erased, "somebody")
        interrupted = released_before(5, deleting_since=timezone.now())
        claimed = held(6, user(), 1)
        untouched = [own, never, erased, interrupted, claimed]
        before = [File.objects.filter(pk=r.pk).values().get() for r in untouched]
        assert as_json("cdn_repair_released", "--apply")["repaired"] == 1
        assert [File.objects.filter(pk=r.pk).values().get() for r in untouched] == before
        restamped.refresh_from_db()
        assert restamped.released_at is None

    def test_in_batches(self):
        for i in range(5):
            released_before(i)
        assert claim_audit.repair_released(dry_run=False, batch=2) == {
            "candidates": 5, "repaired": 5,
        }

    def test_a_row_claimed_meanwhile_is_left_alone(self):
        """The update asks the condition again."""
        row = released_before()
        real = claim_audit._to_repair
        calls = []

        def late(model):
            calls.append(model)
            if model is File and calls.count(File) == 2:
                apply_ref_sync("shop", "item", "1", [], [f"file/{1:064x}"])
            return real(model)

        claim_audit._to_repair, restore = late, real
        try:
            assert claim_audit.repair_released(dry_run=False)["repaired"] == 0
        finally:
            claim_audit._to_repair = restore
        row.refresh_from_db()
        assert row.refs == ["shop/item/1"]
