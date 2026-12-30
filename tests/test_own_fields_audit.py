"""stapel-cdn's own columns are bookkeeping, never "refs held outside a claim".

``cdn_claims_audit`` (stapel-core) walks every text and JSON column for the
hash-ref shape. The CDN stores its own derived variant URLs and the holders'
claim keys, both of which can match it; without ``CDN_EXEMPT_FIELDS`` a host
running the audit at boot would be told the CDN holds media outside a claim.
"""
import json
from io import StringIO

import pytest
from django.core.management import call_command
from stapel_core.django.cdn.checks import unsanctioned_media_fields
from stapel_core.django.cdn.claims import exempt_fields
from stapel_core.django.management.commands.cdn_claims_audit import (
    Command,
    audited_fields,
)
from stapel_core.django.users.models import User

from stapel_cdn.models import Audio, File, Image, PendingErasure, Video
from stapel_cdn.testing import sweep_survival
from stapel_cdn.tests.claimapp.models import Sloppy

pytestmark = pytest.mark.django_db

OWN = (Image, Video, File, Audio, PendingErasure)


def _audit():
    out = StringIO()
    try:
        call_command(Command(), "--json", stdout=out)
    except Exception:  # exit 1 on a hit; the JSON is on stdout either way
        pass
    return json.loads(out.getvalue())


def test_own_models_declare_a_reason_for_every_exemption():
    for model in OWN:
        for name, reason in exempt_fields(model).items():
            assert reason.strip(), f"{model.__name__}.{name}: exemption without a reason"
    assert "variants_meta" in exempt_fields(Image)
    assert "refs" in exempt_fields(Image)


def test_no_own_column_is_a_media_named_field():
    assert unsanctioned_media_fields(list(OWN)) == []


def test_audit_reads_no_own_column_that_carries_refs():
    audited = {f"{m.__name__}.{f.name}" for m in OWN for f in audited_fields(m)}
    assert "Image.variants_meta" not in audited
    assert "Image.refs" not in audited
    assert not any(a.endswith(".refs") for a in audited)


def test_audit_is_clean_over_a_processed_upload_with_a_hash_shaped_claim_key():
    user = User.objects.create_user(username="a", email="a@example.com", password="x")
    with sweep_survival() as media:
        ref = media.upload_image(user, kind="product")
        media.flush_commit_hooks()
    image = Image.objects.get(file_hash=ref.split("/")[1])
    # a holder whose entity id is itself a content hash
    image.refs = [f"shop/doc/{'ab' * 32}", f"shop/{'cd' * 32}/1"]
    image.variants_meta = [
        {"tier": 256, "branch": "w", "url": image.get_variant_url(256), "width": 1, "height": 1}
    ]
    image.save()

    report = _audit()
    own = [h for h in report["hits"] if h["model"].startswith("cdn.")]
    assert own == []
    assert report["models"] > 0


def test_a_log_that_names_a_path_is_not_a_ref_and_a_hosts_text_field_still_is():
    path = f"/srv/media/product/{'ab' * 32}/original.jpg"
    Image.objects.create(
        file_hash="ab" * 32, original_filename="p.jpg", file_extension=".jpg", type="product",
        original_width=1, original_height=1, original_size=1, refs=[],
        processing_log=f"[2026-01-01] THUMBNAIL ERROR: unable to load from file {path}",
    )
    assert _audit()["hits"] == []
    Sloppy.objects.create(pointer=f"product/{'ab' * 32}")
    assert [(h["model"].split(".")[-1], h["field"]) for h in _audit()["hits"]] == [("Sloppy", "pointer")]


def test_only_the_log_column_itself_is_exempt():
    """By model and name: another text column of the same model is still read."""
    audited = {f.name for f in audited_fields(Image)}
    assert "processing_log" not in audited and "original_filename" in audited


def test_an_open_erasure_of_a_file_is_not_a_ref():
    PendingErasure.objects.create(
        correlation_id="c-1", subject="s", subject_type="file", subject_key=f"file/{'ab' * 32}",
        counts={"removed": [f"file/{'ab' * 32}"]},
    )
    assert _audit()["hits"] == []


@pytest.mark.parametrize("model,prefix", [
    (Image, "product"), (Video, "video"), (File, "private/file"), (Audio, "private/audio"),
])
def test_a_name_that_is_still_to_go_is_not_a_ref(model, prefix):
    model.objects.create(
        file_hash="ab" * 32, original_filename="media-1", file_extension="", original_size=1,
        old_name=f"{prefix}/{'ab' * 32}/p.jpg",
    )
    assert _audit()["hits"] == []
