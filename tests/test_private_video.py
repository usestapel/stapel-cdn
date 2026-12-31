"""A video whose files are in the private tree: every URL of it is a signed link,
for those who may have one. A public video is as it was."""
import json
import os

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage, Storage, default_storage
from rest_framework.test import APIClient
from stapel_core.comm import call
from stapel_core.django.users.models import User

from stapel_cdn import renditions
from stapel_cdn.access import Viewer
from stapel_cdn.models import Video
from stapel_cdn.serializers import VideoSerializer
from stapel_cdn.storage import VideoStorage, cdn_storage, video_storage

pytestmark = pytest.mark.django_db
HASH = "a" * 64
DATA = b"video bytes"


class Pathless(Storage):
    """A default storage without local files, as an object store is."""

    def __init__(self):
        self.objects = {}

    def _save(self, name, content):
        self.objects[name] = content.read()
        return name

    def _open(self, name, mode="rb"):
        return ContentFile(self.objects[name], name=name)

    def exists(self, name):
        return name in self.objects

    def size(self, name):
        return len(self.objects[name])


@pytest.fixture(autouse=True)
def media_root(tmp_path, settings):
    settings.MEDIA_ROOT = str(tmp_path / "media")
    settings.MEDIA_URL = "/media/"
    return tmp_path / "media"


@pytest.fixture
def owner():
    return User.objects.create_user(username="owner", email="o@example.com", password="x")


@pytest.fixture
def stranger():
    return User.objects.create_user(username="other", email="s@example.com", password="x")


def video(root, user, tree="private/", variant=True):
    directory = f"{tree}video/{HASH}"
    for name in ("clip.mp4", "poster.webp", "480.mp4"):
        path = root / directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(DATA + name.encode())
    return Video.objects.create(
        file_hash=HASH, original=f"{directory}/clip.mp4", original_filename="clip.mp4",
        file_extension=".mp4", original_size=11, has_poster=True, is_processed=True,
        variant_480=f"{directory}/480.mp4" if variant else "", uploaded_by=user,
    )


def client(user):
    api = APIClient()
    if user is not None:
        api.force_authenticate(user=user)
    return api


def described(user):
    return client(user).post(
        "/cdn/api/v1/describe/", {"refs": [f"video/{HASH}"]}, format="json"
    ).json()["items"][f"video/{HASH}"]


def test_every_url_of_a_private_video_is_signed_and_opens(media_root, owner):
    row = video(media_root, owner)
    data = VideoSerializer(row, context={"cdn_viewer": Viewer(user=owner)}).data
    urls = {"clip.mp4": data["original_url"], "poster.webp": data["poster_url"],
            "480.mp4": data["variant_480p_url"]}
    assert "/media/private" not in json.dumps(data, default=str)
    types = {"clip.mp4": "video/mp4", "480.mp4": "video/mp4", "poster.webp": "image/webp"}
    for name, url in urls.items():
        response = APIClient().get(url, headers={"Range": "bytes=6-"})
        assert (response.status_code, response["Content-Type"]) == (206, types[name])
        assert b"".join(response.streaming_content) == b"bytes" + name.encode()


def test_only_who_may_have_the_bytes_gets_a_url(media_root, owner, stranger):
    row = video(media_root, owner)
    mine, theirs = described(owner), described(stranger)
    assert "/media/signed/" in mine["poster_url"] and "/media/signed/" in mine["variants"][0]["url"]
    assert (theirs["poster_url"], theirs["variants"]) == (None, [])
    assert theirs["meta_reason"] == "not_authorized"
    nobody = VideoSerializer(row).data
    assert [k for k, v in nobody.items() if k.endswith("_url") and v] == []
    vouched = call("cdn.describe", {"ref": f"video/{HASH}", "allow_private_urls": True})
    assert "/media/signed/" in vouched["poster_url"]


def test_a_public_video_has_the_urls_it_had(media_root, owner):
    data = VideoSerializer(video(media_root, owner, tree="")).data
    assert data["original_url"] == f"/media/video/{HASH}/clip.mp4"
    assert data["poster_url"] == f"/media/video/{HASH}/poster.webp"
    assert data["variant_480p_url"] == f"/media/video/{HASH}/480.mp4"


