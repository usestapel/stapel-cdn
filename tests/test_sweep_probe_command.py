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
    assert later["candidates"] == [f"product/{loose.file_hash}"]
    assert later["candidate_count"] == 1
    assert Image.objects.count() == 2  # a probe deletes nothing


def test_probe_sees_the_ref_that_no_claim_covers():
    image = _image()
    assert _probe("--dry-run", "--as-of", "+49h", "--json")["candidates"] == [
        f"product/{image.file_hash}"
    ]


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
