"""Video rows without an uploader: those a host made and those a deleted user row left
are kept as they are; the public copy this library makes is known by its mark."""
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from stapel_core.comm import call

from stapel_cdn import erasure, tasks, video_clean, video_place
from stapel_cdn.collection import collect_released
from stapel_cdn.models import Video
from stapel_cdn.storage_identity import mark_video_trees
from stapel_cdn.tests.test_video_place import (  # noqa: F401 - fixtures
    ann, bob, claim, clip, media_root, old_public, pytestmark, stored, tree, user,
)
from stapel_cdn.tests.test_video_public_copy import assert_public_is_clean, public_files, unclean

REAL_VIDEOS = True  # conftest.py
KINDS = ["host", "host, stored before", "deleted user", "two deleted users"]


def copies(row):
    return Video.objects.filter(file_hash=row.file_hash, public_copy_since__isnull=False)


def made(kind, clip, name="promo.mp4"):  # noqa: F811
    """The rows of one kind over the bytes ``clip``, none of them ours."""
    if kind.startswith("host"):
        row = Video(original=SimpleUploadedFile(name, clip))
        row.save()
        if kind != "host":
            Video.objects.filter(pk=row.pk).update(claim_visibility=None)
        return [row.pk]
    people = [user(f"gone{n}") for n in range(2 if kind.startswith("two") else 1)]
    rows = [stored(who, clip, f"{who.username}.mp4").pk for who in people]
    for who in people:
        who.delete()
    return rows


def state(root, pks):
    rows = Video.objects.filter(pk__in=pks).order_by("pk")
    return [(r.original.name, r.original_filename, r.uploaded_by_id, r.old_name, r.public_copy_since,
             (root / r.original.name).read_bytes()) for r in rows]


@pytest.mark.parametrize("before", ["public", "private"])
@pytest.mark.parametrize("kind", KINDS)
def test_nothing_that_happens_to_the_bytes_changes_such_a_row(media_root, settings, ann, bob, clip, kind, before):  # noqa: F811
    settings.STAPEL_CDN = {**getattr(settings, "STAPEL_CDN", {}), "VIDEO_BEFORE_CLAIM": before}
    pks = made(kind, clip)
    mark_video_trees()  # as any video uploaded over HTTP does
    first, row = state(media_root, pks), Video.objects.get(pk=pks[0])
    assert len(first) == len(pks) and all(s[0].startswith("private/") == (before == "private") for s in first)

    def look(shown):
        assert state(media_root, pks) == first
        assert copies(row).count() == (1 if shown and before == "private" else 0)
        if shown:
            assert call("cdn.describe", {"ref": f"video/{row.file_hash}"}).get("visibility") in ("public", None)
            assert public_files(media_root)

    for _again in range(2):
        assert "withheld" not in claim(row, "listings/item/1")
        look(True)
        claim(row, "chat/message/1")
        claim(row, "listings/item/1", new=False)
        assert state(media_root, pks) == first
        claim(row, "chat/message/1", new=False)
        collect_released()
        tasks.retry_unprocessed()
        look(False)
    stored(ann, clip, "ann.mp4")
    claim(row, "listings/item/2")
    erasure.erase_account(ann.pk)
    stored(bob, clip, "bob.mp4")
    bob.delete()
    assert state(media_root, pks) == first
    claim(row, "listings/item/2", new=False)
    look(False)


def test_the_file_of_a_host_stored_before_serves_its_public_claims(media_root, ann, clip):  # noqa: F811
    row = old_public(media_root, None, "a" * 64)
    claim(row, "listings/item/1")
    assert not copies(row).exists() and video_place.is_shown(row.file_hash, "listings/item/1")
    tasks.retry_unprocessed()
    claim(row, "listings/item/1", new=False)
    row.refresh_from_db()
    assert row.original.name == f"video/{'a' * 64}/clip.mp4" and (media_root / row.original.name).exists()


@pytest.mark.parametrize("proven", [False, True])
@pytest.mark.parametrize("host_too", [False, True])
def test_uploaders_are_deleted_one_after_the_other(media_root, ann, bob, clip, proven, host_too):  # noqa: F811
    pks = made("host", clip) if host_too else []
    rows = [stored(who, clip, f"{who.username}.mp4") for who in (ann, bob)]
    claim(rows[0], "listings/item/1", **({"owner_id": str(ann.pk)} if proven else {}))
    places = [video_place.place_of(Video.objects.get(pk=r.pk)) for r in rows]
    ann.delete()
    bob.delete()
    left = [Video.objects.get(pk=r.pk) for r in rows]
    assert [r.uploaded_by_id or r.public_copy_since for r in left] == [None, None]
    assert [r.original_filename for r in left] == [f"media-{r.pk}.mp4" for r in left]
    assert [video_place.place_of(r) for r in left] == places
    assert copies(rows[0]).count() == (0 if proven else 1)
    shown = public_files(media_root)
    claim(rows[0], "listings/item/1")
    assert public_files(media_root) == shown and shown
    claim(rows[0], "listings/item/1", new=False)
    assert Video.objects.count() == 2 + len(pks) and not copies(rows[0]).exists()
    assert all((media_root / r.original.name).exists() for r in Video.objects.all())


def test_a_proven_claim_that_waited_is_shown_from_a_copy_when_the_user_is_gone(media_root, ann, clip, monkeypatch):  # noqa: F811
    row = unclean(ann, clip, "ann.mp4", monkeypatch)

    def broken(*_a):
        raise video_clean.VideoUnreadable("broken")

    with monkeypatch.context() as patch:
        patch.setattr(video_clean, "write_clean", broken)
        assert claim(row, "listings/item/1", owner_id=str(ann.pk))["withheld"]
        ann.delete()
    tasks.retry_unprocessed()
    assert copies(row).get().refs == ["listings/item/1"]
    assert_public_is_clean(media_root)
    assert video_place.is_shown(row.file_hash, "listings/item/1")
    claim(row, "listings/item/1", new=False)
    assert public_files(media_root) == [] and Video.objects.get().pk == row.pk


