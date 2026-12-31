"""The public tree of the videos is where the default storage has it, with the permissions
that storage gives: beside MEDIA_ROOT, on another volume, or without local paths."""
import os
import stat

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import Storage, storages
from rest_framework.test import APIClient
from stapel_core.comm import call

from stapel_cdn import erasure, tasks, video_place
from stapel_cdn.models import Video
from stapel_cdn.storage import cdn_storage, video_storage
from stapel_cdn.storage_identity import MARKER_NAME

from .test_video_place import (  # noqa: F401 - fixtures
    ann, claim, clip, files, media_root, pytestmark, stored, the_copy, tree,
)

REAL_VIDEOS = True  # conftest.py
FILE_SYSTEM = "django.core.files.storage.FileSystemStorage"


class Bucket(Storage):
    """An object storage: names, no paths and no directories."""

    objects: dict = {}

    def _open(self, name, mode="rb"):
        return ContentFile(self.objects[name], name=name)

    def _save(self, name, content):
        self.objects[name] = b"".join(content.chunks())
        return name

    def exists(self, name):
        return name in self.objects

    def delete(self, name):
        self.objects.pop(name, None)

    def size(self, name):
        return len(self.objects[name])

    def url(self, name):
        return f"https://bucket.example/{name}"

    def get_modified_time(self, name):
        from django.utils import timezone

        return timezone.now()

    def listdir(self, path):
        return [], [n[len(path) + 1:] for n in self.objects if n.startswith(f"{path}/")]


@pytest.fixture
def default(settings):
    def use(backend, **options):
        settings.STORAGES = {**settings.STORAGES, "default": {"BACKEND": backend, "OPTIONS": options}}
        return storages["default"]
    return use


@pytest.fixture
def second(default, tmp_path):
    default(FILE_SYSTEM, location=str(tmp_path / "second"), base_url="/second/")
    return tmp_path / "second"


@pytest.fixture
def bucket(default):
    Bucket.objects = {}
    default(f"{__name__}.Bucket")
    return Bucket.objects


@pytest.fixture
def umask():
    before = os.umask(0o077)
    yield
    os.umask(before)


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def originals(row):
    return files("public", row, f"media-{the_copy(row).pk}.mp4")


@pytest.mark.parametrize("proven", [True, False])
def test_a_video_is_published_in_a_default_storage_elsewhere(media_root, second, ann, clip, proven):  # noqa: F811
    row = stored(ann, clip)
    signed = call("cdn.describe", {"ref": f"video/{row.file_hash}", "allow_private_urls": True})["variants"][0]["url"]
    said = {"owner_id": str(ann.pk)} if proven else {}
    assert claim(row, "posts/post/1", **said) == {"added": 1, "removed": 0, "errors": []}
    row.refresh_from_db()
    assert tree(second) == (files("public", row, "clip.mp4") if proven else originals(row))
    assert files("public", row, "poster.webp")[0] in tree(media_root)
    shown = call("cdn.describe", {"ref": f"video/{row.file_hash}"})["variants"][0]["url"]
    assert shown.startswith("/second/video/") and (second / shown[len("/second/"):]).is_file()
    answer = APIClient().get(signed)  # a link signed before works until it expires
    assert answer.status_code == 200 and b"ftyp" in b"".join(answer.streaming_content)[:12]
    claim(row, "posts/post/1", new=False, **said)
    assert tree(second) == [] and not (second / "video" / row.file_hash).exists()
    assert tree(media_root) == files("private", row)


def test_the_default_storage_is_marked_before_a_file_is_there(media_root, second, ann, clip, monkeypatch):  # noqa: F811
    row = stored(ann, clip)

    def stopped(*_args):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(erasure, "_copy", stopped)
    assert claim(row, "posts/post/1", owner_id=str(ann.pk))["withheld"]
    assert (second / MARKER_NAME).is_file()


def test_a_link_signed_before_is_not_handed_to_the_web_server(media_root, second, ann, clip, settings):  # noqa: F811
    settings.STAPEL_CDN = {**getattr(settings, "STAPEL_CDN", {}), "SIGNED_MEDIA_ACCEL_PREFIX": "/_files/"}
    row = stored(ann, clip)
    signed = call("cdn.describe", {"ref": f"video/{row.file_hash}", "allow_private_urls": True})["variants"][0]["url"]
    assert APIClient().get(signed)["X-Accel-Redirect"].startswith("/_files/private/video/")
    claim(row, "posts/post/1", owner_id=str(ann.pk))
    answer = APIClient().get(signed)
    assert "X-Accel-Redirect" not in answer and b"".join(answer.streaming_content)


def test_an_erasure_beside_a_claim_ends_there_too(media_root, second, ann, clip):  # noqa: F811
    row = stored(ann, clip)
    claim(row, "posts/post/1")
    assert erasure.erase_account(ann.pk) is not None
    assert tree(second) == originals(row)
    claim(row, "posts/post/1", new=False)
    assert tree(second) == tree(media_root) == [] and not Video.objects.exists()


def test_a_bucket_shows_and_forgets(media_root, bucket, ann, clip):  # noqa: F811
    row = stored(ann, clip)
    signed = call("cdn.describe", {"ref": f"video/{row.file_hash}", "allow_private_urls": True})["variants"][0]["url"]
    assert "withheld" not in claim(row, "posts/post/1", owner_id=str(ann.pk))
    assert [n for n in bucket if "/" in n] == files("public", row, "clip.mp4")
    assert APIClient().get(signed).status_code == 200
    claim(row, "posts/post/1", new=False, owner_id=str(ann.pk))
    assert [n for n in bucket if "/" in n] == [] and tree(media_root) == files("private", row)


