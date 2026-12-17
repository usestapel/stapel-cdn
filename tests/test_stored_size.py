"""A valid image that passed the input cap is never refused for the size of
OUR re-encoding.

0.34.0 held the re-encoded original to ``MAX_IMAGE_SIZE``; a 48 MP phone photo
(HEIC in, JPEG q95 out) came back 11-13 MB against a 10 MiB cap and was
refused with 413. Since 0.35.0 the sanitiser child downscales anything over
``MAX_STORED_PIXELS`` (orientation first), steps JPEG/WebP quality down
``95 -> 90 -> 85 -> 80`` while over the stored-size budget, then downscales in
bounded steps; a 413 is left only for what still does not fit, and it is
logged with the attempts.
"""
import functools
import io
import logging

import pytest
import pyvips
from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import Image as PILImage

from stapel_cdn import geostrip
from stapel_cdn.geostrip import sanitize_image
from stapel_cdn.models import Image

pytestmark = pytest.mark.django_db

MiB = 1024 * 1024


@pytest.fixture(autouse=True)
def _media(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)
    settings.STAPEL_CDN = {
        "ASSET_TYPES": ("avatar", "product"),
        "STRIP_LOCATION_METADATA": True,
        "MAX_IMAGE_SIZE": 10 * MiB,
    }


@functools.cache
def detailed_48mp_jpeg() -> bytes:
    """8000x6000, a gradient under per-pixel noise: detail a JPEG cannot
    flatten. ~7 MB at q85 in; ~17 MB if re-encoded at q95 full size."""
    w, h = 8000, 6000
    noise = pyvips.Image.gaussnoise(w, h, sigma=16, mean=0)
    grad = pyvips.Image.xyz(w, h)
    base = grad[0] * (255.0 / w) * 0.6 + grad[1] * (255.0 / h) * 0.4
    img = (base + noise).cast("uchar")
    img = img.bandjoin([255 - img, (img * 0.5 + 60).cast("uchar")]).copy(interpretation="srgb")
    return img.jpegsave_buffer(Q=85)


def _post(data, name="big.jpg"):
    from unittest.mock import patch

    from rest_framework.test import APIClient
    from stapel_core.django.users.models import User

    user, _ = User.objects.get_or_create(username="p", defaults={"email": "p@example.com"})
    client = APIClient()
    client.force_authenticate(user)
    with patch("stapel_cdn.tasks.process_image_async"):
        return client.post(
            "/cdn/api/v1/upload/avatar/",
            {"file": SimpleUploadedFile(name, data, content_type="image/jpeg")},
            format="multipart",
        )


