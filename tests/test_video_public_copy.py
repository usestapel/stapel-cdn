"""What becomes public of a video that several people uploaded, or that was stored
with its metadata: only a cleaned file, and nothing that names another uploader."""
import os

import pytest

from stapel_cdn import erasure, tasks, video_clean, video_place
from stapel_cdn.models import Video
from stapel_cdn.tests.test_video_place import (  # noqa: F401 - fixtures
    ann, bob, claim, clip, copy_files, files, media_root, pytestmark, stored, tree,
)

REAL_VIDEOS = True  # conftest.py
ANN = "anna-petrova-passport.mp4"


def unclean(who, data, name, monkeypatch):
    """An upload to a host that had no ffmpeg then."""
    with monkeypatch.context() as patch:
        patch.setattr(video_clean, "available", lambda: False)
        row = stored(who, data, name)
    assert row.location_stripped_at is None
    return row


def broken(*_a, **_k):
    raise video_clean.VideoUnreadable("broken")


def public_files(root):
    return [f for f in tree(root) if f.startswith("video/")]


def assert_public_is_clean(root):
    for name in public_files(root):
        content = (root / name).read_bytes()
        assert b"HOLIDAY" not in content and b"+59.9386" not in content, name


@pytest.mark.parametrize("proven", [False, True])
def test_a_file_with_its_metadata_is_cleaned_before_it_is_shown(media_root, ann, clip, monkeypatch, proven):  # noqa: F811
    row = unclean(ann, clip, ANN, monkeypatch)
    before = (media_root / row.original.name).read_bytes()
    assert b"HOLIDAY" in before
    said = {"owner_id": str(ann.pk)} if proven else {}
    assert "withheld" not in claim(row, "listings/item/1", **said)
    shown = Video.objects.get(uploaded_by=ann if proven else None)
    assert [f.rsplit("/")[-1] for f in public_files(media_root) if f.endswith("mp4")] == [
        ANN if proven else f"media-{shown.pk}.mp4"
    ]
    assert_public_is_clean(media_root)
    row.refresh_from_db()
    if not proven:  # another's claim changes nothing of the person's own file
        assert (media_root / row.original.name).read_bytes() == before and row.location_stripped_at is None
    assert shown.location_stripped_at and shown.original_size == (media_root / shown.original.name).stat().st_size


@pytest.mark.parametrize("proven", [False, True])
def test_what_cannot_be_cleaned_now_is_withheld_and_shown_later(media_root, ann, clip, monkeypatch, proven):  # noqa: F811
    row = unclean(ann, clip, ANN, monkeypatch)
    said = {"owner_id": str(ann.pk)} if proven else {}
    with monkeypatch.context() as patch:
        patch.setattr(video_clean, "write_clean", broken)
        assert claim(row, "listings/item/1", **said)["withheld"] == [f"video/{row.file_hash}"]
        tasks.retry_unprocessed()
        assert Video.objects.count() == 1 and public_files(media_root) == []
    tasks.retry_unprocessed()
    assert len(public_files(media_root)) == 2
    assert_public_is_clean(media_root)


@pytest.mark.parametrize("claimed_first", [False, True])
def test_the_erasure_of_an_uploader_completes_and_publishes_nothing_unclean(
    media_root, ann, clip, monkeypatch, claimed_first,  # noqa: F811
):
    row = unclean(ann, clip, ANN, monkeypatch)
    with monkeypatch.context() as patch:
        patch.setattr(video_clean, "write_clean", broken)
        claim(row, "listings/item/1")
        assert erasure.erase_account(ann.pk)["objects_anonymized"] == 1
        left = Video.objects.get()
        assert left.uploaded_by is None and left.original_filename == f"media-{row.pk}.mp4"
        assert claim(left, "listings/item/2")["withheld"] == [f"video/{row.file_hash}"]
        tasks.retry_unprocessed()
        assert public_files(media_root) == []
    if claimed_first:
        assert "withheld" not in claim(left, "listings/item/3")
    else:
        tasks.retry_unprocessed()
    assert tree(media_root) == copy_files(left)
    assert_public_is_clean(media_root)


def test_in_a_transaction_of_the_caller_the_claim_waits_for_the_commit(media_root, ann, clip, monkeypatch):  # noqa: F811
    from django.db import transaction

    row = unclean(ann, clip, ANN, monkeypatch)
    with transaction.atomic():
        assert claim(row, "listings/item/1")["withheld"] == [f"video/{row.file_hash}"]
        assert public_files(media_root) == []
    assert public_files(media_root) == [f for f in copy_files(row) if f.startswith("video/")]


