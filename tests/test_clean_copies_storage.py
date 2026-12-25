"""Clean copies of marked renditions are in the protected tree, whatever tree the
original is in; that tree may be a volume of its own."""
import os
from io import BytesIO, StringIO
from unittest.mock import patch

import pytest
from django.core.files.base import ContentFile
from django.core.management import call_command
from PIL import Image as PILImage

from stapel_cdn import storage_identity as identity
from stapel_cdn.collection import collect_released
from stapel_cdn.models import Image, PendingErasure, StorageIdentity
from stapel_cdn.services import ImageProcessingService
from stapel_cdn.tests.test_collection import files_under, user
from stapel_cdn.tests.test_marks import ask, commit, receipts  # noqa: F401
from stapel_cdn.tests.test_protected_media import conf, mark_png  # noqa: F401

pytest.importorskip("pyvips")
pytestmark = pytest.mark.django_db


def upload(colour, owner):
    import hashlib

    out = BytesIO()
    PILImage.new("RGB", (1200, 900), colour).save(out, "JPEG")
    data = out.getvalue()
    with patch("stapel_cdn.tasks.process_image_async"):
        row = Image.objects.create(
            type="product", site_key="acme", file_hash=hashlib.sha256(data).hexdigest(),
            original=ContentFile(data, name="p.jpg"), original_filename="p.jpg",
            file_extension=".jpg", original_size=len(data), original_width=1200,
            original_height=900, uploaded_by=owner,
        )
    ImageProcessingService.process_image(row)
    return row


def forget_markers(root):
    """As the files are when this version starts for the first time."""
    StorageIdentity.objects.all().delete()
    for tree in ("", "protected", "private"):
        if os.path.exists(root / tree / identity.MARKER_NAME):
            os.unlink(root / tree / identity.MARKER_NAME)


def regenerate(*args):
    call_command("regenerate_media", *args, stdout=StringIO(), stderr=StringIO())


def clean(root, row):
    return [f for f in files_under(root) if f.startswith(f"protected/product/{row.file_hash}/clean/")]


@pytest.fixture
def plain(conf, tmp_path):  # noqa: F811
    """Two images from before a watermark was configured."""
    cdn = conf.STAPEL_CDN
    conf.STAPEL_CDN = {**cdn, "WATERMARKS": {}}
    owners = [user("first"), user("second")]
    rows = [upload(colour, owner) for colour, owner in zip(("red", "blue"), owners)]
    conf.STAPEL_CDN = cdn
    return tmp_path / "media", rows, owners


@pytest.fixture
def marked(plain):
    """And rendered again after it was."""
    root, rows, owners = plain
    regenerate()
    for row in rows:
        row.refresh_from_db()
        assert not row.original.name.startswith("protected/") and clean(root, row)
    return plain


class Protected:
    def __init__(self, root):
        self.here, self.away = root / "protected", root.parent / "protected-volume"

    def unmount(self):
        os.rename(self.here, self.away)

    def mount(self):
        os.rename(self.away, self.here)


@pytest.mark.parametrize("first_start", [True, False])
def test_an_erasure_waits_for_the_tree_of_the_clean_copies(marked, commit, receipts, first_start):  # noqa: F811
    root, (row, other), (owner, _) = marked
    if first_start:
        forget_markers(root)
    volume = Protected(root)
    volume.unmount()
    assert identity.states()["media/protected"] == ("unpinned" if first_start else "mismatch")
    commit(ask, owner)
    commit(collect_released)
    assert Image.objects.filter(pk=row.pk).exists() and receipts() == []
    volume.mount()
    commit(collect_released)
    commit(collect_released)
    assert not Image.objects.filter(pk=row.pk).exists() and len(receipts()) == 1
    assert not PendingErasure.objects.exists()
    assert not [f for f in files_under(root) if row.file_hash in f]
    assert clean(root, other) and os.path.exists(other.original.path)


def test_clean_copies_alone_mark_the_tree(marked):
    root, _rows, _owners = marked
    forget_markers(root)
    assert identity.states()["media/protected"] == "verified"
    assert (root / "protected" / identity.MARKER_NAME).exists()


