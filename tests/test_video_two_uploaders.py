"""Two people upload the same video. What one of them does, or what is done with the
ref, shows nobody the other's file name and changes nothing of the other's file."""
import hashlib
import json
import logging
import re

import pytest
from django.test import Client
from rest_framework.test import APIClient
from stapel_core.comm import call

from stapel_cdn import erasure, tasks, video_clean, video_place
from stapel_cdn.gdpr import CDNGDPRProvider
from stapel_cdn.models import Video
from stapel_cdn.tests.test_source_metadata import admin_site  # noqa: F401
from stapel_cdn.tests.test_video_place import (  # noqa: F401 - fixtures
    ann, bob, claim, clip, media_root, pytestmark, stored, tree, upload, user,
)

REAL_VIDEOS = True  # conftest.py
ANN, BOB = "anna-petrova-passport.mp4", "bob-holiday.mp4"


def names(text) -> set:
    text = text if isinstance(text, str) else json.dumps(text, default=str)
    return {name for name in (ANN, BOB) if name.split(".")[0] in text}


def public(root) -> list:
    return [f.rsplit("/")[-1] for f in tree(root) if f.startswith("video/") and f.endswith("mp4")]


def state(root, row) -> tuple:
    """Everything of a person's file that only their own acts may change."""
    row = Video.objects.get(pk=row.pk)
    digest = hashlib.sha256((root / row.original.name).read_bytes()).hexdigest()
    return row.original.name, row.original_filename, row.uploaded_by_id, row.location_stripped_at, digest


def described(ref, api=None, **said) -> dict:
    """The answer of every function that describes ``ref``, and the headers of every
    signed link in it: the link hides the file name, its download does not."""
    found = {
        "one": call("cdn.describe", {"ref": ref, **said}),
        "clean": call("cdn.describe", {"ref": ref, "clean": True, **said}),
        "many": call("cdn.describe_many", {"refs": [ref], **said}),
    }
    if api is not None:
        response = api.post("/cdn/api/v1/describe/", {"refs": [ref]}, format="json")
        assert response.status_code == 200
        found["http"] = response.json()
    links = set(re.findall(r'"(/[^"]*/media/signed/[^"]+)"', json.dumps(found)))
    answers = {link: APIClient().get(link) for link in links}
    assert all(a.status_code == 200 for a in answers.values())
    return {**found, "headers": {link: str(a.headers) for link, a in answers.items()}}


def signed_in(who):
    api = APIClient()
    api.force_authenticate(user=who)
    return api


@pytest.fixture
def two(media_root, ann, bob, clip):  # noqa: F811
    """Ann's is in a private chat; Bob's is in a listing, claimed without proof."""
    first, second = stored(ann, clip, ANN), stored(bob, clip, BOB)
    claim(first, owner_id=str(ann.pk))
    claim(second, "listings/item/1")
    return first, second, f"video/{first.file_hash}"


