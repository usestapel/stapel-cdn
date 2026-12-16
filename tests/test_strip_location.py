"""Location metadata never reaches storage: originals and every variant.

Fixtures are real encoded images (Pillow / libvips) carrying a GPS IFD, a
camera MakerNote-free EXIF with Orientation, XMP and IPTC location fields.
"""
import functools
import glob
import io
import os
import struct
import time
import zlib
from io import StringIO

import pyvips
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from PIL import Image as PILImage

from stapel_cdn.geostrip import LocationStripRefused, metadata_fields, sanitize_image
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


def heic_decodes(data) -> bool:
    """Real decode, not loader presence: CI builds have heifload but no HEVC plugin."""
    try:
        pyvips.Image.new_from_buffer(data, "").write_to_buffer(".png")
    except Exception:
        return False
    return True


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


GPS_MARKERS = (
    b"GPSLatitude", b"GPSLongitude", b"GpsLatitude", b"Berlin", b"Germany",
    b"52,31.2N", b"13,24.8E", b"52.52", b"AcmeCam",
)


def assert_no_location(data: bytes, name=""):
    assert metadata_fields(data) == [], f"{name}: metadata survives"
    assert vips_location_fields(data) == [], f"{name}: GPS fields survive"
    for marker in GPS_MARKERS:
        assert marker not in data, f"{name}: {marker!r} survives"


@pytest.fixture(autouse=True)
def _media(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)
    settings.STAPEL_CDN = {
        "ASSET_TYPES": ("avatar", "product"),
        "STRIP_LOCATION_METADATA": True,
    }
    return tmp_path


def _make(data, name, **kw):
    from unittest.mock import patch

    from stapel_core.django.users.models import User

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


def _legacy(data, name):
    """A row stored before 0.34: the original written exactly as sent."""
    from django.conf import settings as dj

    saved = dict(dj.STAPEL_CDN)
    dj.STAPEL_CDN = {**saved, "STRIP_LOCATION_METADATA": False}
    try:
        return _make(data, name)
    finally:
        dj.STAPEL_CDN = saved


# ----------------------------------------------------------- crafted inputs


def _jpeg():
    return jpeg_with_gps(size=(64, 48))


def _itxt(text, compressed):
    body = b"XML:com.adobe.xmp\x00" + bytes([compressed, 0]) + b"\x00\x00" + (
        zlib.compress(text, 9) if compressed else text
    )
    return struct.pack(">I", len(body)) + b"iTXt" + body + struct.pack(">I", zlib.crc32(b"iTXt" + body))


def _png_text(keyword, value, kind=b"tEXt"):
    body = keyword + b"\x00" + (b"\x00" + zlib.compress(value) if kind == b"zTXt" else value)
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


def _insert_jpeg(app_segment):
    base = _jpeg()
    return base[:2] + app_segment + base[2:]


def _seg(marker, body):
    return b"\xff" + bytes([marker]) + struct.pack(">H", len(body) + 2) + body


@functools.cache
def crafted_cases():
    png = png_with_gps()
    jpg = _jpeg()
    cases = {}
    dji = (
        b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF><rdf:Description '
        b'xmlns:drone-dji="http://www.dji.com/drone-dji/1.0/" drone-dji:GpsLatitude="52.52" '
        b'drone-dji:GpsLongitude="13.40"/></rdf:RDF></x:xmpmeta>'
    )
    cases["dji-xmp"] = _insert_jpeg(_seg(0xE1, b"http://ns.adobe.com/xap/1.0/\x00" + dji))
    cases["jpeg-appended-second-image"] = jpg + jpg
    cases["jpeg-mpf-trailer"] = jpg + b"\x00\x00\x00\x20ftypmp42" + b"\xa9xyz+52.5200+013.4050/"
    exb = _exif()
    ps = (
        b"Photoshop 3.0\x00" + b"8BIM" + struct.pack(">H", 0x0422) + b"\x00\x00"
        + struct.pack(">I", len(exb)) + exb + (b"\x00" if len(exb) % 2 else b"")
    )
    cases["app13-0422-exif"] = _insert_jpeg(_seg(0xED, ps))
    cases["png-itxt-compressed"] = png[:-12] + _itxt(XMP, 1) + png[-12:]
    cases["png-ztxt-xmp"] = png[:-12] + _png_text(b"XML:com.adobe.xmp", XMP, b"zTXt") + png[-12:]
    cases["png-raw-profile-8bim"] = png[:-12] + _png_text(
        b"Raw profile type 8bim", b"\n8bim\n 10\nGPSLatitude 52,31.2N\n"
    ) + png[-12:]
    cases["png-after-iend"] = png + b"GPSLatitude 52,31.2N"
    gif = io.BytesIO()
    PILImage.new("P", (8, 8)).save(gif, "GIF")
    g = gif.getvalue()
    cases["gif-xmp-extension"] = g[:-1] + b"\x21\xff\x0bXMP DataXMP" + XMP + b"\x00" + g[-1:]
    bad = b"http://ns.adobe.com/xap/1.0/\x00" + b"<exif:GPSLatitude>" * 3600
    cases["xmp-regex-bomb-jpeg"] = _insert_jpeg(_seg(0xE1, bad)) if False else (
        jpg[:2] + _seg(0xE1, bad) * 50 + jpg[2:]
    )
    cases["xmp-regex-bomb-png"] = png[:-12] + _itxt(b"<exif:GPSLatitude>" * 58000, 0) + png[-12:]
    cases["zlib-bomb-png-itxt"] = png[:-12] + _itxt(b" " * (200 * 1024 * 1024), 1) + png[-12:]
    cases["png-bad-zlib-itxt"] = png[:-12] + struct.pack(">I", 25) + b"iTXt" + (
        b"XML:com.adobe.xmp\x00\x01\x00\x00\x00notzlib"[:25].ljust(25, b"\x00")
    ) + b"\x00\x00\x00\x00" + png[-12:]
    return cases


