"""Where a video is stored, who decides about it, and that nothing of it is left
in the tree it is not in."""
import json
import os
import shutil
import subprocess

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APIClient
from stapel_core.comm import call
from stapel_core.django.users.models import User

from stapel_cdn import erasure, leftovers, tasks, video_clean, video_place
from stapel_cdn.models import Video

REAL_VIDEOS = True  # conftest.py
pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed"),
]


@pytest.fixture(autouse=True)
def media_root(tmp_path, settings):
    settings.MEDIA_ROOT = str(tmp_path / "media")
    settings.MEDIA_URL = "/media/"
    return tmp_path / "media"


@pytest.fixture(scope="session")
def clip(tmp_path_factory):
    path = tmp_path_factory.mktemp("clip") / "clip.mp4"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=d=2:s=64x48:r=5",
        "-f", "lavfi", "-i", "sine=d=2", "-metadata", "location=+59.9386+030.3141/",
        "-metadata", "title=HOLIDAY", "-pix_fmt", "yuv420p", "-shortest", str(path),
    ], check=True)
    return path.read_bytes()


def user(name):
    return User.objects.create_user(username=name, email=f"{name}@example.com", password="x")


@pytest.fixture
def ann():
    return user("ann")


@pytest.fixture
def bob():
    return user("bob")


def upload(who, data, name="clip.mp4"):
    api = APIClient()
    api.force_authenticate(user=who)
    return api.post(
        "/cdn/api/v1/upload/video/", {"file": SimpleUploadedFile(name, data, "video/mp4")},
        format="multipart",
    )


def stored(who, data, name="clip.mp4"):
    response = upload(who, data, name)
    assert response.status_code == 201, response.content
    return Video.objects.get(pk=response.json()["video"]["id"])


def claim(row, holder="chat/message/1", *, new=True, **said):
    service, entity, pk = holder.split("/")
    ref = [f"video/{row.file_hash}"]
    return call("cdn.refs_sync", {
        "service": service, "entity_type": entity, "entity_id": pk,
        "old_hashes": [] if new else ref, "new_hashes": ref if new else [], **said,
    })


def tree(root):
    return sorted(
        os.path.relpath(os.path.join(d, f), root).replace(os.sep, "/")
        for d, _dirs, files in os.walk(root) for f in files if "/video/" in f"/{os.path.relpath(d, root)}/"
    )


def files(place, row, *names):
    return sorted(f"{'private/' if place == 'private' else ''}video/{row.file_hash}/{n}"
                  for n in names or ("clip.mp4", "poster.webp"))


def the_copy(row):
    return Video.objects.get(file_hash=row.file_hash, uploaded_by=None)


def copy_files(row):
    return files("public", row, f"media-{the_copy(row).pk}.mp4", "poster.webp")


def old_public(root, who, digest, data=b"as it came"):
    """A row and its files as 0.37.1 left them."""
    home = root / "video" / digest
    home.mkdir(parents=True, exist_ok=True)
    (home / "clip.mp4").write_bytes(data)
    (home / "poster.webp").write_bytes(b"poster")
    return Video.objects.create(
        file_hash=digest, original=f"video/{digest}/clip.mp4", original_filename="clip.mp4",
        file_extension=".mp4", original_size=len(data), has_poster=True, is_processed=True,
        uploaded_by=who,
    )


def test_a_new_video_is_private_and_clean(media_root, ann, clip):
    response = upload(ann, clip)
    video = response.json()["video"]
    row = Video.objects.get(pk=video["id"])
    assert tree(media_root) == files("private", row)
    assert (video["visibility"], video["metadata_removed"]) == ("private", True)
    assert video["urls_expire_at"] and "/media/signed/" in video["original_url"]
    kept = (media_root / row.original.name).read_bytes()
    assert b"HOLIDAY" in clip and b"loci" in clip
    assert b"HOLIDAY" not in kept and b"loci" not in kept
    assert row.original_size == len(kept) and row.file_hash == video["file_hash"]
    assert b"".join(APIClient().get(video["original_url"]).streaming_content) == kept
    assert upload(ann, clip).status_code == 200 and Video.objects.count() == 1