def test_a_video_stored_before_gets_a_cleaned_copy_and_keeps_its_file(media_root, ann, clip, monkeypatch):  # noqa: F811
    row = unclean(ann, clip, ANN, monkeypatch)
    claim(row, "listings/item/0", owner_id=str(ann.pk))
    Video.objects.update(claim_visibility=None, location_stripped_at=None)
    row.refresh_from_db()
    before = (media_root / row.original.name).read_bytes()
    assert "withheld" not in claim(row, "listings/item/1")
    assert (media_root / row.original.name).read_bytes() == before
    copy = Video.objects.get(uploaded_by=None)
    assert copy.location_stripped_at and video_place.place_of(copy) == "public"


def test_a_file_an_interrupted_copy_left_is_replaced(media_root, ann, clip, monkeypatch):  # noqa: F811
    row = unclean(ann, clip, ANN, monkeypatch)
    left = media_root / "private" / "video" / row.file_hash / "media.mp4"
    left.write_bytes(b"half")
    claim(row, "listings/item/1")
    assert tree(media_root) == sorted(files("private", row, ANN, "poster.webp") + copy_files(row))


@pytest.mark.parametrize("bob_too", [False, True])
def test_the_receipt_names_the_copy_when_nobody_else_uploaded_it(media_root, ann, bob, clip, bob_too):  # noqa: F811
    row = stored(ann, clip, ANN)
    if bob_too:
        stored(bob, clip, "bob.mp4")
    claim(row, "listings/item/1")
    left = {"ref": f"video/{row.file_hash}", "reason": "claim_without_proven_owner", "holders": ["listings/item"]}
    assert erasure.erase_account(ann.pk).get("not_deleted", []) == ([] if bob_too else [left])
    assert Video.objects.filter(uploaded_by=None).exists() and public_files(media_root)


def test_a_claim_after_an_erasure_holds_the_copy_that_is_there(media_root, ann, bob, clip):  # noqa: F811
    row = stored(ann, clip, ANN)
    claim(row, "listings/item/1")
    erasure.erase_account(ann.pk)
    stored(bob, clip, "bob.mp4")
    assert "withheld" not in claim(row, "listings/item/2")
    claim(row, "listings/item/1", new=False)
    assert public_files(media_root) == [f for f in copy_files(row) if f.startswith("video/")]
    claim(row, "listings/item/2", new=False)
    assert public_files(media_root) == []


@pytest.mark.parametrize("into_ann", [False, True])
def test_a_merge_of_two_uploaders_leaves_the_copy(media_root, ann, bob, clip, into_ann):  # noqa: F811
    from django.db import transaction

    from stapel_cdn.actions import _carry_media

    row = stored(ann, clip, ANN)
    stored(bob, clip, "bob.mp4")
    claim(row, "listings/item/1")
    claim(row, owner_id=str(ann.pk))
    shown = public_files(media_root)
    pair = (bob.pk, ann.pk) if into_ann else (ann.pk, bob.pk)
    with transaction.atomic():
        assert _carry_media(Video, *pair) == (0, 1)
    assert public_files(media_root) == shown and Video.objects.count() == 2
    assert len(tree(media_root)) == 4  # the survivor's own, private


def test_a_stopped_move_that_the_collector_finishes_leaves_no_poster(media_root, ann, clip, monkeypatch):  # noqa: F811
    from stapel_cdn import collection, video_place

    row = unclean(ann, clip, ANN, monkeypatch)
    with monkeypatch.context() as patch:
        patch.setattr(video_clean, "write_clean", broken)
        claim(row, "listings/item/1")
    with monkeypatch.context() as patch:
        patch.setattr(video_place, "_drop_old", broken)
        erasure.erase_account(ann.pk)
    assert any(f.startswith("private/") for f in tree(media_root))
    collection.collect_released()
    assert tree(media_root) == copy_files(row)


def test_two_links_of_one_file_are_two_files_to_delete(media_root, ann, clip):  # noqa: F811
    """A stopped move leaves such a link: a deletion must not take it for the file in use."""
    from stapel_cdn.stripping import same_file

    row = stored(ann, clip)
    link = f"{os.path.dirname(row.original.name)}/media-0.mp4"
    os.link(row.original.path, media_root / link)
    assert not same_file(row.original.storage, link, row.original.name)


@pytest.mark.parametrize("one,two,left", [
    ("held", "public", "public"), ("private", "public", "public"), ("held", "private", "private"),
])
def test_a_merge_keeps_what_shows_the_video(one, two, left):
    for mine, theirs in ((one, two), (two, one)):
        keeper = Video(refs=["a/b/1"], claim_visibility={"a/b/1": mine})
        video_place.merge(keeper, Video(refs=["a/b/1"], claim_visibility={"a/b/1": theirs}))
        assert keeper.claim_visibility == {"a/b/1": left}