def test_an_interrupted_rendering_leaves_a_marked_tree(plain, commit, receipts):  # noqa: F811
    """The copies are written and the row does not say so yet."""
    root, (row, _), (owner, _) = plain
    with patch.object(ImageProcessingService, "_merge_variants_meta", side_effect=OSError):
        with pytest.raises(OSError):
            ImageProcessingService.generate_previews_only(row)
    row.refresh_from_db()
    assert clean(root, row) and "watermarked" not in str(row.variants_meta)
    volume = Protected(root)
    volume.unmount()
    commit(ask, owner)
    assert Image.objects.filter(pk=row.pk).exists() and receipts() == []
    volume.mount()
    commit(collect_released)
    assert len(receipts()) == 1 and not clean(root, row)


def test_the_only_row_that_records_them_stays(marked, commit, receipts):  # noqa: F811
    """A second row over the same bytes, rendered without the mark."""
    root, (row, _), (owner, _) = marked
    forget_markers(root)
    twin = Image.objects.create(
        type=row.type, file_hash=row.file_hash, original=row.original.name, original_filename="p.jpg",
        file_extension=".jpg", original_size=row.original_size, is_processed=True,
        uploaded_by=user("third"),
    )
    volume = Protected(root)
    volume.unmount()
    commit(ask, owner)
    assert Image.objects.filter(pk=row.pk).exists() and receipts() == []
    volume.mount()
    commit(collect_released)
    assert len(receipts()) == 1 and Image.objects.filter(pk=twin.pk).exists()


@pytest.mark.parametrize("keep", [True, False])
def test_on_one_volume_nothing_waits(marked, commit, receipts, conf, keep):  # noqa: F811
    root, rows, owners = marked
    if keep:
        forget_markers(root)
    else:  # rendered by this version without clean copies
        conf.STAPEL_CDN = {**conf.STAPEL_CDN, "WATERMARK_KEEP_CLEAN": False}
        regenerate()
        assert not clean(root, rows[0])
    for number, owner in enumerate(owners, 1):
        commit(ask, owner)
        assert len(receipts()) == number
    assert files_under(root) == []


@pytest.mark.parametrize("first_start", [True, False])
def test_without_a_watermark_nothing_is_asked_of_the_protected_tree(
    plain, commit, receipts, first_start,  # noqa: F811
):
    root, _rows, (owner, _) = plain
    if first_start:
        forget_markers(root)
    commit(ask, owner)
    assert len(receipts()) == 1 and not (root / "protected").exists()
    assert identity.states() == {"media": "verified", "media/protected": "empty", "media/private": "empty"}


def test_a_poster_beside_a_storage_of_its_own(served_videos, commit, receipts):  # noqa: F811
    """The original is in the default storage, its poster under MEDIA_ROOT."""
    root, row, owner = served_videos
    away = root.parent / "media-volume"
    os.rename(root, away)
    commit(ask, owner)
    assert type(row).objects.filter(pk=row.pk).exists() and receipts() == []
    os.rename(away, root)
    commit(collect_released)
    assert len(receipts()) == 1 and files_under(root) == []


@pytest.fixture
def served_videos(settings, tmp_path):
    from django.core.files.storage import FileSystemStorage

    from stapel_cdn.models import Video
    from stapel_cdn.services import VideoProcessingService

    settings.MEDIA_ROOT = str(tmp_path / "media")
    storage = FileSystemStorage(location=str(tmp_path / "videos"))
    with patch.object(Video._meta.get_field("original"), "storage", storage):
        owner = user("filmer")
        with patch("stapel_cdn.tasks.process_video_async", create=True):
            row = Video.objects.create(
                file_hash="a" * 64, original=ContentFile(b"x", name="c.mp4"), original_filename="c.mp4",
                file_extension=".mp4", original_size=1, uploaded_by=owner,
            )
        frame = BytesIO()
        PILImage.new("RGB", (320, 240), "red").save(frame, "PNG")
        VideoProcessingService._write_poster(row, frame.getvalue())
        row.save()
        assert row.has_poster and files_under(tmp_path / "media")
        forget_markers(tmp_path / "media")
        yield tmp_path / "media", row, owner
