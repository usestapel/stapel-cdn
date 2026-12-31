"""Before a file of a video is deleted, the one that stays is read back: on every path."""
import pytest

from stapel_cdn import erasure, tasks, video_place
from stapel_cdn.collection import collect_released
from stapel_cdn.gdpr import StorageNotVerified
from stapel_cdn.models import Video
from stapel_cdn.renditions import POSTER_FILENAME
from stapel_cdn.storage_identity import MARKER_NAME, _reported

from .test_video_place import (  # noqa: F401 - fixtures
    ann, bob, claim, clip, files, media_root, pytestmark, stored, tree, upload,
)
from .test_video_storages import Bucket, bucket, default, second  # noqa: F401 - fixtures

REAL_VIDEOS = True  # conftest.py


def stopped_move(row, who, monkeypatch):
    """The state after a move whose old files are still there."""
    with monkeypatch.context() as patch:
        patch.setattr(video_place, "_drop_old", lambda *_a: (_ for _ in ()).throw(OSError("stopped")))
        claim(row, "posts/post/1", owner_id=str(who.pk))
    row.refresh_from_db()
    assert row.old_name.startswith("private/") and row.original.name.startswith("video/")


def spoil(path, how):
    path.unlink() if how == "gone" else path.write_bytes(path.read_bytes()[:100])


@pytest.fixture(params=["gone", "cut"])
def how(request):
    return request.param


def unlinked(root, name):
    """The two names are one file by hard link: give the public one bytes of its own."""
    path = root / name
    data = path.read_bytes()
    path.unlink()
    path.write_bytes(data)
    return path


def test_the_old_file_waits_for_a_whole_new_one(media_root, ann, clip, monkeypatch, how, caplog):  # noqa: F811
    row = stored(ann, clip)
    stopped_move(row, ann, monkeypatch)
    public = unlinked(media_root, row.original.name)
    whole = public.read_bytes()
    spoil(public, how)
    for _again in range(3):
        tasks.retry_unprocessed()
        collect_released()
        assert (media_root / row.old_name).read_bytes() == whole
        assert Video.objects.get(pk=row.pk).old_name == row.old_name
    assert caplog.text.count("is not whole under its name") == 1
    public.write_bytes(whole)
    tasks.retry_unprocessed()
    assert tree(media_root) == files("public", row)
    assert Video.objects.get(pk=row.pk).old_name is None


def test_the_same_in_a_bucket(media_root, bucket, ann, clip, monkeypatch, how):  # noqa: F811
    row = stored(ann, clip)
    stopped_move(row, ann, monkeypatch)
    whole = Bucket.objects.pop(row.original.name)
    if how == "cut":
        Bucket.objects[row.original.name] = whole[:100]
    tasks.retry_unprocessed()
    assert (media_root / row.old_name).read_bytes() == whole
    Bucket.objects[row.original.name] = whole
    tasks.retry_unprocessed()
    assert not (media_root / row.old_name).exists()


def test_what_is_left_of_a_move_waits_too(media_root, ann, clip, how):  # noqa: F811
    row = stored(ann, clip)
    claim(row, "posts/post/1", owner_id=str(ann.pk))
    row.refresh_from_db()
    left = media_root / "private" / row.original.name
    left.parent.mkdir(parents=True, exist_ok=True)
    left.write_bytes((media_root / row.original.name).read_bytes())
    public, whole = media_root / row.original.name, left.read_bytes()
    spoil(public, how)
    with pytest.raises(StorageNotVerified):
        video_place.remove_rowless_trees(row.file_hash, [row])
    assert left.read_bytes() == whole
    video_place.forget_failed_upload(row.file_hash)
    assert left.read_bytes() == whole
    left.with_name(POSTER_FILENAME).write_bytes(b"poster")
    public.write_bytes(whole)
    video_place.forget_failed_upload(row.file_hash)
    assert not left.parent.exists() and public.exists()