def test_a_private_claim_keeps_it_and_a_public_one_publishes_it_while_it_lasts(media_root, ann, clip):
    row = stored(ann, clip)
    assert claim(row, owner_id=str(ann.pk)) == {"added": 1, "removed": 0, "errors": []}
    assert tree(media_root) == files("private", row)
    link = Video.objects.get(pk=row.pk).original.url
    claim(row, "listings/item/1", owner_id=str(ann.pk))
    assert tree(media_root) == files("public", row)
    row.refresh_from_db()
    assert row.original.url == f"/media/video/{row.file_hash}/clip.mp4" and row.old_name is None
    assert APIClient().get(link).status_code == 200  # signed before the move
    claim(row, "listings/item/1", new=False, owner_id=str(ann.pk))
    assert tree(media_root) == files("private", row)


@pytest.mark.parametrize("strict", [False, True])
def test_a_public_claim_without_proof_after_a_private_one(media_root, ann, bob, clip, settings, strict, caplog):
    settings.STAPEL_CDN = {"VIDEO_PUBLISH_UNPROVEN": "withhold"} if strict else {}
    row = stored(ann, clip, "ann-name.mp4")
    ref, own = f"video/{row.file_hash}", files("private", row, "ann-name.mp4", "poster.webp")
    claim(row, owner_id=str(ann.pk))
    caplog.set_level("INFO", logger="stapel_cdn.video_place")
    for n, said in enumerate(({}, {"owner_id": str(bob.pk)}, {"private": False})):
        answer = claim(row, f"listings/item/{n}", **said)
        assert answer.get("withheld") == ([ref] if strict else None)
        assert tree(media_root) == own + ([] if strict else copy_files(row))
    lines = [r.getMessage() for r in caplog.records if "public copy" in r.getMessage()]
    assert lines == ([] if strict else [f"cdn: a public copy of {ref} is made for listings/item/0"])
    claim(row, "listings/item/0", owner_id=str(ann.pk))  # proven: her own file, in either mode
    assert f"video/{row.file_hash}/ann-name.mp4" in tree(media_root)


def test_in_the_strict_mode_a_video_without_a_private_claim_is_shown(media_root, ann, clip, settings):
    settings.STAPEL_CDN = {"VIDEO_PUBLISH_UNPROVEN": "withhold"}
    row = stored(ann, clip)
    assert "withheld" not in claim(row, "listings/item/1")
    assert tree(media_root) == files("private", row) + copy_files(row)


@pytest.mark.parametrize("value, ids", [
    ("copy", []), ("withhold", []), ("yes", ["stapel_cdn.media.E029"]), (None, ["stapel_cdn.media.E029"]),
])
def test_the_check_of_the_mode(settings, value, ids):
    from stapel_cdn.checks import check_video_publish_unproven

    settings.STAPEL_CDN = {"VIDEO_PUBLISH_UNPROVEN": value}
    assert [m.id for m in check_video_publish_unproven()] == ids
    assert video_place.strict() is (value != "copy")


def test_the_copy_and_the_original_end_by_themselves(media_root, ann, clip):
    row, said = stored(ann, clip), {"owner_id": str(ann.pk)}
    claim(row, **said)
    for _ in range(2):  # the listing ends, the message stays
        claim(row, "listings/item/1")
        assert tree(media_root) == files("private", row) + copy_files(row)
        for _again in range(2):
            claim(row, "listings/item/1", new=False)
            assert tree(media_root) == files("private", row) and Video.objects.count() == 1
    claim(row, "listings/item/1")
    shown = copy_files(row)
    for _again in range(2):  # the message ends, then the original; the listing stays
        claim(row, new=False, **said)
        assert tree(media_root) == files("private", row) + shown
    erasure._destroy(row, erasure._zero_counts())
    assert tree(media_root) == shown and Video.objects.get().uploaded_by is None
    claim(row, "listings/item/1", new=False)
    assert tree(media_root) == [] and not Video.objects.exists()


def test_an_entity_erasure_ends_the_copy(media_root, ann, clip):
    row = stored(ann, clip)
    claim(row, "listings/item/1")
    erasure.erase_entity("item", "1")
    if Video.objects.filter(uploaded_by=None).exists():
        raise AssertionError("the copy is left")
    assert tree(media_root) == files("private", row)