class TestBigPhotos:
    def test_the_fixture_reproduces_the_0_34_refusal(self, settings):
        data = detailed_48mp_jpeg()
        assert len(data) < 10 * MiB  # passes the input cap
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "MAX_STORED_PIXELS": 0}
        out = sanitize_image(data)  # full size: only the quality ladder can save it
        first = out.report["attempts"][0]
        assert (first["q"], first["w"], first["h"]) == (95, 8000, 6000)
        assert first["bytes"] > 10 * MiB  # what 0.34.0 refused with 413

    def test_48mp_upload_is_accepted_downscaled_under_the_budget(self):
        response = _post(detailed_48mp_jpeg())
        assert response.status_code == 201, response.content
        image = Image.objects.get()
        report = image.reencode_report
        assert report["source"] == {"format": "jpeg", "width": 8000, "height": 6000, "bytes": len(detailed_48mp_jpeg())}
        assert report["downscaled"] is True
        assert image.original_width * image.original_height <= 24_000_000
        assert (image.original_width, image.original_height) == (report["stored"]["width"], report["stored"]["height"])
        assert abs(image.original_width / image.original_height - 8000 / 6000) < 0.01
        assert image.original_size == report["stored"]["bytes"] <= 10 * MiB

    def test_quality_ladder_without_a_pixel_cap(self, settings):
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "MAX_STORED_PIXELS": None}
        out = sanitize_image(detailed_48mp_jpeg())
        qualities = [a["q"] for a in out.report["attempts"]]
        assert qualities[0] == 95 and qualities == sorted(qualities, reverse=True)
        assert out.report["stored"]["quality"] == qualities[-1] < 95
        assert (out.width, out.height) == (8000, 6000)
        assert len(out.data) <= 10 * MiB

    def test_ladder_is_deterministic(self, settings):
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "MAX_STORED_PIXELS": 0}
        one, two = sanitize_image(detailed_48mp_jpeg()), sanitize_image(detailed_48mp_jpeg())
        assert one.report == two.report
        assert one.data == two.data

    def test_downscale_after_the_last_quality_step(self, settings):
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "MAX_STORED_PIXELS": 0, "MAX_STORED_IMAGE_SIZE": 2 * MiB}
        out = sanitize_image(detailed_48mp_jpeg())
        attempts = out.report["attempts"]
        assert [a["q"] for a in attempts[:4]] == [95, 90, 85, 80]
        assert attempts[-1]["q"] == 80 and attempts[-1]["w"] < 8000
        assert len(out.data) <= 2 * MiB and out.report["downscaled"] is True

    def test_orientation_is_applied_before_the_downscale(self, settings):
        # Raw 2000x1000 with a red block top-left, EXIF orientation 6 (rotate
        # 90 degrees clockwise to display): upright it is 1000x2000 and the
        # block sits top-right.
        raw = PILImage.new("RGB", (2000, 1000), color=(0, 0, 255))
        raw.paste((255, 0, 0), (0, 0, 300, 300))
        exif = PILImage.Exif()
        exif[0x0112] = 6
        buf = io.BytesIO()
        raw.save(buf, "JPEG", exif=exif.tobytes(), quality=90)
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "MAX_STORED_PIXELS": 500_000}
        out = sanitize_image(buf.getvalue())
        assert out.report["downscaled"] is True
        assert out.height > out.width and out.width * out.height <= 500_000
        stored = pyvips.Image.new_from_buffer(out.data, "")
        top_right = stored.getpoint(stored.width - 10, 10)
        top_left = stored.getpoint(10, 10)
        assert top_right[0] > 200 and top_right[2] < 60
        assert top_left[2] > 200 and top_left[0] < 60

    def test_lossless_over_budget_is_the_logged_last_resort(self, settings, caplog):
        noise = pyvips.Image.gaussnoise(600, 600, sigma=80, mean=128).cast("uchar")
        png = noise.bandjoin([noise, noise]).copy(interpretation="srgb").pngsave_buffer()
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "MAX_STORED_IMAGE_SIZE": 1000}
        with caplog.at_level(logging.WARNING, logger="stapel_cdn"), pytest.raises(geostrip.LocationStripTooLarge):
            sanitize_image(png)
        (line,) = [r.getMessage() for r in caplog.records if r.name == "stapel_cdn.geostrip"]
        assert "over the 1000 byte budget" in line and "'w': 600" in line
        assert line.count("'bytes':") >= 4  # source + every attempt is named

    def test_budget_falls_back_to_the_input_cap(self, settings):
        assert geostrip.stored_size_budget() == 10 * MiB
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "MAX_STORED_IMAGE_SIZE": 3 * MiB}
        assert geostrip.stored_size_budget() == 3 * MiB

    @pytest.mark.parametrize("value,expected", [
        (24_000_000, 24_000_000), (0, None), (None, None), ("none", None), ("off", None), ("1000", 1000),
    ])
    def test_max_stored_pixels_parsing(self, settings, value, expected):
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "MAX_STORED_PIXELS": value}
        assert geostrip.max_stored_pixels() == expected

    def test_shipped_defaults(self):
        from stapel_cdn.conf import DEFAULTS

        assert DEFAULTS["MAX_STORED_PIXELS"] == 24_000_000
        assert DEFAULTS["MAX_STORED_IMAGE_SIZE"] is None
        assert DEFAULTS["PRESERVE_SOURCE_METADATA"] is True
        assert DEFAULTS["IMPORT_SANITIZE_QUEUE_WAIT_S"] == 1