@pytest.mark.parametrize("elsewhere", [False, True])
def test_a_file_of_a_hosts_row_in_that_directory_stays(request, media_root, ann, clip, elsewhere):  # noqa: F811
    root = request.getfixturevalue("second") if elsewhere else media_root
    row = stored(ann, clip)
    claim(row, "posts/post/1", owner_id=str(ann.pk))
    name = f"video/{row.file_hash}/own.mp4"
    (root / name).write_bytes(b"of the host")
    (root / name).with_name("left.mp4").write_bytes(b"nobody's")
    Video.objects.create(file_hash="e" * 64, original=name, original_filename="own.mp4", file_extension=".mp4")
    claim(row, "posts/post/1", new=False, owner_id=str(ann.pk))
    assert [n for n in tree(root) if not n.startswith("private/")] == [name]


@pytest.mark.parametrize("where", ["second", "bucket"])
def test_a_failed_upload_leaves_nothing_there(where, request, media_root, clip, settings):  # noqa: F811
    request.getfixturevalue(where)
    settings.STAPEL_CDN = {**getattr(settings, "STAPEL_CDN", {}), "VIDEO_BEFORE_CLAIM": "public"}
    name = f"video/{Video.calculate_file_hash(ContentFile(clip))}/clip.mp4"
    video_storage.save(name, ContentFile(b"left"))
    video_place.forget_failed_upload(name.split("/")[1])
    assert not video_storage.exists(name)


@pytest.mark.parametrize("proven", [True, False])
def test_a_move_that_fails_is_withheld_and_logged(media_root, ann, clip, monkeypatch, caplog, proven):  # noqa: F811
    row, copy = stored(ann, clip), erasure._copy

    def full(storage, old, new):
        if new.startswith("video/"):
            raise OSError(28, "No space left on device")
        return copy(storage, old, new)

    monkeypatch.setattr(erasure, "_copy", full)
    said = {"owner_id": str(ann.pk)} if proven else {}
    assert claim(row, "posts/post/1", **said)["withheld"] == [f"video/{row.file_hash}"]
    assert "is not in its place yet" in caplog.text
    assert "withheld" not in claim(row, "chat/message/1")
    monkeypatch.undo()
    tasks.retry_unprocessed()
    assert "withheld" not in claim(row, "posts/post/2", **said)


@pytest.mark.parametrize("proven", [True, False])
def test_the_public_tree_has_the_permissions_of_the_settings(media_root, umask, ann, clip, settings, proven):  # noqa: F811
    settings.FILE_UPLOAD_DIRECTORY_PERMISSIONS, settings.FILE_UPLOAD_PERMISSIONS = 0o755, 0o644
    row = stored(ann, clip)
    claim(row, "posts/post/1", **({"owner_id": str(ann.pk)} if proven else {}))
    home = media_root / "video" / row.file_hash
    assert {mode(p) for p in (home, home.parent)} == {0o755}
    assert {p.suffix: mode(p) for p in home.iterdir()} == {".mp4": 0o644, ".webp": 0o644}


def test_the_private_tree_is_no_wider_than_the_settings_say(media_root, umask, ann, clip, settings):  # noqa: F811
    settings.FILE_UPLOAD_PERMISSIONS = 0o640
    row = stored(ann, clip)
    home = media_root / "private" / "video" / row.file_hash
    assert mode(home) == 0o700
    assert {mode(p) for p in home.iterdir()} == {0o640}


def test_a_storage_with_permissions_of_its_own_gets_a_file_of_its_own(media_root, default, umask, ann, clip):  # noqa: F811
    default(FILE_SYSTEM, file_permissions_mode=0o604, directory_permissions_mode=0o705)
    row = stored(ann, clip)
    before = mode(media_root / row.original.name)
    claim(row, "posts/post/1")
    row.refresh_from_db()
    shown = media_root / the_copy(row).original.name
    assert (mode(shown), mode(shown.parent)) == (0o604, 0o705)
    assert mode(media_root / row.original.name) == before == 0o644


def test_one_permission_is_one_file(media_root, ann, clip):  # noqa: F811
    row = stored(ann, clip)
    claim(row, "posts/post/1")
    row.refresh_from_db()
    assert os.path.samefile(media_root / row.original.name, media_root / the_copy(row).original.name)


def test_a_cleaned_file_has_the_permissions_too(media_root, umask, ann, clip, monkeypatch):  # noqa: F811
    from stapel_cdn import video_clean

    with monkeypatch.context() as patch:
        patch.setattr(video_clean, "available", lambda: False)
        row = stored(ann, clip)
    assert "withheld" not in claim(row, "posts/post/1", owner_id=str(ann.pk))
    row.refresh_from_db()
    assert row.location_stripped_at and mode(media_root / row.original.name) == 0o644


def test_another_volume_gets_a_whole_file(media_root, ann, clip, monkeypatch):  # noqa: F811
    row = stored(ann, clip)

    def no_links(*_args, **_kwargs):
        raise OSError(18, "Cross-device link")

    monkeypatch.setattr(os, "link", no_links)
    claim(row, "posts/post/1", owner_id=str(ann.pk))
    row.refresh_from_db()
    assert (media_root / row.original.name).stat().st_size == row.original_size
    assert tree(media_root) == files("public", row)
    assert cdn_storage.exists(row.original.name)