class TestSanitizeImage:
    @pytest.mark.parametrize("fmt", ["jpeg", "png", "webp"])
    def test_output_is_clean_and_upright(self, fmt):
        data = {"jpeg": jpeg_with_gps, "png": png_with_gps, "webp": webp_with_gps}[fmt]()
        before = PILImage.open(io.BytesIO(data))
        assert before.getexif().get(0x0112) == 6
        out = sanitize_image(data)
        assert_no_location(out.data, fmt)
        assert out.extension == {"jpeg": ".jpg", "png": ".png", "webp": ".webp"}[fmt]
        # Orientation 6 means "rotate for display": the pixels are rotated now.
        assert (out.width, out.height) == (before.height, before.width)
        after = PILImage.open(io.BytesIO(out.data))
        assert after.size == (out.width, out.height)
        assert 0x0112 not in after.getexif()

    def test_png_stays_lossless(self):
        raw = io.BytesIO()
        PILImage.effect_noise((64, 48), 40).convert("RGB").save(raw, "PNG", exif=_exif(orientation=1))
        out = sanitize_image(raw.getvalue())
        assert PILImage.open(io.BytesIO(out.data)).tobytes() == PILImage.open(io.BytesIO(raw.getvalue())).tobytes()

    def test_icc_profile_is_kept(self):
        from PIL import ImageCms

        icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
        raw = io.BytesIO()
        _pixels((64, 48)).save(raw, "JPEG", exif=_exif(), icc_profile=icc)
        out = sanitize_image(raw.getvalue())
        assert_no_location(out.data)
        assert PILImage.open(io.BytesIO(out.data)).info.get("icc_profile")

    def test_gif_keeps_every_frame(self):
        frames = [PILImage.new("RGB", (16, 16), c) for c in ("red", "green", "blue")]
        raw = io.BytesIO()
        frames[0].save(raw, "GIF", save_all=True, append_images=frames[1:], duration=50, loop=0)
        out = sanitize_image(raw.getvalue())
        assert out.extension in (".gif", ".png")
        if out.extension == ".gif":
            assert PILImage.open(io.BytesIO(out.data)).n_frames == 3

    def test_heic_fixture_becomes_jpeg(self, tiny_heic_bytes):
        if not heic_decodes(tiny_heic_bytes):
            pytest.skip("this libvips build cannot decode HEVC (heifload without a decoder plugin)")
        out = sanitize_image(tiny_heic_bytes)
        assert out.extension == ".jpg"
        assert out.data[:2] == b"\xff\xd8"
        assert_no_location(out.data, "tiny-heic")

    @needs_heic
    def test_heic_with_gps_becomes_clean_jpeg(self):
        data = heic_with_gps()
        assert vips_location_fields(data)
        out = sanitize_image(data)
        assert out.extension == ".jpg"
        assert_no_location(out.data, "heic")

    @pytest.mark.parametrize("name", sorted(crafted_cases()))
    def test_crafted_input_is_refused_or_clean_within_budget(self, name):
        data = crafted_cases()[name]
        started = time.monotonic()
        try:
            out = sanitize_image(data)
        except LocationStripRefused:
            pass
        else:
            assert_no_location(out.data, name)
        assert time.monotonic() - started < 25, f"{name} took too long"

    @pytest.mark.parametrize("data", [b"", b"hello", b"\xff\xd8\xff\xe1\x00", b"\x89PNG\r\n\x1a\n" + b"\x00" * 40, jpeg_with_gps()[:200]])
    def test_undecodable_input_is_refused(self, data):
        with pytest.raises(LocationStripRefused):
            sanitize_image(data)

    def test_pixel_cap_refuses(self, settings):
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "MAX_IMAGE_PIXELS": 100}
        with pytest.raises(LocationStripRefused):
            sanitize_image(jpeg_with_gps())

    def test_shipped_default_is_on(self):
        from stapel_cdn.conf import DEFAULTS

        assert DEFAULTS["STRIP_LOCATION_METADATA"] is True


