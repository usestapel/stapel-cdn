"""Location metadata never reaches storage: originals and every variant.

Fixtures are real encoded images (Pillow / libvips) carrying a GPS IFD, a
camera MakerNote-free EXIF with Orientation, XMP and IPTC location fields.
"""
import glob
import io
import os
import struct
from io import StringIO

import pyvips
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import override_settings
from PIL import Image as PILImage

from stapel_cdn import geostrip
from stapel_cdn.models import Image

pytestmark = pytest.mark.django_db

XMP = (
    b'<?xpacket begin="" id="W5M0MpCehiHzreSzNTczkc9d"?><x:xmpmeta xmlns:x="adobe:ns:meta/">'
    b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
    b'<rdf:Description xmlns:exif="http://ns.adobe.com/exif/1.0/" '
    b'xmlns:photoshop="http://ns.adobe.com/photoshop/1.0/" '
    b'xmlns:dc="http://purl.org/dc/elements/1.1/" exif:GPSLatitude="52,31.2N" '
    b'exif:GPSLongitude="13,24.8E" photoshop:City="Berlin" dc:title="keep me">'
    b"<photoshop:Country>Germany</photoshop:Country></rdf:Description></rdf:RDF></x:xmpmeta>"
    b'<?xpacket end="w"?>'
)


def _exif(orientation=6, gps=True) -> bytes:
    exif = PILImage.Exif()
    exif[0x0112] = orientation
    exif[0x010F] = "AcmeCam"
    if gps:
        ifd = exif.get_ifd(0x8825)
        ifd[1], ifd[2], ifd[3], ifd[4] = "N", (52.0, 31.0, 12.0), "E", (13.0, 24.0, 5.0)
    return exif.tobytes()


def _pixels(size=(640, 480)):
    return PILImage.new("RGB", size, color=(200, 30, 30))


def _app13_iptc() -> bytes:
    def ds(num, text):
        t = text.encode()
        return b"\x1c\x02" + bytes([num]) + struct.pack(">H", len(t)) + t

    iptc = ds(5, "Title kept") + ds(90, "Berlin") + ds(101, "Germany")
    block = b"8BIM" + struct.pack(">H", 0x0404) + b"\x00\x00" + struct.pack(">I", len(iptc)) + iptc
    if len(iptc) % 2:
        block += b"\x00"
    return b"Photoshop 3.0\x00" + block


def jpeg_with_gps(**kw) -> bytes:
    buf = io.BytesIO()
    _pixels(kw.get("size", (640, 480))).save(buf, "JPEG", exif=_exif(kw.get("orientation", 6)), quality=90)
    data = buf.getvalue()
    # Append XMP + IPTC segments after SOI.
    xmp = b"http://ns.adobe.com/xap/1.0/\x00" + XMP
    seg = lambda marker, body: b"\xff" + bytes([marker]) + struct.pack(">H", len(body) + 2) + body  # noqa: E731
    return data[:2] + seg(0xE1, xmp) + seg(0xED, _app13_iptc()) + data[2:]


def png_with_gps() -> bytes:
    buf = io.BytesIO()
    _pixels().save(buf, "PNG", exif=_exif())
    data = buf.getvalue()
    # Add a compressed iTXt XMP chunk before IEND.
    import zlib

    body = b"XML:com.adobe.xmp\x00\x01\x00\x00\x00" + zlib.compress(XMP)
    chunk = struct.pack(">I", len(body)) + b"iTXt" + body + struct.pack(">I", zlib.crc32(b"iTXt" + body))
    return data[:-12] + chunk + data[-12:]


def webp_with_gps() -> bytes:
    buf = io.BytesIO()
    _pixels().save(buf, "WEBP", exif=_exif(), xmp=XMP)
    return buf.getvalue()


def can_encode_heic() -> bool:
    try:
        pyvips.Image.black(8, 8).heifsave_buffer()
    except Exception:
        return False
    return True


needs_heic = pytest.mark.skipif(not can_encode_heic(), reason="this libvips build cannot encode HEIC")


def heic_with_gps() -> bytes:
    image = (pyvips.Image.black(640, 480, bands=3) + 128).copy()
    image.set_type(pyvips.GValue.blob_type, "exif-data", _exif(orientation=1))
    return image.heifsave_buffer(Q=50)


def vips_location_fields(data: bytes) -> list[str]:
    image = pyvips.Image.new_from_buffer(data, "")
    return [f for f in image.get_fields() if "gps" in f.lower()]


