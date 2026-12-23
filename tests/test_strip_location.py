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

from stapel_cdn import geostrip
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

        assert "stripped 0 group(s) of 0" in self._run()  # judged: not visited again
        report = self._run("--all")
        assert "stripped 0 group(s)" in report and "1 already clean" in report
        assert open(path, "rb").read() == clean

    def test_legacy_heic_original_is_replaced_by_a_jpeg(self, tiny_heic_bytes, _media, django_capture_on_commit_callbacks):
        if not heic_decodes(tiny_heic_bytes):
            pytest.skip("this libvips build cannot decode HEVC (heifload without a decoder plugin)")
        image = _legacy(tiny_heic_bytes, "p.heic")
        old_path = image.original.path
        with django_capture_on_commit_callbacks(execute=True):
            assert "stripped 1 group(s)" in self._run()
        image.refresh_from_db()
        assert image.file_extension == ".jpg" and image.original.name.endswith(".jpg")
        assert not os.path.exists(old_path)
        assert_no_location(open(image.original.path, "rb").read())

    def test_one_failing_group_does_not_stop_the_sweep(self, _media):
        bad = _legacy(b"\xff\xd8\xff" + b"garbage" * 50, "bad.jpg")
        good = _legacy(jpeg_with_gps(size=(64, 48)), "good.jpg")
        report = self._run()
        assert "1 failed" in report
        good.refresh_from_db()
        assert_no_location(open(good.original.path, "rb").read())
        assert bad.pk

    def test_a_dirty_variant_alone_is_found_by_a_full_pass(self, _media):
        from stapel_cdn.services import ImageProcessingService

        image = _make(jpeg_with_gps(), "p.jpg")  # original clean
        ImageProcessingService.process_image(image)
        report = self._run("--all")
        assert "0 failed" in report and "1 already clean" in report
        variant = os.path.join(os.path.dirname(image.original.path), "120.webp")
        PILImage.new("RGB", (120, 90)).save(variant, "WEBP", exif=_exif())
        assert "stripped 1 group(s)" in self._run("--all")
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


class TestCommandSiblingsAndRollback:
    """B1/B2 of the re-review."""

    def _run(self):
        out = StringIO()
        call_command("cdn_strip_location_metadata", stdout=out, stderr=StringIO())
        return out.getvalue()

    def test_a_sibling_stored_under_another_name_is_stripped_too(self, _media):
        data = jpeg_with_gps(size=(64, 48))
        a = _legacy(data, "a.jpg")
        # Same bytes, another row, another stored name (a different uploader).
        from stapel_core.django.users.models import User

        other = User.objects.create_user(username="o", email="o@example.com", password="x-pass-123")
        from unittest.mock import patch

        from django.conf import settings as dj

        saved = dict(dj.STAPEL_CDN)
        dj.STAPEL_CDN = {**saved, "STRIP_LOCATION_METADATA": False}
        try:
            with patch("stapel_cdn.tasks.process_image_async"):
                b = Image.objects.create(
                    file_hash=a.file_hash,
                    original=SimpleUploadedFile("b.jpg", data, content_type="image/jpeg"),
                    original_filename="b.jpg", file_extension=".jpg", type="avatar",
                    uploaded_by=other, original_size=len(data),
                )
        finally:
            dj.STAPEL_CDN = saved
        assert a.original.name != b.original.name
        paths = {a.original.path, b.original.path}
        assert all(vips_location_fields(open(p, "rb").read()) for p in paths)
        self._run()
        a.refresh_from_db()
        b.refresh_from_db()
        for row in (a, b):
            assert_no_location(open(row.original.path, "rb").read(), row.original.name)
        assert a.original.name != b.original.name  # each row kept its own file

    def test_failure_after_an_extension_change_leaves_the_old_file_in_place(self, _media, tiny_heic_bytes):
        from unittest.mock import patch

        if not heic_decodes(tiny_heic_bytes):
            pytest.skip("this libvips build cannot decode HEVC")
        image = _legacy(tiny_heic_bytes, "p.heic")
        old_path = image.original.path
        with patch(
            "stapel_cdn.geostrip.metadata_fields",
            side_effect=[["exif-data"], ["exif-data"], ["exif-data"]],
        ):
            out = StringIO()
            call_command("cdn_strip_location_metadata", stdout=out, stderr=StringIO())
        assert "1 failed" in out.getvalue()
        image.refresh_from_db()
        assert image.original.name.endswith(".heic")  # row rolled back ...
        assert os.path.exists(old_path)  # ... and its file is still there