class TestPixelCap:
    def test_the_upload_gate_answers_its_own_key_and_logs(self, settings, caplog):
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "MAX_IMAGE_PIXELS": 1000}
        buf = io.BytesIO()
        PILImage.new("RGB", (100, 50)).save(buf, "JPEG")
        with caplog.at_level(logging.WARNING, logger="stapel_cdn"):
            response = _post(buf.getvalue(), "wide.jpg")
        assert response.status_code == 400
        body = response.json()
        assert body["localizable_error"] == "error.400.image_too_many_pixels"
        assert body["params"] == {"width": 100, "height": 50, "max": 1000}
        assert [r.levelname for r in caplog.records if r.name.startswith("stapel_cdn")] == ["WARNING"]

    def test_the_child_refuses_with_dimensions(self, settings):
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "MAX_IMAGE_PIXELS": 1000}
        buf = io.BytesIO()
        PILImage.new("RGB", (100, 50)).save(buf, "JPEG")
        with pytest.raises(geostrip.LocationStripTooManyPixels) as exc:
            sanitize_image(buf.getvalue())
        assert (exc.value.width, exc.value.height) == (100, 50)

    def test_the_backstop_maps_a_child_refusal_to_the_same_key(self):
        from unittest.mock import patch

        buf = io.BytesIO()
        PILImage.new("RGB", (10, 10)).save(buf, "JPEG")
        refusal = geostrip.LocationStripTooManyPixels("image exceeds the 50000000 pixel cap (9000x9000)")
        with patch("stapel_cdn.views.sanitize_upload", side_effect=refusal):
            response = _post(buf.getvalue(), "x.jpg")
        assert response.status_code == 400
        assert response.json()["params"] == {"width": 9000, "height": 9000, "max": 50_000_000}


class TestHeifAliases:
    def test_hif_is_allowed_wherever_heic_is(self, settings):
        from stapel_cdn.decoders import allowed_image_extensions

        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "ALLOWED_IMAGE_EXTENSIONS": (".jpg", ".heic")}
        assert {".heic", ".heif", ".hif"} <= allowed_image_extensions()
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "ALLOWED_IMAGE_EXTENSIONS": (".jpg",)}
        assert ".hif" not in allowed_image_extensions()

    def test_a_hif_upload_is_judged_by_its_bytes(self):
        """The extension only widens the allowlist; the bytes decide the
        format (here a JPEG a camera app named .hif)."""
        buf = io.BytesIO()
        PILImage.new("RGB", (40, 30)).save(buf, "JPEG")
        response = _post(buf.getvalue(), "DSC0001.HIF")
        assert response.status_code == 201, response.content
        assert Image.objects.get().file_extension == ".jpg"

    def test_a_real_heif_named_hif_is_accepted(self, tiny_heic_bytes):
        try:
            pyvips.Image.new_from_buffer(tiny_heic_bytes, "").write_to_buffer(".png")
        except Exception:
            pytest.skip("this libvips build cannot decode HEVC")
        response = _post(tiny_heic_bytes, "DSC0002.hif")
        assert response.status_code == 201, response.content
        assert Image.objects.get().file_extension == ".jpg"

    def test_upload_serializer_accepts_hif(self):
        from stapel_cdn.serializers import FileUploadSerializer

        upload = SimpleUploadedFile("a.hif", b"x")
        assert FileUploadSerializer().validate_file(upload) is upload