def test_the_database_allows_one_marked_copy(ann, clip):  # noqa: F811
    row = stored(ann, clip)
    claim(row, "listings/item/1")
    copy = copies(row).get()
    with pytest.raises(IntegrityError), transaction.atomic():
        Video.objects.create(file_hash=row.file_hash, original=copy.original.name, original_size=1,
                             public_copy_since=copy.public_copy_since)


@pytest.mark.parametrize("proven", [False, True])
def test_a_copy_makes_no_file_shared(ann, bob, clip, proven):  # noqa: F811
    row = stored(ann, clip)
    claim(row, "listings/item/1", **({"owner_id": str(ann.pk)} if proven else {}))
    asked = {"refs": [f"video/{row.file_hash}"], "owner_id": str(bob.pk)}
    item = call("cdn.ownership", asked)["items"][0]
    assert (item["shared"], item["owned"], item["owner_id"]) == (False, False, str(ann.pk))
    erasure.erase_account(ann.pk)
    items = call("cdn.ownership", asked)["items"]
    assert not items[0]["shared"]
    if not proven:  # the copy is older than this upload
        third = user("cat")
        stored(third, clip, "cat.mp4")
        assert call("cdn.ownership", asked)["items"][0]["owner_id"] == str(third.pk)


def test_the_public_file_of_a_host_is_shared(media_root, bob):  # noqa: F811
    old_public(media_root, None, "a" * 64)
    asked = {"refs": [f"video/{'a' * 64}"], "owner_id": str(bob.pk)}
    assert call("cdn.ownership", asked)["items"][0]["shared"] is True


class TestAnotherOriginal:
    """The stored file is replaced on a row whose file had been cleaned."""

    def replace(self, row, clip, how):  # noqa: F811
        row = Video.objects.get(pk=row.pk)
        assert row.location_stripped_at
        new = SimpleUploadedFile("new.mp4", clip)
        if how == "save":
            row.original = new
            row.save()
        elif how == "update_fields":
            row.original = new
            row.save(update_fields=["original"])
        else:
            row.original.save({"same name": "clip.mp4"}.get(how, "new.mp4"), new)
        return Video.objects.get(pk=row.pk)

    @pytest.mark.parametrize("how", ["save", "update_fields", "field", "same name"])
    @pytest.mark.parametrize("cleans", [False, True])
    def test_it_is_cleaned_before_it_is_public(self, media_root, ann, clip, monkeypatch, how, cleans):  # noqa: F811
        row = stored(ann, clip)
        claim(row, "listings/item/1", owner_id=str(ann.pk))
        if not cleans:
            def broken(*_a):
                raise video_clean.VideoUnreadable("broken")

            monkeypatch.setattr(video_clean, "write_clean", broken)
        now = self.replace(row, clip, how)
        assert_public_is_clean(media_root)
        assert bool(now.location_stripped_at) == cleans
        assert video_place.place_of(now) == ("public" if cleans else "private")
        monkeypatch.undo()
        tasks.retry_unprocessed()
        now.refresh_from_db()
        assert now.location_stripped_at and video_place.place_of(now) == "public"
        assert_public_is_clean(media_root)

    def test_a_private_one_loses_the_mark(self, media_root, ann, clip):  # noqa: F811
        now = self.replace(stored(ann, clip), clip, "save")
        assert now.location_stripped_at is None and now.original.name.startswith("private/")
        claim(now, "listings/item/1")
        assert public_files(media_root)
        assert_public_is_clean(media_root)

    def test_the_same_instance_can_be_saved_again(self, media_root, ann, clip):  # noqa: F811
        row = stored(ann, clip)
        claim(row, "listings/item/1", owner_id=str(ann.pk))
        row = Video.objects.get(pk=row.pk)
        row.original = SimpleUploadedFile("new.mp4", clip)
        row.save()
        row.save()
        now = Video.objects.get(pk=row.pk)
        assert now.original.name == f"video/{row.file_hash}/new.mp4" and (media_root / now.original.name).exists()
        assert now.location_stripped_at

    def test_a_name_put_into_the_row(self, media_root, ann, clip):  # noqa: F811
        row = stored(ann, clip)
        name = f"private/video/{row.file_hash}/by-hand.mp4"
        (media_root / name).write_bytes(clip)
        row.original = name
        row.save()
        assert Video.objects.get().location_stripped_at is None

    def test_another_field_keeps_it(self, ann, clip):  # noqa: F811
        row = stored(ann, clip)
        row.duration = 5
        row.save()
        assert Video.objects.get().location_stripped_at == row.location_stripped_at is not None


def test_a_describe_prefers_the_clean_copy_to_an_oldest_file_with_its_metadata(media_root, ann, bob, clip, monkeypatch):  # noqa: F811
    row = unclean(ann, clip, "ann.mp4", monkeypatch)
    claim(row, "listings/item/1")
    copy = copies(row).get()
    ask = {"ref": f"video/{row.file_hash}", "allow_private_urls": True}
    for who in ({}, {"owner_id": str(bob.pk)}, {"viewer_id": str(bob.pk)}):
        assert [v["url"] for v in call("cdn.describe", {**ask, **who})["variants"]] == [copy.original.url]
    own = call("cdn.describe", {**ask, "owner_id": str(ann.pk)})
    assert "/media/signed/" in own["variants"][0]["url"]