# ------------------------------------------------- worker plumbing and bounds


@pytest.fixture
def fake_python(tmp_path, settings):
    """Point SANITIZE_PYTHON at a shell script standing in for the child."""

    def make(body: str, **extra):
        script = tmp_path / "fakepy"
        script.write_text("#!/bin/sh\n" + body + "\n")
        script.chmod(0o755)
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "SANITIZE_PYTHON": str(script), **extra}

    return make


#: Every exit code of ``_sanitize_worker`` and what it means. One number, one
#: meaning: 0.34.1 took 4 for "no image stack" while the pixel cap was also
#: being given 4, which would have reported a broken deployment as the
#: user's oversized photo. A new code goes into this table or the test fails.
EXIT_TABLE = {
    0: ("ok", None),
    3: ("refused", LocationStripRefused),
    4: ("no_image_stack", geostrip.LocationStripNoImageStack),
    5: ("too_many_pixels", geostrip.LocationStripTooManyPixels),
}


def test_worker_exit_codes_are_one_table():
    from stapel_cdn import _sanitize_worker as worker

    worker_codes = {
        name: value for name, value in vars(worker).items()
        if name.startswith("EXIT_") and isinstance(value, int)
    }
    assert len(set(worker_codes.values())) == len(worker_codes), worker_codes
    assert worker.EXIT_CODES == {code: meaning for code, (meaning, _) in EXIT_TABLE.items()}
    assert set(worker_codes.values()) == set(EXIT_TABLE)
    parent_codes = {
        name[1:]: value for name, value in vars(geostrip).items()
        if name.startswith("_EXIT_") and isinstance(value, int)
    }
    assert parent_codes == worker_codes
    assert geostrip.EXIT_MEANINGS == {code: cls for code, (_, cls) in EXIT_TABLE.items()}