def test_the_public_opt_out_covers_the_poster(media_root, owner, settings):
    settings.STAPEL_CDN = {"PRIVATE_MEDIA_URLS": "public"}
    row = video(media_root, owner)
    assert row.poster_url == f"/media/private/video/{HASH}/poster.webp"
    assert row.original.url == f"/media/private/video/{HASH}/clip.mp4"


def test_a_poster_is_written_beside_the_original(media_root, owner):
    pyvips = pytest.importorskip("pyvips")
    from stapel_cdn.services import VideoProcessingService

    row = video(media_root, owner)
    os.unlink(media_root / f"private/video/{HASH}/poster.webp")
    VideoProcessingService._write_poster(row, pyvips.Image.black(64, 64, bands=3).pngsave_buffer())
    assert (media_root / f"private/video/{HASH}/poster.webp").is_file()
    assert not (media_root / "video").exists()
    assert row.poster_path == str(media_root / f"private/video/{HASH}/poster.webp")


@pytest.mark.parametrize("private_first", [True, False])
def test_the_last_row_takes_the_files_of_both_trees(media_root, owner, stranger, private_first):
    from stapel_cdn.erasure import finish_deletion

    rows = [video(media_root, owner), video(media_root, stranger, tree="")]
    first, last = rows if private_first else rows[::-1]
    finish_deletion(first)
    kept = "video" if private_first else "private/video"
    assert (media_root / kept / HASH / "clip.mp4").is_file()
    assert (media_root / kept / HASH / "poster.webp").is_file()
    finish_deletion(last)
    assert not (media_root / "video" / HASH).exists()
    assert not (media_root / "private/video" / HASH).exists()


def test_a_public_row_names_the_private_directory_only_when_it_is_there(media_root, owner):
    row = video(media_root, owner, tree="")
    assert renditions.derived_dirs(row) == [f"video/{HASH}"]


def test_the_hosts_default_storage_still_has_the_public_videos(settings, media_root):
    settings.STORAGES = {**settings.STORAGES, "default": {
        "BACKEND": "stapel_cdn.tests.test_private_video.Pathless"}}
    public, private = f"video/{HASH}/x.mp4", f"private/video/{HASH}/x.mp4"
    assert VideoStorage.holder(public) is default_storage
    for name in (public, private):
        video_storage.save(name, ContentFile(DATA))
        assert video_storage.open(name).read() == DATA
        assert (video_storage.exists(name), video_storage.size(name)) == (True, len(DATA))
    assert not (media_root / public).exists() and (media_root / private).is_file()
    assert video_storage.path(private) == str(media_root / private)
    with pytest.raises(NotImplementedError):
        video_storage.path(public)
    assert "/media/signed/" in video_storage.url(private)


def test_the_trees_of_a_private_video_when_the_default_storage_is_another(settings, media_root, owner):
    from stapel_cdn.storage_identity import MEDIA, Tree, _expected, _rows_in, tree_of

    settings.STORAGES = {**settings.STORAGES, "default": {
        "BACKEND": "stapel_cdn.tests.test_private_video.Pathless"}}
    row = video(media_root, owner)
    tree = tree_of(row.original.storage, row.original.name)
    assert (tree.key, tree.prefix) == (MEDIA, "private/")
    assert [t.label for t in _expected(row)] == ["media/private"]
    assert any(row in rows for rows in _rows_in(tree))
    assert not any(row in rows for rows in _rows_in(Tree("default", "", video_storage)))


def test_the_same_methods_as_django_declares():
    names = {n for n in vars(Storage) if not n.startswith("_")}
    assert names - set(vars(VideoStorage)) - {"is_name_available"} == set()
    assert isinstance(cdn_storage, FileSystemStorage)


def test_the_migration_is_state_only():
    from importlib import import_module

    module = import_module("stapel_cdn.migrations.0019_private_video_storage")
    (operation,) = module.Migration.operations
    assert operation.database_operations == []
    assert {o.name for o in operation.state_operations} == {
        f.name for f in Video._meta.fields if getattr(f, "storage", None) is video_storage
    }
