"""``cdn_sweep_unclaimed --dry-run --as-of +49h --json``: the operator's and
the fleet seam test's proof that a held ref is not in the sweep's sights."""
import json
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from stapel_core.django.cdn.ref_sync import sync_cdn_refs
from stapel_cdn.management.commands.cdn_sweep_unclaimed import parse_as_of
from stapel_cdn.models import Image
from stapel_cdn.services import apply_ref_sync

pytestmark = pytest.mark.django_db


def _image(hash_="aa" * 32):
    return Image.objects.create(
        file_hash=hash_, original_filename="p.jpg", file_extension=".jpg",
        type="product", original_width=1, original_height=1, original_size=1, refs=[],
    )


def _probe(*args):
    out = StringIO()
    call_command("cdn_sweep_unclaimed", *args, stdout=out)
    return json.loads(out.getvalue())


def test_as_of_without_dry_run_is_refused():
    _image()
    with pytest.raises(CommandError, match="only with --dry-run"):
        call_command("cdn_sweep_unclaimed", "--as-of", "+49h")
    assert Image.objects.count() == 1


def test_probe_lists_the_unclaimed_and_not_the_held():
    held, loose = _image("aa" * 32), _image("bb" * 32)
    sync_cdn_refs("shop", "product", 1, [], [f"product/{held.file_hash}"])

    now = _probe("--dry-run", "--json")
    assert now["candidates"] == []  # nothing is a TTL old yet

    later = _probe("--dry-run", "--as-of", "+49h", "--json")
    assert later["dry_run"] is True
    assert [c["ref"] for c in later["candidates"]] == [f"product/{loose.file_hash}"]
    assert later["candidates"][0] == {
        "ref": f"product/{loose.file_hash}",
        "row_id": loose.pk,
        "claimed_sibling": False,
        "blob_would_unlink": True,
    }
    assert later["candidate_count"] == 1
    assert later["unique_refs"] == 1
    assert later["blobs_to_unlink"] == 1
    assert Image.objects.count() == 2  # a probe deletes nothing


def test_probe_sees_the_ref_that_no_claim_covers():
    image = _image()
    assert [
        c["ref"] for c in _probe("--dry-run", "--as-of", "+49h", "--json")["candidates"]
    ] == [f"product/{image.file_hash}"]


@pytest.mark.parametrize("declared", [True, False])
def test_a_younger_owner_duplicate_of_a_claimed_ref_is_told_apart(declared):
    """Two rows, one ref. Claimed in its uploader's name, one is untouchable and
    the other a candidate that must say a claimed sibling holds the bytes. A
    claim that names no owner holds them both."""
    from stapel_core.django.users.models import User

    a = User.objects.create_user(username="a", email="a@x.example", password="x")
    b = User.objects.create_user(username="b", email="b@x.example", password="x")
    h = "cc" * 32
    held = _image(h)
    held.uploaded_by = a
    held.save()
    dup = Image.objects.create(
        file_hash=h, original_filename="p.jpg", file_extension=".jpg",
        type="product", original_width=1, original_height=1, original_size=1,
        refs=[], uploaded_by=b,
    )
    apply_ref_sync("shop", "product", "1", [], [f"product/{h}"], a.pk if declared else None)
    held.refresh_from_db()
    dup.refresh_from_db()
    assert held.refs and bool(dup.refs) is not declared

    out = _probe("--dry-run", "--as-of", "+49h", "--json")
    if not declared:
        assert out["candidates"] == [] and out["blobs_to_unlink"] == 0
        return
    assert out["candidates"] == [{
        "ref": f"product/{h}",
        "row_id": dup.pk,
        "claimed_sibling": True,
        "blob_would_unlink": False,
    }]
    assert out["candidate_count"] == 1
    assert out["unique_refs"] == 1
    assert out["blobs_to_unlink"] == 0


def test_two_unclaimed_duplicates_unlink_the_blob_once():
    from stapel_core.django.users.models import User

    a = User.objects.create_user(username="a", email="a@x.example", password="x")
    b = User.objects.create_user(username="b", email="b@x.example", password="x")
    h = "dd" * 32
    for u in (a, b):
        Image.objects.create(
            file_hash=h, original_filename="p.jpg", file_extension=".jpg",
            type="product", original_width=1, original_height=1, original_size=1,
            refs=[], uploaded_by=u,
        )
    out = _probe("--dry-run", "--as-of", "+49h", "--json")
    assert out["candidate_count"] == 2
    assert out["unique_refs"] == 1
    assert out["blobs_to_unlink"] == 1
    assert all(c["blob_would_unlink"] and not c["claimed_sibling"] for c in out["candidates"])


def test_json_without_dry_run_is_the_real_sweep_report():
    payload = _probe("--json")
    assert payload["dry_run"] is False
    assert payload["candidates"] == 0


def test_text_output_is_unchanged():
    out = StringIO()
    call_command("cdn_sweep_unclaimed", "--dry-run", stdout=out)
    assert out.getvalue().strip() == "would reap 0 object(s), 0 blob(s) unlinked, 0 stranded"


def test_parse_as_of_forms():
    base = timezone.now()
    assert (parse_as_of("+49h", base=base) - base).total_seconds() == 49 * 3600
    assert (parse_as_of("+2d", base=base) - base).days == 2
    assert (parse_as_of("+30m", base=base) - base).total_seconds() == 1800
    assert parse_as_of("2030-01-01T00:00:00").year == 2030
    with pytest.raises(CommandError):
        parse_as_of("tomorrow")