class TestWorkerPlumbing:
    @pytest.mark.parametrize("code", sorted(c for c in EXIT_TABLE if c))
    def test_each_exit_code_raises_exactly_its_meaning(self, fake_python, code):
        fake_python(f"cat >/dev/null; echo 'reason (3x3)' >&2; exit {code}")
        with pytest.raises(LocationStripRefused) as caught:
            sanitize_image(_jpeg())
        assert type(caught.value) is EXIT_TABLE[code][1]

    def test_timeout_is_capacity_not_the_file(self, fake_python, caplog):
        fake_python("cat >/dev/null; sleep 5", SANITIZE_TIMEOUT_S=0.5)
        started = time.monotonic()
        with pytest.raises(geostrip.LocationStripInterrupted, match="time budget"):
            sanitize_image(_jpeg())
        assert time.monotonic() - started < 4

    def test_sigkill_is_capacity_not_the_file(self, fake_python):
        # The kernel OOM killer sends SIGKILL.
        fake_python("cat >/dev/null; kill -KILL $$")
        with pytest.raises(geostrip.LocationStripInterrupted, match="signal 9"):
            sanitize_image(_jpeg())

    def test_non_zero_exit_is_unavailable_not_a_bad_file(self, fake_python):
        fake_python("cat >/dev/null; exit 9")
        with pytest.raises(geostrip.LocationStripUnavailable, match="exit 9"):
            sanitize_image(_jpeg())

    @pytest.mark.parametrize("signal_name,number", [("SEGV", 11), ("ABRT", 6), ("BUS", None)])
    def test_a_crash_on_the_input_blames_the_file(self, fake_python, signal_name, number):
        import signal

        number = number or int(getattr(signal, "SIG" + signal_name))
        fake_python(f"cat >/dev/null; kill -{signal_name} $$")
        with pytest.raises(LocationStripRefused, match=f"signal {number}") as caught:
            sanitize_image(_jpeg())
        assert not isinstance(caught.value, geostrip.LocationStripUnavailable)

    def test_garbage_header_refuses(self, fake_python):
        fake_python("cat >/dev/null; echo not-json; echo more")
        with pytest.raises(LocationStripRefused, match="garbage"):
            sanitize_image(_jpeg())

    def test_empty_body_refuses(self, fake_python):
        fake_python('cat >/dev/null; echo \'{"ext": ".jpg", "w": 1, "h": 1}\'')
        with pytest.raises(LocationStripRefused, match="no image"):
            sanitize_image(_jpeg())

    def test_missing_interpreter_is_unavailable(self, settings):
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "SANITIZE_PYTHON": "/nonexistent/python"}
        with pytest.raises(geostrip.LocationStripUnavailable, match="cannot start"):
            sanitize_image(_jpeg())

    def test_output_over_max_image_size_is_refused(self, settings):
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "MAX_IMAGE_SIZE": 500}
        with pytest.raises(geostrip.LocationStripTooLarge):
            sanitize_image(_jpeg())

    def test_busy_when_every_slot_is_taken(self, settings):
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "SANITIZE_MAX_CONCURRENCY": 1}
        geostrip._slots = None
        held = geostrip._acquire_slot()
        try:
            with pytest.raises(geostrip.LocationStripBusy):
                sanitize_image(_jpeg())
        finally:
            held.release()
            geostrip._slots = None
        assert sanitize_image(_jpeg()).extension == ".jpg"  # slot was released

    def test_child_environment_has_no_secrets(self, monkeypatch):
        monkeypatch.setenv("DJANGO_SECRET_KEY", "hunter2")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "hunter2")
        monkeypatch.setenv("LC_ALL", "C")
        env = geostrip._child_env()
        assert "DJANGO_SECRET_KEY" not in env and "AWS_SECRET_ACCESS_KEY" not in env
        assert env["LC_ALL"] == "C" and "PATH" in env and env["VIPS_WARNING"] == "0"

    def test_interpreter_resolution(self, settings, monkeypatch):
        import sys

        monkeypatch.setattr(sys, "executable", "/usr/sbin/uwsgi")
        assert geostrip._interpreter() == os.path.join(sys.prefix, "bin", "python")
        monkeypatch.setattr(sys, "executable", "/opt/venv/bin/python3.12")
        assert geostrip._interpreter() == "/opt/venv/bin/python3.12"
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "SANITIZE_PYTHON": "/x/python"}
        assert geostrip._interpreter() == "/x/python"

    def test_worker_refuses_cleanly_on_any_exception(self, monkeypatch):
        from stapel_cdn import _sanitize_worker as worker

        def boom(*a):
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

        monkeypatch.setattr(worker, "sanitize", boom)
        monkeypatch.setattr("sys.argv", ["w", "sanitize", "jpeg", "100"])
        monkeypatch.setattr("sys.stdin", type("S", (), {"buffer": io.BytesIO(b"x")})())
        with pytest.raises(SystemExit) as stop:
            worker.main()
        assert stop.value.code == 3

    def test_sanitize_upload_is_idempotent_and_respects_the_setting(self, settings):
        up = SimpleUploadedFile("a.jpg", jpeg_with_gps(), content_type="image/jpeg")
        once = geostrip.sanitize_upload(up)
        assert once is not up and once._stapel_sanitized
        assert geostrip.sanitize_upload(once) is once
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "STRIP_LOCATION_METADATA": False}
        assert geostrip.sanitize_upload(up) is up


