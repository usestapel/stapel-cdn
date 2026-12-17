"""Provider avatars at sign-in survive sanitisation, the stored-size ladder and
source-metadata capture — or fail soft.

The only server-side caller of ``cdn.import_from_url`` among the libraries is
stapel-profiles (``actions.py``, the ``user.registered`` handler, 0.24.0): it
calls ``call("cdn.import_from_url", {"url": avatar_url, "image_type":
"avatar", "caller": str(user_id)})`` and swallows any exception with one
WARNING, leaving the profile without an avatar. In a monolith that handler
runs in the sign-in request's on-commit, so this module holds the cdn half of
the contract at that exact seam:

* every shape a provider avatar takes (JPEG/PNG/WebP/GIF, a redirect, a URL
  without an extension, a generic or missing content type) imports;
* everything else (SVG, garbage, an HTTP error, a busy sanitiser) raises a
  ``FunctionCallError`` the caller can swallow, logs exactly one WARNING here
  and stores nothing;
* a busy sanitiser costs the login ``IMPORT_SANITIZE_QUEUE_WAIT_S``, not the
  upload routes' ``SANITIZE_QUEUE_WAIT_S``.
"""
import io
import logging
import socket
import time

import pytest
from PIL import Image as PILImage
from stapel_core.comm import call
from stapel_core.comm.exceptions import FunctionCallError

from stapel_cdn import fetch, geostrip
from stapel_cdn.models import Image
from stapel_cdn.tests.test_strip_location import assert_no_location, jpeg_with_gps

pytestmark = pytest.mark.django_db

PROVIDER = "avatars.provider.example"


@pytest.fixture(autouse=True)
def _env(settings, tmp_path, monkeypatch):
    from django.core.cache import cache

    settings.MEDIA_ROOT = str(tmp_path)
    settings.STAPEL_CDN = {"ASSET_TYPES": ("avatar", "product"), "STRIP_LOCATION_METADATA": True}
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
    )
    monkeypatch.setattr("stapel_cdn.tasks.process_image_async", lambda *a, **k: None, raising=False)
    cache.clear()
    yield
    cache.clear()
    geostrip._slots = None


class _Response:
    def __init__(self, status=200, headers=None, body=b""):
        self.status = status
        self._headers = {k.lower(): v for k, v in (headers or {}).items()}
        self._body = io.BytesIO(body)

    def getheader(self, name, default=None):
        return self._headers.get(name.lower(), default)

    def read(self, n=-1):
        return self._body.read(n)

    def close(self):
        pass


def _serve(monkeypatch, routes):
    """``routes``: ``{(host, path): _Response}`` for the pinned-IP opener."""
    seen = []

    def opener(host, ip, port, path):
        seen.append((host, path))
        canned = routes[(host, path)]
        return _Response(canned.status, canned._headers, canned._body.getvalue())

    monkeypatch.setattr(fetch, "_open", opener)
    return seen


def _image(fmt, **save):
    buf = io.BytesIO()
    PILImage.new("RGB", (96, 96), (200, 80, 40)).save(buf, fmt, **save)
    return buf.getvalue()


def _sign_in_import(url, user_id=42):
    """The call stapel-profiles makes on ``user.registered``, verbatim."""
    return call("cdn.import_from_url", {"url": url, "image_type": "avatar", "caller": str(user_id)})


def _profiles_handler(url):
    """stapel-profiles 0.24.0's contract around that call: a refusal is
    logged and swallowed, the sign-in goes on without an avatar."""
    try:
        result = _sign_in_import(url)
    except Exception:
        logging.getLogger("profiles.like").warning("failed to import provider avatar")
        return None
    return result.get("ref")


def _cdn_warnings(caplog):
    return [r for r in caplog.records if r.name.startswith("stapel_cdn") and r.levelno >= logging.WARNING]


