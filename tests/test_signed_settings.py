"""How long a signed link lives per kind, where it points, and who sends the bytes."""
import time
from unittest.mock import patch

import pytest
from django.core.checks import run_checks
from rest_framework.test import APIClient

from stapel_cdn.conf import cdn_settings
from stapel_cdn.protected import signed_url, ttl_seconds
from stapel_cdn.tests.test_signed_range import DATA, NAMES, body, media_root, put  # noqa: F401

pytestmark = pytest.mark.django_db
VIDEO, POSTER, AUDIO, FILE, IMAGE = NAMES


@pytest.fixture(autouse=True)
def settings_read_afresh():
    """The environment is not watched: forget what a test put there."""
    yield
    cdn_settings.reload()


def opens(url, after):
    with patch("django.core.signing.time.time", return_value=time.time() + after):
        return APIClient().get(url).status_code == 200


@pytest.mark.parametrize("name,seconds", [
    (VIDEO, 3600), (POSTER, 3600), (AUDIO, 3600), (FILE, 900), (IMAGE, 900),
])
def test_the_lifetime_follows_the_kind(media_root, name, seconds):  # noqa: F811
    url = put(media_root, name)
    assert opens(url, seconds - 10)
    assert not opens(url, seconds + 10)


@pytest.mark.parametrize("key,name", [
    ("SIGNED_VIDEO_TTL_SECONDS", VIDEO), ("SIGNED_AUDIO_TTL_SECONDS", AUDIO),
    ("SIGNED_MEDIA_TTL_SECONDS", FILE),
])
def test_each_lifetime_is_a_setting(media_root, settings, key, name):  # noqa: F811
    settings.STAPEL_CDN = {key: "60"}
    url = put(media_root, name)
    assert opens(url, 50) and not opens(url, 70)


def test_a_general_lifetime_of_the_host_still_covers_recordings(media_root, settings):  # noqa: F811
    settings.STAPEL_CDN = {"SIGNED_MEDIA_TTL_SECONDS": 60}
    url = put(media_root, AUDIO)
    assert opens(url, 50) and not opens(url, 70)


@pytest.mark.parametrize("where", ["STAPEL_CDN", "flat", "environment"])
@pytest.mark.parametrize("value", [900, 600])
def test_a_general_lifetime_the_host_set_is_kept_whatever_it_is(settings, monkeypatch, where, value):
    settings.STAPEL_CDN = {"SIGNED_MEDIA_TTL_SECONDS": value} if where == "STAPEL_CDN" else {}
    if where == "flat":
        settings.SIGNED_MEDIA_TTL_SECONDS = value
    if where == "environment":
        monkeypatch.setenv("SIGNED_MEDIA_TTL_SECONDS", str(value))
        cdn_settings.reload()
    assert ttl_seconds(AUDIO) == value
    assert ttl_seconds(FILE) == value
    assert ttl_seconds(VIDEO) == 3600


LIFETIMES = {"SIGNED_MEDIA_TTL_SECONDS": (FILE, 900), "SIGNED_VIDEO_TTL_SECONDS": (VIDEO, 3600),
             "SIGNED_AUDIO_TTL_SECONDS": (AUDIO, 3600)}


def lifetime_warnings():
    return [m for m in run_checks() if m.id == "stapel_cdn.private.W032"]


@pytest.mark.parametrize("blank", ["", "  "])
@pytest.mark.parametrize("where", ["STAPEL_CDN", "environment"])
def test_an_empty_lifetime_is_no_lifetime(settings, monkeypatch, where, blank):
    settings.STAPEL_CDN = dict.fromkeys(LIFETIMES, blank) if where == "STAPEL_CDN" else {}
    if where == "environment":
        for key in LIFETIMES:
            monkeypatch.setenv(key, blank)
        cdn_settings.reload()
    assert {key: ttl_seconds(name) for key, (name, _) in LIFETIMES.items()} == {
        key: default for key, (_, default) in LIFETIMES.items()
    }
    assert lifetime_warnings() == []