class TestBootCheck:
    def test_warns_when_heic_is_allowed_but_not_decodable(self, settings, monkeypatch):
        from stapel_cdn import checks

        def caps(heic):
            monkeypatch.setattr(geostrip, "sanitizer_capabilities", lambda: {"heic": heic, "libvips": "8.16.1"})

        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "ALLOWED_IMAGE_EXTENSIONS": (".jpg", ".heic")}
        caps(False)
        assert [f.id for f in checks.check_heic_sanitizable()] == [checks.W018_HEIC_UNSANITIZABLE]
        caps(True)
        assert checks.check_heic_sanitizable() == []
        caps(False)
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "ALLOWED_IMAGE_EXTENSIONS": (".jpg",)}
        assert checks.check_heic_sanitizable() == []
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "STRIP_LOCATION_METADATA": False,
                               "ALLOWED_IMAGE_EXTENSIONS": (".heic",)}
        assert checks.check_heic_sanitizable() == []

    def test_heic_probe_never_decodes_in_this_process(self, monkeypatch):
        """W018 runs in a Celery prefork parent: it must ask the child."""
        calls = []
        real = geostrip._run_worker
        monkeypatch.setattr(geostrip, "_run_worker", lambda args, data: calls.append(args) or real(args, data))
        monkeypatch.setattr(pyvips.Image, "new_from_buffer", None)  # an in-process decode would raise
        geostrip._capabilities.clear()
        assert isinstance(geostrip.heic_decodes(), bool)
        assert calls == [["probe"]]
        geostrip.heic_decodes()
        assert calls == [["probe"]]  # cached

    def test_probe_matches_this_libvips(self, tiny_heic_bytes):
        assert geostrip.heic_decodes() == heic_decodes(tiny_heic_bytes)


# --------------------------------------------- every upload route's refusals

_REFUSALS = [
    (LocationStripRefused("nope"), 400, b"image_not_sanitizable"),
    (geostrip.LocationStripBusy("busy"), 503, b"image_sanitizer_busy"),
    (geostrip.LocationStripTooLarge("big"), 413, b"file_too_large"),
    (geostrip.LocationStripUnavailable("no stack"), 503, b"image_decoder_unavailable"),
    (geostrip.LocationStripInterrupted("killed"), 503, b"image_decoder_unavailable"),
]
_ROUTES = [
    ("/cdn/api/v1/upload/avatar/", {}),
    ("/cdn/api/v1/upload/image/", {"type": "product"}),
    ("/cdn/api/v1/images/product/upload/", {}),
]


class TestRouteRefusals:
    def _post(self, url, extra):
        from rest_framework.test import APIClient
        from stapel_core.django.users.models import User

        user, _ = User.objects.get_or_create(username="rr", defaults={"email": "rr@example.com"})
        client = APIClient()
        client.force_authenticate(user)
        data = {"file": SimpleUploadedFile("g.jpg", jpeg_with_gps(), content_type="image/jpeg"), **extra}
        return client.post(url, data, format="multipart")

    @pytest.mark.parametrize("url,extra", _ROUTES)
    def test_upload_killed_child_answers_503_with_retry_after(self, fake_python, url, extra):
        fake_python("cat >/dev/null; kill -KILL $$")
        response = self._post(url, extra)
        assert response.status_code == 503, response.content
        assert b"image_decoder_unavailable" in response.content
        assert response["Retry-After"] == "5"

    @pytest.mark.parametrize("url,extra", _ROUTES)
    @pytest.mark.parametrize("exc,status,key", _REFUSALS)
    def test_refusal_before_the_lock(self, url, extra, exc, status, key):
        from unittest.mock import patch

        with patch("stapel_cdn.views.sanitize_upload", side_effect=exc):
            response = self._post(url, extra)
        assert response.status_code == status, response.content
        assert key in response.content
        assert Image.objects.count() == 0

    @pytest.mark.parametrize("url,extra", _ROUTES)
    def test_refusal_from_the_model_backstop(self, url, extra):
        from unittest.mock import patch

        with patch("stapel_cdn.views.create_media", side_effect=LocationStripRefused("late")):
            response = self._post(url, extra)
        assert response.status_code == 400 and b"image_not_sanitizable" in response.content

    @pytest.mark.parametrize("url,extra", _ROUTES)
    def test_happy_path_stores_a_clean_original(self, url, extra):
        from unittest.mock import patch

        with patch("stapel_cdn.tasks.process_image_async"):
            response = self._post(url, extra)
        assert response.status_code in (200, 201), response.content
        image = Image.objects.get()
        assert_no_location(open(image.original.path, "rb").read(), url)
        assert image.original_size == os.path.getsize(image.original.path)