def test_a_copy_that_a_stopped_process_left_to_do(media_root, ann, clip, monkeypatch):
    row = stored(ann, clip)
    with monkeypatch.context() as patch:
        patch.setattr(video_place, "settle", lambda pk: False)
        claim(row, "listings/item/1")
    assert not [f for f in tree(media_root) if f.startswith("video/")]
    tasks.retry_unprocessed()
    assert tree(media_root) == files("private", row) + copy_files(row)
    Video.objects.filter(uploaded_by=None).delete()  # as if a 0.37.1 process took the claim
    Video.objects.filter(pk=row.pk).update(claim_visibility={})
    tasks.retry_unprocessed()
    assert video_place.place_of(the_copy(row)) == "public"


@pytest.mark.parametrize("holder, said, place", [
    ("listings/item/1", {}, "public"),
    ("listings/item/1", {"private": True}, "private"),
    ("chat/message/1", {"private": False}, "public"),
    ("moderation/case/1", {}, "private"),
])
def test_the_first_claim(media_root, ann, clip, holder, said, place):
    row = stored(ann, clip)
    for _ in range(2):
        claim(row, holder, **said)
        assert tree(media_root) == files("private", row) + (copy_files(row) if place == "public" else [])
    claim(row, holder, owner_id=str(ann.pk), **said)  # now in the uploader's name
    assert tree(media_root) == files(place, row)


def test_before_a_claim_the_setting_decides(media_root, ann, clip, settings):
    settings.STAPEL_CDN = {"VIDEO_BEFORE_CLAIM": "public"}
    row = stored(ann, clip)
    assert tree(media_root) == files("public", row)
    claim(row, owner_id=str(ann.pk))
    assert tree(media_root) == files("private", row)
    claim(row, new=False, owner_id=str(ann.pk))
    assert tree(media_root) == files("private", row)


def test_the_same_bytes_public_and_private_share_no_public_url(media_root, ann, bob, clip):
    listed, sent = stored(ann, clip), None
    claim(listed, "listings/item/1")
    sent = stored(bob, clip)
    assert [f for f in tree(media_root) if f.startswith("video/")] == copy_files(listed)
    claim(sent, owner_id=str(bob.pk))
    claim(listed, "listings/item/2")
    assert Video.objects.get(pk=sent.pk).original.name.startswith("private/")
    ref = f"video/{sent.file_hash}"
    for said in ({"owner_id": str(bob.pk)}, {}):
        answer = call("cdn.describe", {"ref": ref, "allow_private_urls": True, **said})
        assert "/media/video/" not in json.dumps(answer), said
    assert f"/media/{ref}" in json.dumps(call("cdn.describe", {"ref": ref}))


def test_a_deletion_takes_the_tree_no_row_is_left_in(media_root, ann, bob, clip):
    for first, left in (("public", "private"), ("private", "public")):
        listed = stored(ann, clip)
        claim(listed, "listings/item/1", owner_id=str(ann.pk))
        sent = stored(bob, clip)
        erasure._destroy(listed if first == "public" else sent, erasure._zero_counts())
        assert tree(media_root) == files(left, sent)
        erasure.erase_file(f"video/{sent.file_hash}")
        assert tree(media_root) == [] and not Video.objects.exists()


def test_a_public_video_of_before_stays_where_it_is(media_root, ann, bob, clip):
    import hashlib

    row = old_public(media_root, ann, hashlib.sha256(clip).hexdigest())
    for holder in ("chat/message/1", "listings/item/1", "moderation/case/1"):
        assert claim(row, holder, owner_id=str(ann.pk), private=True)["added"] == 1
    tasks.retry_unprocessed()
    other = stored(bob, clip)
    claim(other, "listings/item/9", owner_id=str(bob.pk))
    assert (media_root / f"video/{row.file_hash}/clip.mp4").read_bytes() == b"as it came"
    row.refresh_from_db()
    assert row.original.name == f"video/{row.file_hash}/clip.mp4" and row.claim_visibility is None
    other.refresh_from_db()
    assert other.original.name == f"video/{row.file_hash}/{other.pk}-clip.mp4"
    body = upload(ann, clip).json()["video"]
    assert not {"visibility", "urls_expire_at", "metadata_removed"} & set(body)