MARKERS = (b"GPSLatitude", b"GPSLongitude", b"Berlin", b"Germany", b"52,31.2N")


def assert_no_location(data: bytes, name=""):
    assert vips_location_fields(data) == [], f"{name}: GPS fields survive"
    for marker in MARKERS:
        assert marker not in data, f"{name}: {marker!r} survives"
    try:
        exif = PILImage.open(io.BytesIO(data)).getexif()
    except Exception:
        return
    assert not exif.get_ifd(0x8825), f"{name}: GPS IFD survives"
    assert 0x8825 not in exif


FORMATS = {
    "jpeg": jpeg_with_gps,
    "png": png_with_gps,
    "webp": webp_with_gps,
}


@pytest.fixture(autouse=True)
def _media(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)
    return tmp_path


def _make(data, name, **kw):
    from stapel_core.django.users.models import User
    from unittest.mock import patch

    user, _ = User.objects.get_or_create(username="u", defaults={"email": "u@example.com"})
    with patch("stapel_cdn.tasks.process_image_async"):
        return Image.objects.create(
            file_hash=Image.calculate_file_hash(SimpleUploadedFile(name, data)),
            original=SimpleUploadedFile(name, data, content_type="image/x"),
            original_filename=name,
            file_extension=os.path.splitext(name)[1],
            type="avatar",
            uploaded_by=user,
            **kw,
        )


class TestFixturesCarryLocation:
    """The fixtures are not vacuous: each does hold a GPS IFD."""

    @pytest.mark.parametrize(
        "make",
        [jpeg_with_gps, png_with_gps, webp_with_gps, pytest.param(heic_with_gps, marks=needs_heic)],
    )
    def test_fixture_has_gps(self, make):
        data = make()
        assert vips_location_fields(data)


class TestStripLocation:
    @pytest.mark.parametrize("fmt", ["jpeg", "png", "webp"])
    def test_pure_strip_keeps_pixels_and_orientation(self, fmt):
        data = FORMATS[fmt]()
        clean = geostrip.strip_location(data)
        assert clean != data
        assert_no_location(clean, fmt)
        before = PILImage.open(io.BytesIO(data))
        after = PILImage.open(io.BytesIO(clean))
        assert after.getexif().get(0x0112) == 6
        assert after.getexif().get(0x010F) == "AcmeCam"
        assert after.size == before.size
        assert after.convert("RGB").tobytes() == before.convert("RGB").tobytes()

    def test_jpeg_is_rewritten_in_place_without_reencoding(self):
        data = jpeg_with_gps()
        clean = geostrip.strip_location(data)
        assert len(clean) == len(data)
        sos = data.index(b"\xff\xda")
        assert clean[clean.index(b"\xff\xda") :] == data[sos:]
        assert b"keep me" in clean and b"Title kept" in clean

    @needs_heic
    def test_heic_strip_is_size_preserving(self):
        data = heic_with_gps()
        clean = geostrip.strip_location(data)
        assert len(clean) == len(data) and clean != data
        assert_no_location(clean, "heic")

    def test_idempotent_and_identity_when_clean(self):
        clean = geostrip.strip_location(jpeg_with_gps())
        assert geostrip.strip_location(clean) is clean
        plain = io.BytesIO()
        _pixels().save(plain, "JPEG")
        raw = plain.getvalue()
        assert geostrip.strip_location(raw) is raw

    def test_real_heic_without_gps_is_untouched(self, tiny_heic_bytes):
        assert geostrip.strip_location(tiny_heic_bytes) is tiny_heic_bytes

    def test_non_image_and_gif_pass_through(self):
        assert geostrip.strip_location(b"hello") == b"hello"
        gif = io.BytesIO()
        _pixels((8, 8)).save(gif, "GIF")
        assert geostrip.strip_location(gif.getvalue()) == gif.getvalue()

    def test_truncated_metadata_raises(self):
        data = jpeg_with_gps()
        with pytest.raises(geostrip.GeoStripError):
            geostrip.strip_location(data[:30])