class TestImportFromUrl:
    def _import(self, monkeypatch, body):
        import socket

        from stapel_core.comm import call

        from stapel_cdn import fetch

        class Resp:
            status = 200

            def __init__(self):
                self._b = io.BytesIO(body)

            def getheader(self, name, default=None):
                return {"content-type": "image/jpeg"}.get(name.lower(), default)

            def read(self, n=-1):
                return self._b.read(n)

            def close(self):
                pass

        monkeypatch.setattr(
            socket, "getaddrinfo",
            lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
        )
        monkeypatch.setattr(fetch, "_open", lambda *a: Resp())
        return call("cdn.import_from_url", {"url": "https://cdn.provider.example/p.jpg", "image_type": "avatar", "caller": "c"})

    def test_import_stores_a_clean_original(self, monkeypatch):
        from unittest.mock import patch

        with patch("stapel_cdn.tasks.process_image_async"):
            result = self._import(monkeypatch, jpeg_with_gps())
        assert result["ref"].startswith("avatar/")
        assert_no_location(open(Image.objects.get().original.path, "rb").read(), "import")

    @pytest.mark.parametrize("exc,message", [
        (LocationStripRefused("plain"), "Image refused: plain"),
        (geostrip.LocationStripBusy("busy"), "Image refused: busy"),
        (geostrip.LocationStripUnavailable("no stack"), "Image refused: no stack"),
    ])
    def test_import_refusals(self, monkeypatch, exc, message):
        from unittest.mock import patch

        from stapel_core.comm.exceptions import FunctionCallError

        with patch("stapel_cdn.geostrip.sanitize_upload", side_effect=exc), pytest.raises(FunctionCallError) as err:
            self._import(monkeypatch, jpeg_with_gps())
        assert message in str(err.value)
        assert Image.objects.count() == 0


@pytest.mark.parametrize("exc,code", [
    (LocationStripRefused("plain"), "image_not_sanitizable"),
    (geostrip.LocationStripBusy("busy"), "sanitizer_busy"),
    (geostrip.LocationStripUnavailable("no stack"), "image_decoder_unavailable"),
    (geostrip.LocationStripInterrupted("killed"), "image_decoder_unavailable"),
    (geostrip.LocationStripTooManyPixels("cap (9x9)"), "image_too_many_pixels"),
    (geostrip.LocationStripTooLarge("big"), "image_too_large"),
])
def test_import_from_url_refusal_codes(monkeypatch, exc, code):
    from unittest.mock import patch

    from stapel_cdn import fetch, functions
    from stapel_cdn.fetch import FetchedImage, ImageImportError

    fetched = FetchedImage(jpeg_with_gps(), "image/jpeg", "cdn.provider.example", "cdn.provider.example", 0)
    monkeypatch.setattr(fetch, "fetch_image", lambda url, deadline=None: fetched)
    monkeypatch.setattr(fetch, "enforce_rate_limit", lambda caller: None)
    payload = {"url": "https://cdn.provider.example/p.jpg", "image_type": "avatar", "caller": "c"}
    with patch("stapel_cdn.geostrip.sanitize_upload", side_effect=exc), pytest.raises(ImageImportError) as err:
        functions.import_from_url(payload)
    assert err.value.code == code


