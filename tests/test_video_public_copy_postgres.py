"""Claims, an erasure and an upload of one video at once (Postgres only)."""
import threading

import pytest
from django.db import connection

from stapel_cdn import erasure, tasks, video_clean, video_place
from stapel_cdn.models import Video
from stapel_cdn.tests.test_collection_postgres import in_threads
from stapel_cdn.tests.test_video_place import ann, bob, claim, clip, media_root, tree, upload  # noqa: F401
from stapel_cdn.tests.test_video_public_copy import ANN, assert_public_is_clean, public_files, unclean

REAL_VIDEOS = True  # conftest.py
pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(connection.vendor != "postgresql", reason="row locks need Postgres"),
]


def test_two_claims_at_once_make_one_copy_of_an_uncleaned_file(media_root, ann, clip, monkeypatch):  # noqa: F811
    row = unclean(ann, clip, ANN, monkeypatch)
    both, real = threading.Barrier(2, timeout=30), video_clean.write_clean

    def together(*args):  # both have seen that there is no copy
        both.wait()
        real(*args)

    monkeypatch.setattr(video_clean, "write_clean", together)
    holders = ["listings/item/1", "listings/item/2"]
    # One may be told "withheld": the other is still moving the copy.
    assert len(in_threads(*[lambda h=h: claim(row, h) for h in holders])) == 2
    copy = Video.objects.get(uploaded_by=None)
    assert sorted(copy.refs) == holders and video_place.place_of(copy) == "public"
    assert len(public_files(media_root)) == 2 and len(tree(media_root)) == 4
    assert_public_is_clean(media_root)


@pytest.mark.parametrize("stored_unclean", [False, True])
def test_a_claim_an_erasure_and_an_upload_at_once(media_root, ann, bob, clip, monkeypatch, stored_unclean):  # noqa: F811
    for n in range(6):
        row = unclean(ann, clip, ANN, monkeypatch) if stored_unclean else Video.objects.get(
            pk=upload(ann, clip, ANN).json()["video"]["id"])
        claim(row, "chat/message/1")
        in_threads(
            lambda: claim(row, "listings/item/1"), lambda: erasure.erase_account(ann.pk),
            lambda: upload(bob, clip, "bob.mp4"), tasks.retry_unprocessed,
        )
        erasure.erase_account(ann.pk)
        tasks.retry_unprocessed()
        assert not Video.objects.filter(uploaded_by=ann).exists()
        holding = [v for v in Video.objects.all() if "listings/item/1" in v.refs]
        assert holding and video_place.is_shown(row.file_hash, "listings/item/1"), n
        assert all(f.rsplit("/")[-1].startswith(("media-", "poster")) for f in public_files(media_root))
        assert_public_is_clean(media_root)
        erasure.erase_file(f"video/{row.file_hash}")
        assert tree(media_root) == [] and not Video.objects.exists()


@pytest.mark.parametrize("act", ["claim", "erase"])
def test_who_waited_for_the_lock_sees_the_copy_made_meanwhile(media_root, ann, clip, act):  # noqa: F811
    import time

    from django.db import transaction

    row = Video.objects.get(pk=upload(ann, clip, ANN).json()["video"]["id"])
    made = threading.Event()

    def first():
        with transaction.atomic():
            claim(row, "listings/item/1")
            made.set()
            time.sleep(1)  # the other one waits for the row by now

    def second():
        assert made.wait(30)
        return claim(row, "listings/item/2") if act == "claim" else erasure.erase_account(ann.pk)

    in_threads(first, second)
    copy = Video.objects.get(uploaded_by=None)
    assert sorted(copy.refs) == ["listings/item/1", "listings/item/2"][:2 if act == "claim" else 1]
    assert video_place.place_of(copy) == "public" and Video.objects.count() == (2 if act == "claim" else 1)