class TestTheNameOfTheOther:
    def test_addresses(self, media_root, two):  # noqa: F811
        assert public(media_root) == [f"media-{Video.objects.get(uploaded_by=None).pk}.mp4"]
        assert names(json.dumps(public(media_root))) == set()

    def test_describe(self, two, ann, bob):  # noqa: F811
        ref, eve = two[2], user("eve")
        for who in ({}, {"viewer_id": str(eve.pk)}, {"owner_id": str(eve.pk)}):
            assert names(described(ref, signed_in(eve), **who)) == set()
        for person, own in ((ann, ANN), (bob, BOB)):
            pk = str(person.pk)
            for said in ({"viewer_id": pk}, {"owner_id": pk}, {"owner_id": pk, "allow_private_urls": True},
                         {"viewer_id": pk, "allow_private_urls": True}):
                assert names(described(ref, signed_in(person), **said)) <= {own}, said

    @pytest.mark.parametrize("stranger", [False, True])
    def test_describe_vouched_for_without_an_owner(self, two, stranger):
        said = {"owner_id": str(user("eve").pk)} if stranger else {}
        assert names(described(two[2], allow_private_urls=True, **said)) == set()

    @pytest.mark.parametrize("form", ["owner_id", "owners"])
    def test_describe_of_an_erased_owner(self, two, ann, bob, form):  # noqa: F811
        """In every place of the video: the answer of a call without the owner, unnamed."""
        ref, gone = two[2], str(ann.pk)
        said = {"owner_id": gone} if form == "owner_id" else {"owners": {ref: gone}}

        def ask(**more):
            return call("cdn.describe_many", {"refs": [ref], **said, **more})["items"][ref]

        def opens(item):
            (link,) = [v["url"] for v in item["variants"]]
            if "/media/signed/" not in link:
                return str(link)
            answer = APIClient().get(link)
            assert answer.status_code == 200
            return str(answer.headers)

        def nobody(**more):
            return call("cdn.describe", {"ref": ref, **more})

        erasure.erase_account(ann.pk)
        item = ask()  # beside the nameless public copy
        assert item["visibility"] == "public" and item == nobody()
        for item in (ask(), ask(allow_private_urls=True)):
            assert item["poster_url"] and names(item) == names(opens(item)) == set()
        claim(two[1], "listings/item/1", new=False)  # Bob's private file alone
        assert ask()["variants"] == [] and ask()["meta_reason"] == "not_authorized"
        item = ask(allow_private_urls=True)
        assert item["visibility"] == "private" and item["poster_url"]
        assert names(item) == names(opens(item)) == set() and "media-" in opens(item)
        assert names(opens(ask(viewer_id=str(bob.pk)))) == {BOB}  # his own
        claim(two[1], "listings/item/2", owner_id=str(bob.pk))  # his file, public
        for more in ({}, {"allow_private_urls": True}):
            item = ask(**more)
            assert item["visibility"] == "public" and item == nobody(**more) and opens(item)

    def test_a_link_without_the_name_opens_after_a_move(self, two, ann, bob):  # noqa: F811
        """The oldest upload is Ann's private one; the link follows it into the public tree."""
        found = described(two[2], allow_private_urls=True)
        assert found["one"]["visibility"] == "private"
        claim(two[0], "listings/item/2", owner_id=str(ann.pk))
        assert video_place.place_of(Video.objects.get(pk=two[0].pk)) == "public"
        for link in found["headers"]:
            answer = APIClient().get(link)
            assert answer.status_code == 200
            assert f"media-{two[0].pk}.mp4" in str(answer.headers) or "poster" in str(answer.headers)
            assert names(str(answer.headers)) == set()

    def test_a_listing_is_answered_as_its_owners(self, two, ann, bob):  # noqa: F811
        """Named without consent: the copy while there is one, never another person's file."""
        ref, said = two[2], {"owner_id": str(ann.pk)}
        assert call("cdn.describe", {"ref": ref, **said})["visibility"] == "public"  # the copy
        claim(two[1], "listings/item/2", owner_id=str(bob.pk))
        claim(two[1], "listings/item/1", new=False)
        own = call("cdn.describe", {"ref": ref, **said})
        assert own["visibility"] == "private" and own["variants"] == []
        many = call("cdn.describe_many", {"refs": [ref], "owners": {ref: str(bob.pk)}})["items"][ref]
        assert many["visibility"] == "public" and names(many) == {BOB}

    def test_describe_for_an_uploader_beside_a_listing_with_proof(self, two, ann, bob):  # noqa: F811
        claim(two[1], "listings/item/2", owner_id=str(bob.pk))
        claim(two[1], "listings/item/1", new=False)
        assert names(described(two[2], signed_in(ann), viewer_id=str(ann.pk))) <= {ANN}

    def test_upload_answers_and_downloads(self, two, ann, bob, clip):  # noqa: F811
        for person, own in ((ann, ANN), (bob, BOB)):
            assert names(upload(person, clip, "again.mp4").json()) == {own}
            own_file = described(two[2], owner_id=str(person.pk), allow_private_urls=True)
            assert names(own_file["headers"]) == {own}

    def test_admin(self, two, admin_site):  # noqa: F811
        from stapel_core.django.users.models import User

        staff = Client()
        staff.force_login(User.objects.create_superuser(username="root", email="root@example.com", password="x"))
        seen = {}
        for row in Video.objects.all():
            page = staff.get(f"/admin/cdn/video/{row.pk}/change/")
            assert page.status_code == 200
            seen[row.uploaded_by and row.uploaded_by.username] = names(page.content.decode())
        assert seen == {"ann": {ANN}, "bob": {BOB}, None: set()}

    def test_export(self, two, ann, bob, tmp_path):  # noqa: F811
        for person, own in ((ann, ANN), (bob, BOB)):
            assert names(CDNGDPRProvider().export(person.pk)) == {own}
            written = CDNGDPRProvider().export_to_staging(person.pk, tmp_path / person.username)
            assert names([str(p) for p in written]) == {own}
            assert names((tmp_path / person.username / "media_index.json").read_text()) == {own}

    def test_logs_and_events(self, media_root, ann, bob, clip, monkeypatch, caplog):  # noqa: F811
        import stapel_core.comm as comm

        caplog.set_level(logging.DEBUG)
        sent = []
        monkeypatch.setattr(comm, "emit", lambda *a, **k: sent.append((a, k)))
        first, second = stored(ann, clip, ANN), stored(bob, clip, BOB)
        for row, who in ((first, ann), (second, bob)):
            claim(row, owner_id=str(who.pk))
            claim(row, "listings/item/1")
        tasks.retry_unprocessed()
        described(f"video/{first.file_hash}")
        for who in (ann, bob):
            erasure.erase_account(who.pk)
        claim(first, "listings/item/1", new=False)
        assert Video.objects.count() == 0 and tree(media_root) == []
        assert names(repr(sent)) == set()
        assert names("\n".join(r.getMessage() for r in caplog.records)) == set()