class TestProviderAvatarsImport:
    @pytest.mark.parametrize("fmt,ctype,ext", [
        ("JPEG", "image/jpeg", ".jpg"),
        ("PNG", "image/png", ".png"),
        ("WEBP", "image/webp", ".webp"),
        ("GIF", "image/gif", ".gif"),
    ])
    def test_formats(self, monkeypatch, caplog, fmt, ctype, ext):
        _serve(monkeypatch, {(PROVIDER, "/a/photo"): _Response(200, {"Content-Type": ctype}, _image(fmt))})
        with caplog.at_level(logging.WARNING):
            ref = _profiles_handler(f"https://{PROVIDER}/a/photo")
        assert ref and ref.startswith("avatar/")
        image = Image.objects.get()
        assert image.file_extension in (ext, ".png")  # a libvips without GIF save writes PNG
        assert image.source_metadata["import"] == {
            "host": PROVIDER, "final_host": PROVIDER, "content_type": ctype, "redirects": 0,
        }
        assert image.reencode_report["stored"]["bytes"] == image.original_size
        assert _cdn_warnings(caplog) == []

    def test_redirect_to_another_host(self, monkeypatch):
        seen = _serve(monkeypatch, {
            (PROVIDER, "/u/1"): _Response(302, {"Location": "https://img.cdn.example/p/1.jpg?sig=secret"}),
            ("img.cdn.example", "/p/1.jpg?sig=secret"): _Response(200, {"Content-Type": "image/jpeg"}, _image("JPEG")),
        })
        assert _profiles_handler(f"https://{PROVIDER}/u/1")
        assert seen == [(PROVIDER, "/u/1"), ("img.cdn.example", "/p/1.jpg?sig=secret")]
        meta = Image.objects.get().source_metadata
        assert meta["import"] == {
            "host": PROVIDER, "final_host": "img.cdn.example", "content_type": "image/jpeg", "redirects": 1,
        }
        assert "secret" not in str(meta)  # hosts only, never the signed URL

    @pytest.mark.parametrize("headers", [
        {"Content-Type": "application/octet-stream"},
        {"Content-Type": "binary/octet-stream"},
        {},
    ])
    def test_no_extension_and_a_generic_or_missing_content_type(self, monkeypatch, headers):
        _serve(monkeypatch, {(PROVIDER, "/avatar"): _Response(200, headers, _image("JPEG"))})
        assert _profiles_handler(f"https://{PROVIDER}/avatar")
        assert Image.objects.get().source_metadata["import"]["content_type"] == (
            headers.get("Content-Type") or "(none)"
        )

    def test_an_ownerless_import_keeps_only_the_provenance(self, monkeypatch):
        """The row belongs to no account (service pool), so no account
        erasure reaches it: the file's GPS/EXIF is neither kept on the row
        nor left in the file; only where it came from is recorded."""
        _serve(monkeypatch, {(PROVIDER, "/g"): _Response(200, {"Content-Type": "image/jpeg"}, jpeg_with_gps(size=(64, 48)))})
        assert _profiles_handler(f"https://{PROVIDER}/g")
        image = Image.objects.get()
        assert image.uploaded_by_id is None
        assert image.source_metadata == {
            "v": 1,
            "import": {"host": PROVIDER, "final_host": PROVIDER, "content_type": "image/jpeg", "redirects": 0},
        }
        assert_no_location(open(image.original.path, "rb").read(), "imported avatar")

    def test_a_big_provider_photo_goes_through_the_ladder(self, monkeypatch, settings):
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "MAX_STORED_PIXELS": 4000}
        _serve(monkeypatch, {(PROVIDER, "/big"): _Response(200, {"Content-Type": "image/jpeg"}, _image("JPEG"))})
        assert _profiles_handler(f"https://{PROVIDER}/big")
        image = Image.objects.get()
        assert image.reencode_report["downscaled"] is True
        assert image.original_width * image.original_height <= 4000


class TestProviderAvatarsFailSoft:
    @pytest.mark.parametrize("name,response,code", [
        ("svg", _Response(200, {"Content-Type": "image/svg+xml"}, b'<svg xmlns="http://www.w3.org/2000/svg"/>'), "not_an_image"),
        ("html", _Response(200, {"Content-Type": "text/html"}, b"<html>"), "not_image_content_type"),
        ("garbage", _Response(200, {"Content-Type": "image/jpeg"}, b"\xff\xd8\xff" + b"\x00" * 64), "not_an_image"),
        ("404", _Response(404, {}, b""), "bad_status"),
    ])
    def test_refusals_never_fail_the_sign_in(self, monkeypatch, caplog, name, response, code):
        _serve(monkeypatch, {(PROVIDER, "/x"): response})
        with caplog.at_level(logging.WARNING):
            assert _profiles_handler(f"https://{PROVIDER}/x") is None
            with pytest.raises(FunctionCallError):
                _sign_in_import(f"https://{PROVIDER}/x")
        warnings = _cdn_warnings(caplog)
        assert len(warnings) == 2  # one per attempt, each naming the code
        assert all(code in w.getMessage() for w in warnings)
        assert Image.objects.count() == 0

    def test_an_unsanitisable_image_fails_soft(self, monkeypatch, caplog):
        from unittest.mock import patch

        _serve(monkeypatch, {(PROVIDER, "/x"): _Response(200, {"Content-Type": "image/png"}, _image("PNG"))})
        with patch("stapel_cdn.geostrip.sanitize_image", side_effect=geostrip.LocationStripRefused("boom")), \
                caplog.at_level(logging.WARNING):
            assert _profiles_handler(f"https://{PROVIDER}/x") is None
        (warning,) = _cdn_warnings(caplog)
        assert "image_not_sanitizable" in warning.getMessage()
        assert Image.objects.count() == 0

    def test_a_busy_sanitiser_costs_the_sign_in_about_a_second_not_ten(self, monkeypatch, settings, caplog):
        settings.STAPEL_CDN = {
            **settings.STAPEL_CDN,
            "SANITIZE_MAX_CONCURRENCY": 1,
            "SANITIZE_QUEUE_WAIT_S": 10,
            "IMPORT_SANITIZE_QUEUE_WAIT_S": 0.3,
        }
        _serve(monkeypatch, {(PROVIDER, "/x"): _Response(200, {"Content-Type": "image/png"}, _image("PNG"))})
        geostrip._slots = None
        held = geostrip._acquire_slot()
        try:
            started = time.monotonic()
            with caplog.at_level(logging.WARNING):
                assert _profiles_handler(f"https://{PROVIDER}/x") is None
            elapsed = time.monotonic() - started
        finally:
            held.release()
        assert elapsed < 3, elapsed
        (warning,) = _cdn_warnings(caplog)
        assert "sanitizer_busy" in warning.getMessage()
        assert Image.objects.count() == 0
        # The slot is free again: the next sign-in imports.
        assert _profiles_handler(f"https://{PROVIDER}/x")