@pytest.mark.parametrize("value", ["an hour", "1h", "0", "-5", "3600.5"])
@pytest.mark.parametrize("where", ["STAPEL_CDN", "environment"])
@pytest.mark.parametrize("key", LIFETIMES)
def test_a_wrong_lifetime_is_named_by_a_check(media_root, settings, monkeypatch, key, where, value):  # noqa: F811
    settings.STAPEL_CDN = {key: value} if where == "STAPEL_CDN" else {}
    if where == "environment":
        monkeypatch.setenv(key, value)
        cdn_settings.reload()
    found = lifetime_warnings()
    assert len(found) == 1
    assert key in found[0].msg and value in found[0].msg and "seconds" in found[0].msg
    assert not opens(put(media_root, LIFETIMES[key][0]), 1)


def test_usable_lifetimes_are_not_reported(settings):
    assert lifetime_warnings() == []
    settings.STAPEL_CDN = {"SIGNED_MEDIA_TTL_SECONDS": "900", "SIGNED_AUDIO_TTL_SECONDS": 60}
    assert lifetime_warnings() == []


def test_a_link_is_relative_without_a_base_and_absolute_with_one(settings):
    relative = signed_url(FILE)
    assert relative.startswith("/")
    settings.STAPEL_CDN = {"SIGNED_URL_BASE": "https://api.example.com/"}
    path = relative.rsplit("signed/", 1)[0]
    assert signed_url(FILE).startswith("https://api.example.com" + path)


@pytest.mark.parametrize("base", [
    "api.example.com", "//api.example.com", "ftp://api.example.com", "https://", "https://a.example/?x=1",
    "https://[bad",
])
def test_an_unusable_base_is_reported_and_not_used(settings, base):
    settings.STAPEL_CDN = {"SIGNED_URL_BASE": base}
    assert signed_url(FILE).startswith("/")
    assert "stapel_cdn.private.W030" in {m.id for m in run_checks()}


@pytest.mark.parametrize("cors", [
    {"CORS_ALLOWED_ORIGINS": ["https://www.example.com"]},
    {"CORS_ALLOWED_ORIGIN_REGEXES": [r"^https://.*\.example\.com$"]},
    {"CORS_ALLOW_ALL_ORIGINS": True},
])
def test_a_site_on_another_origin_is_told_about_the_base(settings, cors):
    def hinted():
        return [m for m in run_checks() if m.id == "stapel_cdn.private.I031"]

    for key in ("CORS_ALLOWED_ORIGINS", "CORS_ALLOWED_ORIGIN_REGEXES", "CORS_ALLOW_ALL_ORIGINS"):
        setattr(settings, key, None)
    assert hinted() == []
    for key, value in cors.items():
        setattr(settings, key, value)
    assert len(hinted()) == 1 and not hinted()[0].is_serious()
    settings.STAPEL_CDN = {"SIGNED_URL_BASE": "https://api.example.com"}
    assert hinted() == []


def test_the_web_server_sends_the_bytes(media_root, settings):  # noqa: F811
    url = put(media_root, "private/file/" + "c" * 64 + "/a b?ü%41.pdf")
    settings.STAPEL_CDN = {"SIGNED_MEDIA_ACCEL_PREFIX": "/_cdn_files/"}
    response = APIClient().get(url, headers={"Range": "bytes=0-1"})
    assert (response.status_code, body(response)) == (200, b"")
    assert response["X-Accel-Redirect"] == (
        "/_cdn_files/private/file/" + "c" * 64 + "/a%20b%3F%C3%BC%2541.pdf"
    )
    assert response["Content-Type"] == "application/pdf"
    assert response["Content-Disposition"].startswith("attachment")
    assert response["Cache-Control"] == "private, no-store"
    for header in ("Content-Length", "Content-Range", "Accept-Ranges", "ETag"):
        assert header not in response
    assert "X-Accel-Redirect" not in APIClient().get(signed_url(VIDEO))


def test_without_the_setting_the_application_sends_them(media_root):  # noqa: F811
    response = APIClient().get(put(media_root, FILE))
    assert "X-Accel-Redirect" not in response and body(response) == DATA