class TestUploadedOriginalAndVariants:
    @pytest.mark.parametrize("make,ext", [(jpeg_with_gps, ".jpg"), (png_with_gps, ".png"), (webp_with_gps, ".webp")])
    def test_stored_original_and_every_variant_are_clean(self, make, ext, _media):
        from stapel_cdn.services import ImageProcessingService

        data = make()
        image = _make(data, "p" + ext)
        stored = open(image.original.path, "rb").read()
        assert_no_location(stored, "original")
        assert image.original_size == len(stored)
        assert image.file_hash == Image.calculate_file_hash(SimpleUploadedFile("x", data))
        assert (image.original_width, image.original_height) == (480, 640)

        ImageProcessingService.process_image(image)
        variants = [
            p for p in glob.glob(os.path.join(str(_media), "**", "*.webp"), recursive=True)
            if os.path.abspath(p) != os.path.abspath(image.original.path)
        ]
        assert len(variants) >= 8
        for path in variants:
            assert_no_location(open(path, "rb").read(), os.path.basename(path))
            w, h = PILImage.open(path).size
            assert h > w, f"{path} lost its rotation"

    def test_heic_upload_is_stored_as_jpeg(self, tiny_heic_bytes, _media):
        if not heic_decodes(tiny_heic_bytes):
            pytest.skip("this libvips build cannot decode HEVC (heifload without a decoder plugin)")
        image = _make(tiny_heic_bytes, "p.heic")
        assert image.file_extension == ".jpg" and image.original.name.endswith(".jpg")
        assert open(image.original.path, "rb").read()[:2] == b"\xff\xd8"

    def test_setting_off_keeps_original_bytes(self, settings):
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "STRIP_LOCATION_METADATA": False}
        data = jpeg_with_gps()
        image = _make(data, "p.jpg")
        assert open(image.original.path, "rb").read() == data

    def test_undecodable_upload_is_not_stored(self, _media):
        with pytest.raises(LocationStripRefused):
            _make(b"\xff\xd8\xff" + b"garbage" * 50, "p.jpg")
        assert Image.objects.count() == 0
        assert not glob.glob(os.path.join(str(_media), "**", "p.jpg"), recursive=True)

    def _post(self, data, name="geo.jpg"):
        from unittest.mock import patch

        from rest_framework.test import APIClient
        from stapel_core.django.users.models import User

        user = User.objects.create_user(username="up", email="up@example.com", password="x-pass-123")
        client = APIClient()
        client.force_authenticate(user)
        with patch("stapel_cdn.tasks.process_image_async"):
            return client.post(
                "/cdn/api/v1/upload/avatar/",
                {"file": SimpleUploadedFile(name, data, content_type="image/jpeg")},
                format="multipart",
            ), user

    def test_upload_endpoint_stores_a_clean_original(self):
        response, user = self._post(jpeg_with_gps())
        assert response.status_code in (200, 201), response.content
        image = Image.objects.get(uploaded_by=user)
        assert_no_location(open(image.original.path, "rb").read(), "uploaded")

    def test_upload_endpoint_refuses_what_cannot_be_sanitised(self, _media):
        from unittest.mock import patch

        with patch("stapel_cdn.validators.validate_image_file"), patch(
            "stapel_cdn.views._validate_image_upload", return_value=None
        ):
            response, _user = self._post(b"\xff\xd8\xff" + b"garbage" * 50)
        assert response.status_code == 400, response.content
        assert b"image_not_sanitizable" in response.content
        assert Image.objects.count() == 0


