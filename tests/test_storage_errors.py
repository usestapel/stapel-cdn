"""An error of the file system is not an answer that a file is not there: nothing is
deleted, renamed or called done on it."""
import errno
import os

import pytest

from stapel_cdn import erasure, renditions, video_place
from stapel_cdn.models import File, Image, Video
from stapel_cdn.tests.test_collection import store, user
from stapel_cdn.tests.test_video_place import (  # noqa: F401 - fixtures
    ann, claim, clip, media_root, pytestmark, stored,
)

REAL_VIDEOS = True  # conftest.py


@pytest.fixture
def broken(monkeypatch):
    """``broken(path)``: ``lstat`` of that path fails with EIO until it is taken back."""
    real, bad = os.lstat, set()

    def lstat(path, *args, **kwargs):
        if isinstance(path, (str, os.PathLike)) and os.fspath(path) in bad:
            raise OSError(errno.EIO, "I/O error", os.fspath(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", lstat)
    return bad


@pytest.mark.parametrize("which", ["variant", "poster"])
def test_a_move_leaves_nothing_behind_to_be_deleted(media_root, ann, clip, broken, which):  # noqa: F811
    row = stored(ann, clip)
    home = os.path.dirname(row.original.name)
    name = f"{home}/480.mp4" if which == "variant" else f"{home}/poster.webp"
    path = os.path.join(media_root, name)
    if which == "variant":
        with open(path, "wb") as out:
            out.write(b"480")
        Video.objects.filter(pk=row.pk).update(variant_480=name)
    broken.add(path)
    claim(row, "listings/item/1", owner_id=str(ann.pk))
    assert os.path.isfile(path)
    broken.clear()
    assert video_place.settle(row.pk)
    row.refresh_from_db()
    assert video_place.place_of(row) == "public"
    there = f"{os.path.dirname(row.original.name)}/{os.path.basename(name)}"
    assert os.path.isfile(os.path.join(media_root, there)) and not os.path.exists(path)
    if which == "variant":
        assert row.variant_480.name == there


def test_a_name_is_not_called_erased(media_root, broken):  # noqa: F811
    row = store(owner=None, name="person.pdf", refs=["docs/page/1"])
    File.objects.filter(pk=row.pk).update(original_filename="person.pdf")
    row.refresh_from_db()
    path = row.original.path
    broken.add(path)
    with pytest.raises(Exception):  # noqa: B017 - MediaErasureIncomplete, in its own module
        erasure.make_nameless(row)
    row.refresh_from_db()
    assert row.original.path == path and not erasure.is_nameless(row)
    broken.clear()
    assert erasure.make_nameless(row)
    row.refresh_from_db()
    assert os.path.isfile(row.original.path) and not os.path.exists(path)


def test_an_unmarked_copy_is_not_called_deleted(media_root, broken):  # noqa: F811
    from stapel_cdn.protected import clean_rel_path, protected_rel_dir

    row = store("avatar", owner=user(), name="a.png")
    clean = os.path.join(media_root, clean_rel_path(row, "400w.webp"))
    os.makedirs(os.path.dirname(clean))
    open(clean, "wb").close()
    broken.add(renditions.absolute(protected_rel_dir(row)))
    with pytest.raises(renditions.RenditionRemovalFailed):
        renditions.remove_derived(row)
    broken.clear()
    renditions.remove_derived(row)
    assert not os.path.exists(clean) and Image.objects.count() == 1