def _animated_webp(lossless=False, frames=4, size=(160, 120)):
    w, h = size
    pages = []
    for i in range(frames):
        noise = pyvips.Image.gaussnoise(w, h, sigma=40, mean=100 + i * 10).cast("uchar")
        pages.append(noise.bandjoin([noise, noise]).copy(interpretation="srgb"))
    strip = pyvips.Image.arrayjoin(pages, across=1).copy()
    strip.set_type(pyvips.GValue.gint_type, "page-height", h)
    return strip.webpsave_buffer(lossless=True) if lossless else strip.webpsave_buffer(Q=70)


class TestAnimatedAndLossless:
    def test_webp_lossless_is_read_from_every_frame(self):
        from stapel_cdn._sanitize_worker import webp_lossless

        still = pyvips.Image.black(16, 16, bands=3)
        assert webp_lossless(still.webpsave_buffer(lossless=True)) is True
        assert webp_lossless(still.webpsave_buffer(Q=50)) is False
        assert webp_lossless(_animated_webp(lossless=True)) is True
        assert webp_lossless(_animated_webp()) is False
        assert webp_lossless(b"RIFF\x00\x00\x00\x00WEBP") is False  # truncated: not lossless

    def test_an_animated_lossy_webp_goes_down_the_quality_ladder(self, settings):
        data = _animated_webp()
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "MAX_STORED_IMAGE_SIZE": 10 * MiB}
        first = sanitize_image(data).report["attempts"][0]["bytes"]
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "MAX_STORED_IMAGE_SIZE": first - 1}
        out = sanitize_image(data)  # 0.35.0-rc: refused with 413 after one q95 encode
        qualities = [a["q"] for a in out.report["attempts"]]
        assert qualities[:2] == [95, 90] and len(out.data) < first
        assert {(a["w"], a["h"]) for a in out.report["attempts"]} == {(160, 120)}  # frames never resized
        assert pyvips.Image.new_from_buffer(out.data, "").get("n-pages") == 4

    def test_an_animated_lossless_webp_falls_back_to_the_quality_ladder(self, settings):
        data = _animated_webp(lossless=True)
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "MAX_STORED_IMAGE_SIZE": 10 * MiB}
        lossless = sanitize_image(data)
        assert [a.get("q") for a in lossless.report["attempts"]] == [None]
        smallest = min(a["bytes"] for a in sanitize_image(data).report["attempts"])
        # Just under every lossless encode: 0.34.0 stored such a file as
        # quality 95; lossless alone would answer 413.
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "MAX_STORED_IMAGE_SIZE": smallest - 1}
        out = sanitize_image(data)
        qualities = [a.get("q") for a in out.report["attempts"]]
        assert qualities[:2] == [None, None] and qualities[2] == 95
        assert len(out.data) < smallest
        assert {(a["w"], a["h"]) for a in out.report["attempts"]} == {(160, 120)}  # frames never resized
        assert pyvips.Image.new_from_buffer(out.data, "").get("n-pages") == 4

    def test_a_still_lossless_webp_tries_lossy_before_it_is_downscaled(self, settings):
        noise = pyvips.Image.gaussnoise(400, 300, sigma=40, mean=128).cast("uchar")
        data = noise.bandjoin([noise, noise]).copy(interpretation="srgb").webpsave_buffer(lossless=True)
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "MAX_STORED_IMAGE_SIZE": len(data) // 2}
        out = sanitize_image(data)
        attempts = out.report["attempts"]
        assert [a.get("q") for a in attempts][:3] == [None, None, 95]
        assert (attempts[2]["w"], attempts[2]["h"]) == (400, 300)

    def test_an_animated_gif_over_the_budget_is_refused_after_one_encode(self, settings, caplog):
        frames = [PILImage.effect_noise((120, 90), 60 + 10 * i).convert("P") for i in range(4)]
        buf = io.BytesIO()
        frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:], duration=100, loop=0)
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "MAX_STORED_IMAGE_SIZE": 1000}
        with caplog.at_level(logging.WARNING, logger="stapel_cdn"), pytest.raises(geostrip.LocationStripTooLarge):
            sanitize_image(buf.getvalue())
        (line,) = [r.getMessage() for r in caplog.records if r.name == "stapel_cdn.geostrip"]
        assert line.count("'q': None") == 1  # one encode, no resize

    def test_a_lossless_png_is_compressed_harder_before_it_is_downscaled(self, settings):
        g = pyvips.Image.xyz(600, 400)
        img = ((g[0] * 0.3 + g[1] * 0.2) % 256).cast("uchar")
        png = img.bandjoin([img, (img * 0.5).cast("uchar")]).copy(interpretation="srgb").pngsave_buffer(compression=1)
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "MAX_STORED_IMAGE_SIZE": 10 * MiB}
        default = sanitize_image(png).report["attempts"][0]["bytes"]
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "MAX_STORED_IMAGE_SIZE": default - 1}
        out = sanitize_image(png)
        attempts = out.report["attempts"]
        assert len(attempts) == 2 and attempts[1]["max_compression"] is True
        assert (out.width, out.height) == (600, 400) and out.report["downscaled"] is False
        assert len(out.data) < default
        assert pyvips.Image.new_from_buffer(out.data, "").avg() == pytest.approx(
            pyvips.Image.new_from_buffer(png, "").avg()
        )  # lossless: same pixels