class TestSanitizerUnavailable:
    """No image stack where the sanitiser runs is the operator's problem: 503, an
    ERROR log and a blocking boot check, never "your file is damaged"."""

    @pytest.fixture
    def python_without_pyvips(self, fake_python):
        import sys

        # The real interpreter with pyvips made unimportable, as in an
        # environment where it was never installed.
        fake_python(
            "shift 3\n"
            f"exec {sys.executable} -I -c \"import sys, runpy; sys.modules['pyvips'] = None; "
            "sys.argv = ['w'] + sys.argv[1:]; "
            "runpy.run_module('stapel_cdn._sanitize_worker', run_name='__main__')\" \"$@\""
        )
        geostrip._capabilities.clear()
        yield
        geostrip._capabilities.clear()

    def test_sanitize_raises_no_image_stack(self, python_without_pyvips, caplog):
        with caplog.at_level("ERROR", logger="stapel_cdn.geostrip"):
            with pytest.raises(geostrip.LocationStripNoImageStack, match="cannot import pyvips"):
                sanitize_image(_jpeg())
        assert "image sanitiser unavailable" in caplog.text

    @pytest.mark.parametrize("url,extra", _ROUTES)
    def test_upload_answers_503_not_400(self, python_without_pyvips, url, extra):
        response = TestRouteRefusals()._post(url, extra)
        assert response.status_code == 503, response.content
        assert b"image_decoder_unavailable" in response.content
        assert b"image_not_sanitizable" not in response.content
        assert Image.objects.count() == 0

    def test_boot_check_is_an_error_whatever_the_submodules(self, python_without_pyvips, settings):
        from stapel_cdn import checks

        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "STRIP_LOCATION_METADATA": True,
                               "ENABLED_SUBMODULES": ()}
        found = checks.check_sanitizer_runs()
        assert [f.id for f in found] == [checks.E020_SANITIZER_NO_IMAGE_STACK]
        assert found[0].level >= 40  # checks.ERROR: blocks `manage.py check`
        assert "every image upload will be refused" in found[0].msg
        assert checks.check_heic_sanitizable() == []  # E020 owns this state

    def test_no_pyvips_in_this_interpreter_short_circuits(self, poisoned_pyvips, settings):
        from stapel_cdn import checks

        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "SANITIZE_PYTHON": None}
        geostrip._capabilities.clear()
        with pytest.raises(geostrip.LocationStripNoImageStack, match="not importable"):
            sanitize_image(_jpeg())
        assert [f.id for f in checks.check_sanitizer_runs()] == [checks.E020_SANITIZER_NO_IMAGE_STACK]

    def test_a_bad_file_is_still_a_refusal_of_the_file(self):
        with pytest.raises(LocationStripRefused) as caught:
            sanitize_image(b"\xff\xd8\xff\xe0" + b"\x00" * 64)
        assert not isinstance(caught.value, geostrip.LocationStripUnavailable)

    def test_setting_off_needs_no_stack(self, python_without_pyvips, settings):
        from stapel_cdn import checks

        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "STRIP_LOCATION_METADATA": False}
        assert checks.check_sanitizer_runs() == []


class TestCommandEdges:
    def test_empty_table(self):
        out = StringIO()
        call_command("cdn_strip_location_metadata", stdout=out)
        assert "of 0; 0 already clean" in out.getvalue()

    def test_group_whose_file_is_gone_is_reported_missing(self, _media):
        image = _legacy(jpeg_with_gps(), "p.jpg")
        os.unlink(image.original.path)
        out, err = StringIO(), StringIO()
        call_command("cdn_strip_location_metadata", stdout=out, stderr=err)
        assert "1 missing" in out.getvalue() and "missing avatar/" in err.getvalue()

    def test_readback_failure_is_reported_and_rolled_back(self, _media):
        from unittest.mock import patch

        image = _legacy(jpeg_with_gps(), "p.jpg")
        with patch("stapel_cdn.geostrip.metadata_fields", side_effect=lambda data: ["x"]):
            out, err = StringIO(), StringIO()
            call_command("cdn_strip_location_metadata", stdout=out, stderr=err)
        assert "1 failed" in out.getvalue() and "still present" in err.getvalue()
        image.refresh_from_db()
        assert image.original.name.endswith("p.jpg")


