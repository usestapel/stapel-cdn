"""Phone cameras write ``.3gp`` and ``.m4v``; both are accepted as video and
described with a video type on every host.

``mimetypes`` reads the host's ``mime.types`` on top of a small builtin
table: without that file ``.3gp`` is ``audio/3gpp`` and ``.m4v`` is unknown.
``metadata.VIDEO_MIME_TYPES`` answers for every default extension instead.
"""
import mimetypes

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APIClient
from stapel_core.django.users.models import User

from stapel_cdn.conf import cdn_settings
from stapel_cdn.metadata import VIDEO_MIME_TYPES, build_render_metadata, video_mime
from stapel_cdn.models import Video

pytestmark = pytest.mark.django_db

THREE_GP = b"\x00\x00\x00\x14ftyp3gp4\x00\x00\x02\x003gp4isom-phone-clip"
M4V = b"\x00\x00\x00\x1cftypM4V \x00\x00\x00\x01M4V M4A mp42isom-gallery"


@pytest.fixture
def media_root(tmp_path, settings):
    settings.MEDIA_ROOT = str(tmp_path)
    settings.MEDIA_URL = "/media/"
    return tmp_path


@pytest.fixture
def client(db):
    user = User.objects.create_user(
        username="filmer", email="filmer@example.com", password="pw-123456"
    )
    c = APIClient()
    c.force_authenticate(user=user)
    return c


@pytest.mark.parametrize(
    ("name", "body", "sent_as", "described_as"),
    [
        ("clip.3gp", THREE_GP, "video/3gpp", "video/3gpp"),
        ("IMG_0001.M4V", M4V, "video/x-m4v", "video/mp4"),
    ],
)
def test_a_phone_video_is_accepted_and_described_as_video(
    media_root, client, name, body, sent_as, described_as
):
    r = client.post(
        "/cdn/api/v1/upload/video/",
        {"file": SimpleUploadedFile(name, body, content_type=sent_as)},
        format="multipart",
    )
    assert r.status_code == 201, r.content
    row = Video.objects.get(id=r.data["video"]["id"])
    snapshot = build_render_metadata(row)
    assert snapshot["kind"] == "video"
    assert snapshot["mime"] == described_as


def test_every_default_video_extension_has_a_video_type_without_the_host_table(monkeypatch):
    """Answered from the table, not from whatever mime.types this host has."""
    monkeypatch.setattr(mimetypes, "guess_type", lambda *a, **k: (None, None))
    for ext in cdn_settings.ALLOWED_VIDEO_EXTENSIONS:
        assert ext in VIDEO_MIME_TYPES, ext
        assert video_mime(ext).startswith("video/"), ext
    assert video_mime(".3gp") == "video/3gpp"
    assert video_mime("clip.m4v") == "video/mp4"


def test_an_unlisted_extension_is_still_refused(media_root, client):
    r = client.post(
        "/cdn/api/v1/upload/video/",
        {"file": SimpleUploadedFile("clip.flv", b"FLV\x01-not-allowed", content_type="video/x-flv")},
        format="multipart",
    )
    assert r.status_code == 400