class _SlowResponse(_Response):
    """A provider that answers 200 and then drips the body."""

    def __init__(self, body, delay):
        super().__init__(200, {"Content-Type": "image/jpeg"}, body)
        self._delay = delay

    def read(self, n=-1):
        time.sleep(self._delay)
        return self._body.read(16)


class TestImportDeadline:
    def test_shipped_default(self):
        from stapel_cdn.conf import DEFAULTS

        assert DEFAULTS["IMPORT_DEADLINE_S"] == 5.0

    def test_a_dripping_provider_costs_the_sign_in_the_deadline_not_the_body(self, monkeypatch, settings, caplog):
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "IMPORT_DEADLINE_S": 0.5}
        body = _image("JPEG")
        assert len(body) > 16 * 20  # at 0.1 s per 16 bytes the full body would take > 2 s
        monkeypatch.setattr(fetch, "_open", lambda *a: _SlowResponse(body, 0.1))
        started = time.monotonic()
        with caplog.at_level(logging.WARNING):
            assert _profiles_handler(f"https://{PROVIDER}/slow") is None
        assert time.monotonic() - started < 1.5
        (warning,) = _cdn_warnings(caplog)
        assert "deadline_exceeded" in warning.getMessage()
        assert Image.objects.count() == 0

    def test_the_sanitiser_gets_what_is_left_of_the_deadline(self, monkeypatch, settings):
        # Wide margins: a 3 s deadline once ran out under load before the
        # child answered. The timeout must still be the deadline's remainder,
        # not SANITIZE_TIMEOUT_S.
        settings.STAPEL_CDN = {
            **settings.STAPEL_CDN, "IMPORT_DEADLINE_S": 30.0, "SANITIZE_TIMEOUT_S": 120,
            "IMPORT_SANITIZE_QUEUE_WAIT_S": 1,
        }
        _serve(monkeypatch, {(PROVIDER, "/a"): _Response(200, {"Content-Type": "image/png"}, _image("PNG"))})
        seen = {}
        real = geostrip._run_worker

        def spy(mode_args, data, queue_wait=None, timeout=None):
            seen["timeout"], seen["queue_wait"] = timeout, queue_wait
            return real(mode_args, data, queue_wait, timeout)

        monkeypatch.setattr(geostrip, "_run_worker", spy)
        assert _profiles_handler(f"https://{PROVIDER}/a")
        assert 0 < seen["timeout"] <= 30.0 and seen["queue_wait"] <= 1

    def test_a_sanitiser_timeout_past_the_deadline_is_named_so(self, monkeypatch, settings, caplog):
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "IMPORT_DEADLINE_S": 0.3}
        _serve(monkeypatch, {(PROVIDER, "/a"): _Response(200, {"Content-Type": "image/png"}, _image("PNG"))})

        def slow(*a, **k):
            time.sleep(0.4)
            raise geostrip.LocationStripInterrupted("time budget of 0.3s exceeded")

        monkeypatch.setattr(geostrip, "_run_worker", slow)
        with caplog.at_level(logging.WARNING):
            assert _profiles_handler(f"https://{PROVIDER}/a") is None
        (warning,) = _cdn_warnings(caplog)
        assert "deadline_exceeded" in warning.getMessage()
