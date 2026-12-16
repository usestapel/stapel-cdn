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

from stapel_cdn.models import Audio, File, Image, Video
from stapel_cdn.testing import sweep_survival

pytestmark = pytest.mark.django_db

OWN = (Image, Video, File, Audio)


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