def test_a_failed_upload_beside_a_private_one_waits(media_root, ann, clip, how):  # noqa: F811
    row = stored(ann, clip)
    own = media_root / row.original.name
    other = own.with_name("another.mp4")
    other.write_bytes(own.read_bytes())
    whole = own.read_bytes()
    spoil(own, how)
    video_place.forget_failed_upload(row.file_hash)
    assert other.read_bytes() == whole
    own.write_bytes(whole)
    video_place.forget_failed_upload(row.file_hash)
    assert not other.exists() and own.exists()


def test_a_renaming_waits_too(media_root, ann, clip, monkeypatch, how):  # noqa: F811
    """After the user row is deleted the file gets a name of ours."""
    row = stored(ann, clip)
    old = media_root / row.original.name
    whole = old.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(erasure, "_drop_old_name", lambda _row: (_ for _ in ()).throw(OSError("stopped")))
        ann.delete()
    row.refresh_from_db()
    new = unlinked(media_root, row.original.name)
    assert new != old and row.old_name
    spoil(new, how)
    assert not erasure.make_nameless(row) and old.read_bytes() == whole
    new.write_bytes(whole)
    assert erasure.make_nameless(row) and not old.exists()


def test_a_merged_row_waits_for_the_one_that_stays(media_root, ann, bob, clip, how):  # noqa: F811
    keeper, folded = stored(ann, clip), stored(bob, clip, "bob.mp4")
    own, theirs = media_root / keeper.original.name, media_root / folded.original.name
    whole = own.read_bytes()
    spoil(own, how)
    erasure.drop_folded(folded)
    assert theirs.read_bytes() == whole


@pytest.mark.parametrize("beside", [False, True])
def test_an_erasure_deletes_the_file_of_the_person_all_the_same(media_root, ann, bob, clip, monkeypatch, beside):  # noqa: F811
    row = stored(ann, clip)
    if beside:  # another person's file is lost: no reason to keep this one
        other = stored(bob, clip, "bob.mp4")
        (media_root / other.original.name).unlink()
    stopped_move(row, ann, monkeypatch)
    unlinked(media_root, row.original.name).unlink()
    claim(row, "posts/post/1", new=False, owner_id=str(ann.pk))
    assert (media_root / row.old_name).exists()
    assert erasure.erase_account(ann.pk)["objects_removed"] == 1
    assert not (media_root / row.old_name).exists()
    assert not Video.objects.filter(uploaded_by=ann).exists()


def test_a_file_a_host_replaced_is_no_reason_to_wait(media_root, ann, clip, monkeypatch):  # noqa: F811
    row = stored(ann, clip)
    Video.objects.filter(pk=row.pk).update(original_size=1)
    claim(row, "posts/post/1", owner_id=str(ann.pk))
    assert tree(media_root) == files("public", row)


def test_nothing_is_reported_twice_within_the_hour(caplog):
    from stapel_cdn.storage_identity import EMPTY, report_not_moved

    _reported.clear()
    row = Video(pk=987654)
    for _again in range(5):
        report_not_moved(row, f"default storage: {EMPTY}")
    assert caplog.text.count("the move of video 987654 is held (default storage: empty)") == 1
    assert "--all-trees-mounted" in caplog.text


@pytest.mark.parametrize("proven", [True, False])
def test_nothing_is_written_for_a_storage_that_is_not_proven(media_root, second, ann, clip, proven):  # noqa: F811
    """Not even the clean twin of a file that was stored with its metadata."""
    row = stored(ann, clip)
    Video.objects.filter(pk=row.pk).update(location_stripped_at=None)
    (second / MARKER_NAME).unlink()
    before = {p: p.stat().st_mtime_ns for p in media_root.rglob("*") if p.is_file()}
    said = {"owner_id": str(ann.pk)} if proven else {}
    assert claim(row, "posts/post/1", **said)["withheld"] == [f"video/{row.file_hash}"]
    tasks.retry_unprocessed()
    assert {p: p.stat().st_mtime_ns for p in media_root.rglob("*") if p.is_file()} == before
    assert tree(second) == [] and Video.objects.count() == 1