class TestTheFileOfTheOther:
    @pytest.mark.parametrize("owner", [None, "bob", "eve"])
    def test_a_listing_of_another_comes_first(self, media_root, ann, bob, clip, owner):  # noqa: F811
        first, second = stored(ann, clip, ANN), stored(bob, clip, BOB)
        before = state(media_root, first)
        said = {"owner_id": str((bob if owner == "bob" else user("eve")).pk)} if owner else {}
        assert "withheld" not in claim(second, "listings/item/1", **said)
        assert state(media_root, first) == before
        assert ANN not in public(media_root) and len(public(media_root)) == 1
        claim(first, owner_id=str(ann.pk))
        assert state(media_root, first) == before and ANN not in public(media_root)
        assert names(described(f"video/{first.file_hash}")) == ({BOB} if owner == "bob" else set())

    def test_a_listing_of_somebody_who_has_no_upload(self, media_root, ann, clip):  # noqa: F811
        row = stored(ann, clip, ANN)
        before = state(media_root, row)
        claim(row, "listings/item/1", owner_id=str(user("eve").pk))
        claim(row, owner_id=str(ann.pk))
        assert state(media_root, row) == before and len(public(media_root)) == 1

    @pytest.mark.parametrize("unclean", [False, True])
    def test_the_other_account_is_erased(self, media_root, ann, bob, clip, monkeypatch, unclean):  # noqa: F811
        second = stored(bob, clip, BOB)
        claim(second, "listings/item/1")
        with monkeypatch.context() as patch:
            if unclean:
                patch.setattr(video_clean, "available", lambda: False)
            first = stored(ann, clip, ANN)
        before, shown = state(media_root, first), public(media_root)
        erasure.erase_account(bob.pk)
        assert state(media_root, first) == before and public(media_root) == shown
        claim(first, owner_id=str(ann.pk))
        assert state(media_root, first) == before and public(media_root) == shown
        for name in tree(media_root):
            if name.startswith("video/"):
                assert b"HOLIDAY" not in (media_root / name).read_bytes()

    def test_the_other_ends_a_listing_of_their_own(self, media_root, ann, bob, clip):  # noqa: F811
        second = stored(bob, clip, BOB)
        claim(second, "chat/message/7", owner_id=str(bob.pk))
        claim(second, "listings/item/0", owner_id=str(bob.pk))
        claim(second, "listings/item/1")
        first = stored(ann, clip, ANN)
        before = state(media_root, first)
        assert BOB in public(media_root)
        claim(second, "listings/item/0", new=False, owner_id=str(bob.pk))
        assert state(media_root, first) == before
        assert public(media_root) == [f"media-{Video.objects.get(uploaded_by=None).pk}.mp4"]

    @pytest.mark.parametrize("proven_chat", [False, True])
    def test_a_chat_and_then_a_listing_of_the_other(self, media_root, ann, bob, clip, proven_chat):  # noqa: F811
        first = stored(ann, clip, ANN)
        claim(first, **({"owner_id": str(ann.pk)} if proven_chat else {}))
        second = stored(bob, clip, BOB)
        before = state(media_root, first)
        claim(second, "listings/item/1")
        assert ANN not in public(media_root) and BOB not in public(media_root)
        claim(second, "listings/item/1", owner_id=str(bob.pk))
        assert public(media_root) == [BOB]
        assert state(media_root, first) == before
        erasure.erase_account(bob.pk)
        assert public(media_root) == []
        assert state(media_root, first) == before


def test_saving_the_copy_in_the_admin_gives_it_to_nobody(two, rf, ann):  # noqa: F811
    from django.contrib import admin

    copy = Video.objects.get(uploaded_by=None)
    request = rf.post("/")
    request.user = ann
    admin.site._registry[Video].save_model(request, copy, None, True)
    copy.refresh_from_db()
    assert copy.uploaded_by is None and video_place.place_of(copy) == "public"