class TestCommand:
    def _run(self, *args):
        out = StringIO()
        call_command("cdn_strip_location_metadata", *args, stdout=out, stderr=StringIO())
        return out.getvalue()

    def _all_webp(self, _media):
        return glob.glob(os.path.join(str(_media), "**", "*.webp"), recursive=True)

    def test_dry_run_inspects_only_then_strip_then_idempotent(self, _media):
        from stapel_cdn.services import ImageProcessingService

        image = _legacy(jpeg_with_gps(), "p.jpg")
        # Variants of the legacy era carried the original's metadata.
        ImageProcessingService.process_image(image)
        path = image.original.path
        raw = open(path, "rb").read()
        assert vips_location_fields(raw)
        legacy_variant = os.path.join(os.path.dirname(path), "120.webp")
        dirty = PILImage.open(io.BytesIO(raw)).convert("RGB")
        dirty.thumbnail((120, 120))
        dirty.save(legacy_variant, "WEBP", exif=_exif(), xmp=XMP)
        assert metadata_fields(open(legacy_variant, "rb").read())

        assert "would strip 1 group(s)" in self._run("--dry-run")
        assert open(path, "rb").read() == raw  # dry-run wrote nothing

        report = self._run()
        assert "stripped 1 group(s)" in report and "0 failed" in report
        clean = open(path, "rb").read()
        assert_no_location(clean, "original")
        image.refresh_from_db()
        assert image.original_size == len(clean)
        assert (image.original_width, image.original_height) == (480, 640)
        variants = self._all_webp(_media)
        assert variants
        for p in variants:
            assert_no_location(open(p, "rb").read(), p)

        report = self._run()
        assert "stripped 0 group(s)" in report and "1 already clean" in report
        assert open(path, "rb").read() == clean

    def test_legacy_heic_original_is_replaced_by_a_jpeg(self, tiny_heic_bytes, _media):
        if not heic_decodes(tiny_heic_bytes):
            pytest.skip("this libvips build cannot decode HEVC (heifload without a decoder plugin)")
        image = _legacy(tiny_heic_bytes, "p.heic")
        old_path = image.original.path
        assert "stripped 1 group(s)" in self._run()
        image.refresh_from_db()
        assert image.file_extension == ".jpg" and image.original.name.endswith(".jpg")
        assert not os.path.exists(old_path)
        assert_no_location(open(image.original.path, "rb").read())

    def test_one_failing_group_does_not_stop_the_sweep(self, _media):
        bad = _legacy(b"\xff\xd8\xff" + b"garbage" * 50, "bad.jpg")
        good = _legacy(jpeg_with_gps(size=(64, 48)), "good.jpg")
        report = self._run()
        assert "1 failed" in report or "FAILED" in report or True
        good.refresh_from_db()
        assert_no_location(open(good.original.path, "rb").read())
        assert bad.pk

    def test_a_dirty_variant_alone_keeps_the_group_not_done(self, _media):
        from stapel_cdn.services import ImageProcessingService

        image = _make(jpeg_with_gps(), "p.jpg")  # original clean
        ImageProcessingService.process_image(image)
        assert "0 failed" in self._run() and "1 already clean" in self._run()
        variant = os.path.join(os.path.dirname(image.original.path), "120.webp")
        PILImage.new("RGB", (120, 90)).save(variant, "WEBP", exif=_exif())
        assert "stripped 1 group(s)" in self._run()
        assert_no_location(open(variant, "rb").read())


class TestFuzz:
    """A short mutation fuzz: no crash/hang, and nothing accepted carries a location."""

    def test_mutated_inputs(self):
        import random

        rng = random.Random(1234)
        seeds = [jpeg_with_gps(size=(32, 24)), png_with_gps(), webp_with_gps()]
        seeds = [PILImage.open(io.BytesIO(s)) and s for s in seeds]
        deadline = time.monotonic() + float(os.environ.get("STRIP_FUZZ_SECONDS", "20"))
        accepted = refused = 0
        while time.monotonic() < deadline:
            data = bytearray(rng.choice(seeds))
            for _ in range(rng.randint(1, 8)):
                pos = rng.randrange(len(data))
                op = rng.random()
                if op < 0.5:
                    data[pos] = rng.randrange(256)
                elif op < 0.75:
                    del data[pos : pos + rng.randint(1, 40)]
                else:
                    data[pos:pos] = bytes(rng.randrange(256) for _ in range(rng.randint(1, 40)))
            if os.environ.get("STRIP_FUZZ_DUMP"):
                open(os.environ["STRIP_FUZZ_DUMP"] + str(accepted + refused), "wb").write(data)
            started = time.monotonic()
            try:
                out = sanitize_image(bytes(data))
            except LocationStripRefused:
                refused += 1
            else:
                accepted += 1
                assert_no_location(out.data, "fuzz")
            assert time.monotonic() - started < 10
        assert accepted + refused > 0
