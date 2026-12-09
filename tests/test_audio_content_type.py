"""A recording is served and described as audio, whatever its container.

``mimetypes`` answers by extension alone: a ``.webm`` voice note (the
MediaRecorder default) is ``video/webm`` there and an ``.m4a`` one
``audio/mp4a-latm``. The signed door used to serve exactly that, while the
describe snapshot of the same row said ``audio/webm``. The type is decided
from the CDN's own layout, never from the uploader's Content-Type header,
which nothing at intake checks.
"""
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APIClient
from stapel_core.django.users.models import User

from stapel_cdn import tasks
from stapel_cdn.conf import cdn_settings
from stapel_cdn.metadata import AUDIO_MIME_TYPES, audio_mime, build_render_metadata
from stapel_cdn.models import Audio, File
from stapel_cdn.protected import served_content_type

pytestmark = pytest.mark.django_db

WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 512
M4A = b"\x00\x00\x00\x20ftypM4A " + b"\x00" * 512


@pytest.fixture
def media_root(tmp_path, settings, monkeypatch):
    settings.MEDIA_ROOT = str(tmp_path)
    settings.MEDIA_URL = "/media/"
    monkeypatch.setattr(tasks.process_audio_async, "delay", lambda audio_id: None)
    return tmp_path


@pytest.fixture
def uploader(db):
    return User.objects.create_user(
        username="speaker", email="speaker@example.com", password="pw-123456"
    )


def _upload(uploader, name, body, content_type):
    client = APIClient()
    client.force_authenticate(user=uploader)
    r = client.post(
        "/cdn/api/v1/upload/audio/",
        {"file": SimpleUploadedFile(name, body, content_type=content_type)},
        format="multipart",
    )
    assert r.status_code == 201, r.content
    return Audio.objects.get(file_hash=r.json()["audio"]["ref"].split("/", 1)[1])


def _served(row):
    snapshot = build_render_metadata(row)
    [original] = [v for v in snapshot["variants"] if v["tier"] == "original"]
    assert "/signed/" in original["url"], original["url"]
    response = APIClient().get(original["url"])
    assert response.status_code == 200
    return response["Content-Type"]


@pytest.mark.parametrize(
    ("name", "body", "sent_as", "served_as"),
    [
        ("voice.webm", WEBM, "audio/webm", "audio/webm"),
        ("voice.m4a", M4A, "audio/x-m4a", "audio/mp4"),
        # The header is the caller's word and is not what decides.
        ("voice.webm", WEBM, "text/html", "audio/webm"),
    ],
)
def test_the_signed_door_serves_a_recording_as_audio(
    media_root, uploader, name, body, sent_as, served_as
):
    row = _upload(uploader, name, body, sent_as)
    assert _served(row) == served_as


def test_a_document_keeps_the_extension_answer(media_root, uploader):
    row = File.objects.create(
        file_hash="d4" * 32,
        original_filename="contract.pdf",
        file_extension=".pdf",
        mime_type="application/pdf",
        original_size=10,
        uploaded_by=uploader,
        original=SimpleUploadedFile("contract.pdf", b"%PDF-1.4 x", content_type="application/pdf"),
    )
    assert served_content_type(row.original.path) == "application/pdf"


def test_a_described_recording_without_a_stored_type_is_audio(media_root, uploader):
    row = _upload(uploader, "voice.webm", WEBM, "audio/webm")
    Audio.objects.filter(pk=row.pk).update(mime_type="")
    row.refresh_from_db()
    assert build_render_metadata(row)["mime"] == "audio/webm"


def test_every_default_audio_extension_maps_to_audio():
    for ext in cdn_settings.ALLOWED_AUDIO_EXTENSIONS:
        assert audio_mime(ext).startswith("audio/"), ext
        assert ext in AUDIO_MIME_TYPES, ext
    assert audio_mime(".3gp") == "audio/3gpp"


@pytest.mark.parametrize(
    ("sent_as", "described_as"),
    [
        ("text/html", "audio/webm"),
        ("video/webm", "audio/webm"),
        ("application/octet-stream", "audio/webm"),
        # An audio type the uploader named is kept, even where the
        # extension would say otherwise.
        ("audio/ogg", "audio/ogg"),
    ],
)
def test_the_snapshot_takes_the_uploaders_type_only_when_it_is_audio(
    media_root, uploader, sent_as, described_as
):
    row = _upload(uploader, "voice.webm", WEBM, sent_as)
    assert build_render_metadata(row)["mime"] == described_as