@pytest.mark.parametrize("step", ["_name_target", "_move", "_drop_old"])
@pytest.mark.parametrize("after", [False, True])
@pytest.mark.parametrize("way", ["public", "private"])
def test_a_move_that_stops_goes_on(media_root, ann, clip, monkeypatch, step, after, way):
    row = stored(ann, clip)
    said = {"owner_id": str(ann.pk)}
    if way == "private":
        claim(row, "listings/item/1", **said)
    real = getattr(video_place, step)

    def stop(*args):
        if after:
            real(*args)
        raise OSError("stopped")

    with monkeypatch.context() as patch:
        patch.setattr(video_place, step, stop)
        claim(row, "listings/item/1", new=way == "public", **said)
    row.refresh_from_db()
    assert row.original.storage.exists(row.original.name)
    tasks.retry_unprocessed()
    assert tree(media_root) == files(way, row)
    row.refresh_from_db()
    assert row.old_name is None
    before = Video.objects.values().get(pk=row.pk)
    tasks.retry_unprocessed()
    assert Video.objects.values().get(pk=row.pk) == before


def test_a_claim_taken_by_a_process_of_the_previous_release(media_root, ann, clip):
    row = stored(ann, clip)
    Video.objects.filter(pk=row.pk).update(
        refs=["listings/item/1"], declared_claims={"listings/item/1": True},
    )
    tasks.retry_unprocessed()
    assert tree(media_root) == files("public", row)


def test_an_upload_that_fails_leaves_no_file(media_root, ann, clip, monkeypatch, tmp_path, settings):
    settings.FILE_UPLOAD_TEMP_DIR = str(tmp_path)
    from stapel_cdn import claims

    def fail(_group):
        raise RuntimeError("the database went away")

    monkeypatch.setattr(claims, "spread", fail)
    assert upload(ann, clip).status_code == 500
    assert tree(media_root) == [] and not Video.objects.exists()
    assert not list(tmp_path.glob("cdn-video-*"))


@pytest.mark.parametrize("error, status", [
    (video_clean.VideoToolBusy("time"), 503), (video_clean.VideoUnreadable("no"), 400),
])
def test_what_cannot_be_cleaned_is_not_stored(media_root, ann, clip, monkeypatch, error, status):
    def fail(*_args):
        raise error

    monkeypatch.setattr(video_clean, "write_clean", fail)
    assert upload(ann, clip).status_code == status
    assert tree(media_root) == [] and not Video.objects.exists()


def test_a_playlist_named_mp4_is_not_read(media_root, ann):
    assert upload(ann, b"#EXTM3U\n#EXTINF:1,\nfile:///etc/hosts\n").status_code == 400
    assert tree(media_root) == []


def test_without_ffmpeg(media_root, ann, clip, monkeypatch, settings):
    from stapel_cdn.checks import check_video_cleaning

    assert check_video_cleaning() == []
    monkeypatch.setattr(video_clean, "available", lambda: False)
    assert [m.id for m in check_video_cleaning()] == ["stapel_cdn.media.W033"]
    body = upload(ann, clip).json()["video"]
    assert (body["visibility"], body["metadata_removed"]) == ("private", False)
    Video.objects.all().delete()
    settings.STAPEL_CDN = {"VIDEO_REQUIRE_CLEAN": True}
    assert upload(ann, clip).status_code == 503


def test_an_account_erasure_takes_both_trees(media_root, ann, bob, clip):
    row = stored(ann, clip)
    claim(row, owner_id=str(ann.pk))
    claim(row, "listings/item/1", owner_id=str(ann.pk))
    erasure.erase_account(ann.pk)
    assert tree(media_root) == [] and not Video.objects.exists()


def test_an_entity_erasure_takes_the_file(media_root, ann, clip):
    row = stored(ann, clip)
    claim(row, owner_id=str(ann.pk))
    erasure.erase_entity("message", "1")
    assert tree(media_root) == [] and not Video.objects.exists()


def test_a_private_directory_without_a_row_is_seen(media_root, ann, clip):
    row = stored(ann, clip)
    claim(row, "listings/item/1", owner_id=str(ann.pk))
    home = media_root / "private" / "video" / row.file_hash
    home.mkdir(parents=True)
    (home / "clip.mp4").write_bytes(b"left")
    os.utime(home / "clip.mp4", (1, 1))
    os.utime(home, (1, 1))
    found = leftovers.scan()
    assert (found.directories, found.with_row, found.foreign) == (1, 1, 0)