class TestDecodeOnce:
    def _count_copies(self, data, budget):
        import sys
        from types import SimpleNamespace
        from unittest.mock import patch

        from stapel_cdn import _sanitize_worker as worker

        calls = []
        real = pyvips.Image.copy_memory

        def counting(self):
            calls.append(1)
            return real(self)

        out = io.BytesIO()
        with patch.object(pyvips.Image, "copy_memory", counting), \
                patch.object(sys, "stdout", SimpleNamespace(buffer=out)):
            worker.sanitize(data, "jpeg", 50_000_000, 0, budget, 60.0, False)
        return len(calls)

    def test_no_copy_when_the_first_encode_fits(self):
        buf = io.BytesIO()
        PILImage.new("RGB", (400, 300), (10, 20, 30)).save(buf, "JPEG")
        assert self._count_copies(buf.getvalue(), 10 * MiB) == 0

    def test_one_copy_when_the_ladder_runs(self):
        noise = pyvips.Image.gaussnoise(400, 300, sigma=60, mean=128).cast("uchar")
        data = noise.bandjoin([noise, noise]).copy(interpretation="srgb").jpegsave_buffer(Q=90)
        assert self._count_copies(data, 1000) >= 1


class TestRefusalLogs:
    def test_the_client_extension_is_logged_quoted(self, caplog):
        from stapel_core.django.api.errors import StapelValidationError

        from stapel_cdn.serializers import FileUploadSerializer

        with caplog.at_level(logging.WARNING, logger="stapel_cdn"), pytest.raises(StapelValidationError):
            FileUploadSerializer().validate_file(SimpleUploadedFile("a.ex\ne\x1b[31m", b"x"))
        (line,) = [r.getMessage() for r in caplog.records if r.name.startswith("stapel_cdn")]
        assert "\n" not in line and "\x1b" not in line
        assert "'.ex\\ne\\x1b[31m'" in line


class TestOptimisedPngAtTheCap:
    def test_a_png_libvips_cannot_match_is_downscaled_not_refused(self, settings):
        # An optimised palette PNG exactly at the cap: libvips writes it as RGB,
        # larger at every compression, so the still is downscaled to fit.
        # Refused (413) only if the time budget runs out first.
        im = PILImage.effect_noise((1200, 900), 80).convert("RGB").quantize(64)
        buf = io.BytesIO()
        im.save(buf, "PNG", optimize=True)
        png = buf.getvalue()
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "MAX_STORED_IMAGE_SIZE": len(png)}
        out = sanitize_image(png)
        attempts = out.report["attempts"]
        assert attempts[0]["bytes"] > len(png) and attempts[1]["max_compression"] is True
        assert out.report["downscaled"] is True and out.width < 1200
        assert len(out.data) <= len(png)