class TestUploadedOriginalAndVariants:
    @pytest.mark.parametrize("make", [jpeg_with_gps, png_with_gps, webp_with_gps])
    def test_stored_original_and_every_variant_are_clean(self, make, _media):
        from stapel_cdn.services import ImageProcessingService

        data = make()
        ext = {jpeg_with_gps: ".jpg", png_with_gps: ".png", webp_with_gps: ".webp"}[make]
        image = _make(data, "p" + ext)
        stored = open(image.original.path, "rb").read()
        assert_no_location(stored, "original")
        assert image.original_size == len(stored)
        assert image.file_hash == Image.calculate_file_hash(SimpleUploadedFile("x", data))

        ImageProcessingService.process_image(image)
        variants = [
            p for p in glob.glob(os.path.join(str(_media), "**", "*.webp"), recursive=True)
            if os.path.abspath(p) != os.path.abspath(image.original.path)
        ]
        assert len(variants) >= 8
        for path in variants:
            assert_no_location(open(path, "rb").read(), os.path.basename(path))

    def test_orientation_is_honoured_in_original_and_variants(self, _media):
        from stapel_cdn.services import ImageProcessingService

        # 640x480 stored with Orientation=6 displays as 480x640 (portrait).
        image = _make(jpeg_with_gps(orientation=6), "p.jpg")
        stored = PILImage.open(image.original.path)
        assert stored.getexif()[0x0112] == 6
        ImageProcessingService.process_image(image)
        sizes = {
            os.path.basename(p): PILImage.open(p).size
            for p in glob.glob(os.path.join(str(_media), "**", "*.webp"), recursive=True)
        }
        assert sizes, "no variants rendered"
        for name, (w, h) in sizes.items():
            assert h > w, f"{name} is not portrait: {w}x{h}"
        meta = {(e["tier"], e["branch"]): (e["width"], e["height"]) for e in image.variants_meta}
        for (w, h) in meta.values():
            assert h > w

    def test_setting_off_keeps_original_bytes(self, _media):
        data = jpeg_with_gps()
        with override_settings(STAPEL_CDN={"STRIP_LOCATION_METADATA": False}):
            image = _make(data, "p.jpg")
        assert open(image.original.path, "rb").read() == data

    def test_upload_endpoint_stores_a_clean_original(self, _media):
        from rest_framework.test import APIClient
        from stapel_core.django.users.models import User

        user = User.objects.create_user(username="up", email="up@example.com", password="x-pass-123")
        client = APIClient()
        client.force_authenticate(user)
        from unittest.mock import patch

        with patch("stapel_cdn.tasks.process_image_async"):
            response = client.post(
                "/cdn/api/v1/upload/avatar/",
                {"file": SimpleUploadedFile("geo.jpg", jpeg_with_gps(), content_type="image/jpeg")},
                format="multipart",
            )
        assert response.status_code in (200, 201), response.content
        image = Image.objects.get(uploaded_by=user)
        assert_no_location(open(image.original.path, "rb").read(), "uploaded")


class TestHeic:
    @needs_heic
    def test_heic_original_is_clean(self, _media):
        from conftest import heic_decodable

        if not heic_decodable():
            pytest.skip("no heifload in this libvips build")
        image = _make(heic_with_gps(), "p.heic")
        assert_no_location(open(image.original.path, "rb").read(), "heic")


class TestCommand:
    def _legacy(self, data, name, _media):
        """A row stored before 0.34: original written raw."""
        with override_settings(STAPEL_CDN={"STRIP_LOCATION_METADATA": False}):
            return _make(data, name)

    def _run(self, *args):
        out = StringIO()
        call_command("cdn_strip_location_metadata", *args, stdout=out, stderr=StringIO())
        return out.getvalue()

    def test_dry_run_then_strip_then_idempotent(self, _media):
        from stapel_cdn.services import ImageProcessingService

        image = self._legacy(jpeg_with_gps(), "p.jpg", _media)
        ImageProcessingService.process_image(image)
        path = image.original.path
        raw = open(path, "rb").read()
        assert vips_location_fields(raw)

        report = self._run("--dry-run")
        assert "would strip 1 original(s)" in report
        assert open(path, "rb").read() == raw

        report = self._run()
        assert "stripped 1 original(s)" in report and "0 failed" in report
        clean = open(path, "rb").read()
        assert_no_location(clean, "original")
        image.refresh_from_db()
        assert image.original_size == len(clean)
        assert PILImage.open(path).getexif()[0x0112] == 6
        for p in glob.glob(os.path.join(str(_media), "**", "*.webp"), recursive=True):
            assert_no_location(open(p, "rb").read(), p)

        report = self._run()
        assert "stripped 0 original(s)" in report and "1 already clean" in report
        assert open(path, "rb").read() == clean