def test_the_poster_goes_where_the_video_is_now(media_root, ann, clip):
    row = stored(ann, clip)
    seen_before = Video.objects.get(pk=row.pk)
    claim(row, "listings/item/1", owner_id=str(ann.pk))
    from stapel_cdn.services import VideoProcessingService

    path = media_root / f"video/{row.file_hash}/clip.mp4"
    from stapel_cdn.probes import extract_poster_png

    VideoProcessingService._write_poster(seen_before, extract_poster_png(str(path)))
    assert tree(media_root) == files("public", row)


def places():
    return {
        v.uploaded_by.username if v.uploaded_by else None: video_place.place_of(v)
        for v in Video.objects.all()
    }


@pytest.mark.parametrize("bob_has", [None, "chat/message/9", "alone"])
@pytest.mark.parametrize("own_listing_first", [False, True])
def test_a_listing_keeps_its_video_when_uploaders_are_erased(
    media_root, ann, bob, clip, bob_has, own_listing_first,
):
    row = stored(ann, clip, "ann.mp4")
    if own_listing_first:
        claim(row, owner_id=str(ann.pk))
        claim(row, "listings/item/0", owner_id=str(ann.pk))
    if bob_has != "alone":
        other = stored(bob, clip, "bob.mp4")
        if bob_has:
            claim(other, bob_has, owner_id=str(bob.pk))
    assert "withheld" not in claim(row, "listings/item/1")
    assert places() == {
        "ann": "public" if own_listing_first else "private", None: "public",
        **({} if bob_has == "alone" else {"bob": "private"}),
    }
    link = call("cdn.describe", {"ref": f"video/{row.file_hash}"})["variants"][0]["url"]
    for who in (ann, bob):
        erasure.erase_account(who.pk)
        assert link in json.dumps(call("cdn.describe", {"ref": f"video/{row.file_hash}"}))
        assert [f"/media/{f}" for f in tree(media_root) if f.startswith("video/")][0] == link
    assert places() == {None: "public"} and tree(media_root) == copy_files(row)
    claim(row, "listings/item/1", new=False)
    assert tree(media_root) == [] and not Video.objects.exists()


def test_the_nameless_row_goes_back_when_only_a_private_claim_is_left(media_root, ann, clip):
    row = stored(ann, clip, "ann.mp4")
    claim(row, "listings/item/0", owner_id=str(ann.pk))
    claim(row)  # from chat, without an owner
    assert places() == {"ann": "public"}
    erasure.erase_account(ann.pk)
    assert places() == {None: "private"}
    assert tree(media_root) == files("private", row, f"media-{row.pk}.mp4", "poster.webp")


@pytest.mark.parametrize("keeper_is_old", [False, True])
def test_two_accounts_of_one_person_become_one(media_root, ann, bob, clip, keeper_is_old):
    import hashlib

    from stapel_cdn.actions import _fold_refs

    if keeper_is_old:
        keeper = old_public(media_root, ann, hashlib.sha256(clip).hexdigest())
    first = stored(bob, clip)
    claim(first, "listings/item/1")
    if not keeper_is_old:
        keeper = stored(ann, clip)
        claim(keeper, owner_id=str(ann.pk))
    keeper.refresh_from_db()
    first.refresh_from_db()
    _fold_refs(keeper, first)
    erasure._destroy(first, erasure._zero_counts())
    keeper.refresh_from_db()
    assert video_place.place_of(keeper) == ("public" if keeper_is_old else "private")
    assert (media_root / keeper.original.name).exists() and places()[None] == "public"
    assert (keeper.claim_visibility is None) is keeper_is_old


def fold(keeper, duplicate):
    from stapel_cdn.actions import _fold_refs

    for row in (keeper, duplicate):
        row.refresh_from_db()
    _fold_refs(keeper, duplicate)
    erasure._destroy(duplicate, erasure._zero_counts())
    keeper.refresh_from_db()


def test_a_merge_keeps_what_the_claims_of_the_other_row_said(media_root, ann, bob, clip):
    """A holder that is public by its service said ``private`` for its claim."""
    guest, keeper = stored(bob, clip), stored(ann, clip)
    claim(guest, "posts/post/1", owner_id=str(bob.pk), private=True)
    fold(keeper, guest)
    assert keeper.claim_visibility["posts/post/1"] == "private" and keeper.private_claimed_at
    tasks.retry_unprocessed()
    assert not [f for f in tree(media_root) if f.startswith("video/")]