class TestFinalReviewFixes:
    def test_rollback_never_deletes_a_file_that_existed_before(self, _media, tiny_heic_bytes):
        """Same bytes stored as p.heic and as another owner's p.jpg: a failed
        attempt must leave the other owner's p.jpg alone."""
        from unittest.mock import patch

        from django.conf import settings as dj
        from stapel_core.django.users.models import User

        if not heic_decodes(tiny_heic_bytes):
            pytest.skip("this libvips build cannot decode HEVC")
        a = _legacy(tiny_heic_bytes, "p.heic")
        other = User.objects.create_user(username="o2", email="o2@example.com", password="x-pass-123")
        saved = dict(dj.STAPEL_CDN)
        dj.STAPEL_CDN = {**saved, "STRIP_LOCATION_METADATA": False}
        try:
            with patch("stapel_cdn.tasks.process_image_async"):
                b = Image.objects.create(
                    file_hash=a.file_hash,
                    original=SimpleUploadedFile("p.jpg", jpeg_with_gps(), content_type="image/jpeg"),
                    original_filename="p.jpg", file_extension=".jpg", type="avatar",
                    uploaded_by=other, original_size=1,
                )
        finally:
            dj.STAPEL_CDN = saved
        survivor = b.original.path
        assert os.path.exists(survivor)
        with patch("stapel_cdn.geostrip.metadata_fields", side_effect=lambda data: ["x"]):
            out = StringIO()
            call_command("cdn_strip_location_metadata", stdout=out, stderr=StringIO())
        assert "failed" in out.getvalue() and "1 failed" in out.getvalue()
        assert os.path.exists(survivor), "the other owner's file was deleted by the rollback"

    def test_concurrent_identical_uploads_do_not_500(self, _media):
        from stapel_cdn.ownership import create_media

        first = _make(jpeg_with_gps(), "p.jpg")
        again = create_media(
            Image,
            file_hash=first.file_hash,
            original=SimpleUploadedFile("p.jpg", jpeg_with_gps(), content_type="image/jpeg"),
            original_filename="p.jpg", file_extension=".jpg", type="avatar",
            uploaded_by=first.uploaded_by,
        )
        assert again.pk == first.pk
        assert Image.objects.count() == 1

    def test_original_filename_stays_the_clients(self, _media, tiny_heic_bytes):
        from unittest.mock import patch

        if not heic_decodes(tiny_heic_bytes):
            pytest.skip("this libvips build cannot decode HEVC")
        from rest_framework.test import APIClient
        from stapel_core.django.users.models import User

        user = User.objects.create_user(username="fn", email="fn@example.com", password="x-pass-123")
        client = APIClient()
        client.force_authenticate(user)
        with patch("stapel_cdn.tasks.process_image_async"):
            response = client.post(
                "/cdn/api/v1/upload/avatar/",
                {"file": SimpleUploadedFile("IMG_0001.HEIC", tiny_heic_bytes, content_type="image/heic")},
                format="multipart",
            )
        assert response.status_code in (200, 201), response.content
        image = Image.objects.get(uploaded_by=user)
        assert image.original_filename == "IMG_0001.HEIC"
        assert image.file_extension == ".jpg" and image.original.name.endswith(".jpg")

    def test_a_waiting_upload_gets_the_slot_when_it_frees(self, settings):
        import threading

        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "SANITIZE_MAX_CONCURRENCY": 1, "SANITIZE_QUEUE_WAIT_S": 5}
        geostrip._slots = None
        held = geostrip._acquire_slot()
        threading.Timer(0.5, held.release).start()
        try:
            assert sanitize_image(_jpeg()).extension == ".jpg"
        finally:
            geostrip._slots = None

    def test_busy_waits_then_refuses_with_retry_after(self, settings):
        from unittest.mock import patch

        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "SANITIZE_MAX_CONCURRENCY": 1, "SANITIZE_QUEUE_WAIT_S": 0.2}
        geostrip._slots = None
        held = geostrip._acquire_slot()
        started = time.monotonic()
        try:
            with pytest.raises(geostrip.LocationStripBusy):
                sanitize_image(_jpeg())
            assert time.monotonic() - started >= 0.2
        finally:
            held.release()
            geostrip._slots = None
        with patch("stapel_cdn.views.sanitize_upload", side_effect=geostrip.LocationStripBusy("b")):
            response = TestRouteRefusals()._post("/cdn/api/v1/upload/avatar/", {})
        assert response.status_code == 503 and response["Retry-After"]

    def test_sanitizer_smoke_check(self, settings, fake_python):
        from stapel_cdn import checks

        assert checks.check_sanitizer_runs() == []
        fake_python("cat >/dev/null; exit 1")
        assert [f.id for f in checks.check_sanitizer_runs()] == [checks.W019_SANITIZER_NOT_RUNNABLE]
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "STRIP_LOCATION_METADATA": False}
        assert checks.check_sanitizer_runs() == []
