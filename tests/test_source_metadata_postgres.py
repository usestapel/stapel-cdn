"""Source metadata against a real JSONB column (Postgres only).

SQLite stores any JSON text; PostgreSQL JSONB refuses ``\\u0000`` and lone
surrogates and is where a hostile EXIF/XMP block would break an upload or a
backfill. Every hostile input below goes through the real path (the
sanitiser child and ``validate_source_metadata``) into a real row, and the
inversion proves the column would have refused the unsanitised value. Run with
``STAPEL_TEST_PG_HOST=localhost`` (see ``conftest._test_database``).
"""
import io
import json

import pytest
from django.db import DataError, connection, transaction
from PIL import Image as PILImage

from stapel_cdn.models import Image
from stapel_cdn.source_metadata import META_CAP, validate_source_metadata
from stapel_cdn.tests.test_source_metadata import _iptc_segment, _jpeg, _make, _seg
from stapel_cdn.tests.test_source_metadata import admin_site, audit, location_kept  # noqa: F401 -- fixtures

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.skipif(connection.vendor != "postgresql", reason="JSONB needs Postgres"),
]


@pytest.fixture(autouse=True)
def _media(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)
    settings.STAPEL_CDN = {"ASSET_TYPES": ("avatar", "product"), "STRIP_LOCATION_METADATA": True}


def _roundtrip(image):
    stored = Image.objects.get(pk=image.pk).source_metadata
    assert stored == image.source_metadata
    assert len(json.dumps(stored).encode()) <= META_CAP
    return stored


def test_the_column_refuses_what_the_boundary_removes():
    """Inversion: without the boundary these values would not be storable."""
    row = _make(_jpeg())
    for hostile in ({"v": 1, "x": "a\x00b"}, {"v": 1, "x": "\ud800"}):
        with pytest.raises((DataError, UnicodeEncodeError)), transaction.atomic():
            Image.objects.filter(pk=row.pk).update(source_metadata=hostile)


def test_nul_bytes_and_invalid_utf8_from_a_real_file():
    exif = PILImage.Exif()
    exif[0x010F] = b"Ac\x00me\xff\xfeCam"
    exif[0x0110] = "Mo\x00del"
    segments = _iptc_segment((90, b"Ber\x00lin\xc3\x28"), (120, b"\x00" * 300))
    stored = _roundtrip(_make(_jpeg(exif=exif.tobytes(), segments=segments)))
    assert "\x00" not in json.dumps(stored, ensure_ascii=False)


def test_five_megabyte_xmp_from_a_real_file():
    buf = io.BytesIO()
    PILImage.new("RGB", (32, 32)).save(buf, "WEBP", xmp=b"<x:xmpmeta>" + b"\x00A" * (2_600_000) + b"</x:xmpmeta>")
    stored = _roundtrip(_make(buf.getvalue(), "x.webp"))
    assert set(stored["xmp"]) == {"omitted"}


def test_xmp_full_of_markup_and_controls_from_a_real_file():
    xmp = b"http://ns.adobe.com/xap/1.0/\x00<x:xmpmeta>" + b"<script>\x01\x02\x7f</script>\x00" * 2000 + b"</x:xmpmeta>"
    stored = _roundtrip(_make(_jpeg(segments=_seg(0xE1, xmp[:65000]))))
    assert isinstance(stored["xmp"], (str, dict))


@pytest.mark.parametrize("raw", [
    b"[" * 100_000 + b"]" * 100_000,
    json.dumps({"v": 1, "exif": {"a": {"b": {"c": {"d": "e"}}}}}).encode(),
    '{"v": 1, "exif": {"k\\u0000": "v\\u0000\\ud800"}, "iptc": {"90:City": ["a\\u0000", {"omitted": "1 bytes"}]}}'.encode(),
    json.dumps({"v": 1, "xmp": "A" * (5 * 1024 * 1024)}).encode(),
    b"\xff\xfe\xfd",
])
def test_hostile_worker_documents_store_or_drop(raw):
    meta = validate_source_metadata(raw)
    row = _make(_jpeg())
    Image.objects.filter(pk=row.pk).update(source_metadata=meta)
    assert Image.objects.get(pk=row.pk).source_metadata == meta


def test_the_has_location_lookup_runs_on_jsonb(audit, location_kept):  # noqa: F811
    from stapel_cdn.tests.test_strip_location import jpeg_with_gps

    from stapel_cdn.admin import HasLocationFilter

    located = _make(jpeg_with_gps(size=(32, 24)), "g.jpg")
    buf = io.BytesIO()
    PILImage.new("RGB", (8, 8)).save(buf, "PNG")
    plain = _make(buf.getvalue(), "n.png")
    other = io.BytesIO()
    PILImage.new("RGB", (8, 8), (9, 9, 9)).save(other, "PNG")
    legacy = _make(other.getvalue(), "l.png")
    Image.objects.filter(pk=legacy.pk).update(source_metadata=None)

    class Request:
        class user:
            is_active = True

            @staticmethod
            def has_perm(perm):
                return True

    def run(value):
        f = HasLocationFilter(Request, {"has_location": [value]}, Image, None)
        return sorted(i.pk for i in f.queryset(Request, Image.objects.all()))

    assert run("yes") == [located.pk]
    assert run("no") == sorted([plain.pk, legacy.pk])
    assert [p["value"] for _, p in audit if p["event"] == "cdn.source_metadata_filtered"] == ["yes", "no"]


@pytest.mark.usefixtures("admin_site")
def test_no_private_lookup_filters_the_changelist_on_jsonb():
    """The admin oracle was first measured on Postgres JSONB (key transforms,
    ``__contains``, ``__has_key`` all run there); the gate holds on it."""
    from stapel_cdn.tests.test_admin_private_fields import _clients, _leaks, _rows

    _rows()
    assert _leaks(_clients()) == []


@pytest.mark.usefixtures("admin_site")
def test_the_gate_sees_the_jsonb_oracle():
    from unittest.mock import patch

    from django.contrib import admin

    from stapel_cdn.admin import PrivateFieldsAdminMixin
    from stapel_cdn.tests.test_admin_private_fields import _clients, _leaks, _rows

    _rows()

    def unguarded(self, lookup, value, request=None):
        return admin.ModelAdmin.lookup_allowed(self, lookup, value, request)

    with patch.object(PrivateFieldsAdminMixin, "lookup_allowed", unguarded):
        leaks = _leaks(_clients())
    probes = {probe for _, _, probe, _ in leaks}
    assert any("gps__lat__gt" in p for p in probes) and any("__contains=" in p for p in probes)