def test_a_private_claim_that_came_with_a_merge_is_remembered_after_its_release(media_root, ann, bob, clip, settings):
    settings.STAPEL_CDN = {"VIDEO_BEFORE_CLAIM": "public"}
    keeper = stored(ann, clip)
    guest = old_public(media_root, bob, keeper.file_hash)
    claim(guest, owner_id=str(bob.pk))
    Video.objects.filter(pk=keeper.pk).update(refs=[], claim_visibility={}, private_claimed_at=None)
    fold(keeper, guest)
    assert keeper.claim_visibility == {"chat/message/1": "private"} and keeper.private_claimed_at is None
    claim(keeper, new=False, owner_id=str(ann.pk))
    keeper.refresh_from_db()
    assert keeper.refs == [] and keeper.private_claimed_at is not None
    assert video_place.place_of(keeper) == "private"


def test_the_files_of_a_row_stored_before_are_not_touched(media_root, ann):
    row = old_public(media_root, ann, "a" * 64)
    other = f"video/{row.file_hash}/earlier.mp4"
    (media_root / other).write_bytes(b"earlier")
    Video.objects.filter(pk=row.pk).update(old_name=other)  # erasure.make_nameless was stopped
    assert video_place.settle(row.pk) is False
    row.refresh_from_db()
    assert row.old_name == other and (media_root / other).exists()


def test_a_snapshot_says_where_the_video_is(media_root, ann, clip):
    row = stored(ann, clip)
    ref = f"video/{row.file_hash}"
    said = call("cdn.describe", {"ref": ref, "allow_private_urls": True})
    assert said["visibility"] == "private" and said["urls_expire_at"]
    withheld = call("cdn.describe", {"ref": ref})
    assert (withheld["visibility"], withheld["urls_expire_at"]) == ("private", None)
    claim(row, "listings/item/1", owner_id=str(ann.pk))
    said = call("cdn.describe", {"ref": ref})
    assert (said["visibility"], said["urls_expire_at"]) == ("public", None)


def test_the_snapshot_of_an_old_video_is_the_same(media_root, ann):
    row = old_public(media_root, ann, "a" * 64)
    said = call("cdn.describe", {"ref": f"video/{row.file_hash}"})
    assert not {"visibility", "urls_expire_at"} & set(said)


@pytest.mark.parametrize("name", ["same.mp4", "other.mp4"])
def test_a_merge_leaves_no_file_without_a_row(media_root, ann, bob, clip, name):
    import hashlib
    from types import SimpleNamespace

    from stapel_cdn.actions import handle_user_merged

    guest = old_public(media_root, ann, hashlib.sha256(clip).hexdigest())
    claim(guest, owner_id=str(ann.pk))
    kept = stored(bob, clip, name)
    claim(kept, "chat/message/2", owner_id=str(bob.pk))
    handle_user_merged(SimpleNamespace(
        event_id="1", payload={"from_user_id": str(ann.pk), "into_user_id": str(bob.pk)},
    ))
    assert tree(media_root) == files("private", kept, name, "poster.webp")


def test_a_withheld_claim_keeps_no_copy_open(media_root, ann, clip, settings):
    row = stored(ann, clip)
    claim(row, "listings/item/1")
    claim(row, owner_id=str(ann.pk))
    settings.STAPEL_CDN = {"VIDEO_PUBLISH_UNPROVEN": "withhold"}
    assert claim(row, "listings/item/2")["withheld"]
    claim(row, "listings/item/1", new=False)
    assert not [f for f in tree(media_root) if f.startswith("video/")]
    tasks.retry_unprocessed()
    assert not [f for f in tree(media_root) if f.startswith("video/")]


def test_a_stranger_gets_no_picture_of_a_private_video(ann, bob, clip):
    row = stored(ann, clip)
    ref = f"video/{row.file_hash}"

    def asked(who):
        api = APIClient()
        api.force_authenticate(user=who)
        return api.post("/cdn/api/v1/describe/", {"refs": [ref]}, format="json").json()["items"][ref]

    assert asked(bob)["preview_b64"] is None and "base64" not in json.dumps(asked(bob))
    assert asked(bob)["preview_kind"] == "poster"
    assert asked(ann)["preview_b64"].startswith("data:image/")
    claim(row, "listings/item/1")
    assert asked(bob)["preview_b64"].startswith("data:image/")
