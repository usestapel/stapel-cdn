"""A document saves under its own name; media keeps rendering in place.

A browser ignores ``<a download>`` on a cross-origin URL, and a chat's
attachment link redirects to this CDN's signed door. Only
``Content-Disposition: attachment`` with the uploader's name makes the file
save as ``contract.pdf`` instead of opening in the tab under the stored name.
Images, video and voice notes are served ``inline`` as before.
"""
from urllib.parse import quote

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APIClient
from stapel_core.django.users.models import User

from stapel_cdn import tasks
from stapel_cdn.models import Audio, File
from stapel_cdn.protected import download_name

pytestmark = pytest.mark.django_db

PDF = b"%PDF-1.4\n" + b"x" * 64
WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 512


@pytest.fixture
def media_root(tmp_path, settings, monkeypatch):
    settings.MEDIA_ROOT = str(tmp_path)
    settings.MEDIA_URL = "/media/"
    monkeypatch.setattr(tasks.process_audio_async, "delay", lambda audio_id: None)
    return tmp_path


@pytest.fixture
def uploader(db):
    return User.objects.create_user(
        username="writer", email="writer@example.com", password="pw-123456"
    )


def _upload_file(uploader, name):
    client = APIClient()
    client.force_authenticate(user=uploader)
    r = client.post(
        "/cdn/api/v1/upload/file/",
        {"file": SimpleUploadedFile(name, PDF, content_type="application/pdf")},
        format="multipart",
    )
    assert r.status_code == 201, r.content
    return File.objects.get(uploaded_by=uploader)


def _fetch(row):
    url = row.original.url
    assert "/signed/" in url, url
    response = APIClient().get(url)
    assert response.status_code == 200
    return response


def test_an_ascii_name_is_a_quoted_attachment(media_root, uploader):
    row = _upload_file(uploader, "contract.pdf")
    response = _fetch(row)
    assert response["Content-Disposition"] == 'attachment; filename="contract.pdf"'
    assert response["Content-Type"] == "application/pdf"


def test_a_non_ascii_name_is_rfc_5987_encoded_and_keeps_its_spaces(media_root, uploader):
    """The stored basename is sanitized by the storage (spaces become
    underscores); the download name is the uploader's, byte for byte."""
    name = "résumé – final.pdf"
    row = _upload_file(uploader, name)
    assert row.original_filename == name
    response = _fetch(row)
    assert response["Content-Disposition"] == "attachment; filename*=utf-8''" + quote(name)


def test_quotes_in_a_name_are_escaped(media_root, uploader):
    row = _upload_file(uploader, "plan.pdf")
    File.objects.filter(pk=row.pk).update(original_filename='say "hi".pdf')
    response = _fetch(row)
    assert response["Content-Disposition"] == r'attachment; filename="say \"hi\".pdf"'


def test_control_characters_never_reach_the_header(media_root, uploader):
    row = _upload_file(uploader, "plan.pdf")
    File.objects.filter(pk=row.pk).update(original_filename="a\r\nSet-Cookie: x.pdf")
    response = _fetch(row)
    assert response["Content-Disposition"] == 'attachment; filename="aSet-Cookie: x.pdf"'


def test_without_a_row_the_stored_name_is_used(media_root, uploader):
    row = _upload_file(uploader, "plan.pdf")
    path = row.original.path
    File.objects.filter(pk=row.pk).update(original="private/file/elsewhere/plan.pdf")
    assert download_name(path) == "plan.pdf"


def test_a_voice_note_stays_inline(media_root, uploader):
    client = APIClient()
    client.force_authenticate(user=uploader)
    r = client.post(
        "/cdn/api/v1/upload/audio/",
        {"file": SimpleUploadedFile("voice.webm", WEBM, content_type="audio/webm")},
        format="multipart",
    )
    assert r.status_code == 201, r.content
    row = Audio.objects.get(uploaded_by=uploader)
    response = _fetch(row)
    assert response["Content-Disposition"].startswith("inline")
    assert response["Content-Type"] == "audio/webm"
    assert download_name(row.original.path) is None


def test_only_the_private_file_tree_is_a_download(media_root, settings, tmp_path):
    settings.STAPEL_CDN = {"PRIVATE_MEDIA_PREFIX": "private/"}
    for rel in ("private/audio/x/v.webm", "protected/image/x/clean/a.webp", "video/x/v.mp4"):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
        assert download_name(str(path)) is None, rel
