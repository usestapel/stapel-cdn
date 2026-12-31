"""What stays of a file after its uploader's account was erased, and how the
receipt says so (``erasure.disown``, ``marks.not_deleted``). Which files stay is
the subject of ``test_deletion_grid``."""
import json
import os
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from stapel_core.comm import call

from stapel_cdn import marks
from stapel_cdn.collection import collect_released
from stapel_cdn.erasure import erase, erase_account, is_nameless
from stapel_cdn.gdpr import CDNGDPRProvider, MediaErasureIncomplete
from stapel_cdn.models import ErasedUpload, File, Image, PendingErasure
from stapel_cdn.ownership import create_media
from stapel_cdn.services import apply_ref_sync, sweep_unclaimed
from stapel_cdn.storage import OverwriteStorage
from stapel_cdn.tasks import generate_thumbnails
from stapel_cdn.tests.test_collection import (  # noqa: F401
    HASH, MODELS, exists, files_under, media_root, store, user,
)
from stapel_cdn.tests.test_marks import ask, commit, receipts  # noqa: F401

pytestmark = pytest.mark.django_db

REF = f"file/{HASH}"
NAME = "jane-doe-passport.pdf"


def hold(entity="1", owner=None, ref=REF, kind=("shop", "item")):
    return apply_ref_sync(*kind, entity, [], [ref], owner and owner.pk)


def let_go(entity="1", ref=REF, kind=("shop", "item")):
    return apply_ref_sync(*kind, entity, [ref], [])


class TestWhatIsLeft:
    @pytest.mark.parametrize("prefix", list(MODELS))
    def test_nothing_names_the_account(self, prefix, commit, receipts, media_root):  # noqa: F811
        jane = user("jane-doe")
        name = {"avatar": "jane-doe.png", "video": "jane-doe.mp4", "audio": "jane-doe.ogg"}.get(prefix, NAME)
        private = {
            "source_metadata": {"exif": {"Artist": "Jane Doe"}},
            "processing_log": f"THUMBNAIL ERROR: /srv/media/avatar/{HASH}/jane-doe.png is truncated",
        } if prefix == "avatar" else {}
        row = store(prefix, owner=jane, name=name, **private)
        ref = f"{prefix}/{HASH}"
        commit(hold, ref=ref)
        commit(ask, jane)
        (found,) = type(row).objects.values()  # a video's public copy, where there is no ffmpeg
        told = json.dumps(found, default=str).lower()
        assert "jane" not in told and str(jane.pk) not in told
        assert found["original_filename"] == f"media-{found['id']}{os.path.splitext(name)[1]}"
        (file,) = files_under(media_root)
        assert os.path.basename(file) == found["original_filename"]
        # And the holder goes on showing it.
        assert call("cdn.describe", {"ref": ref, "allow_private_urls": True})["ref"] == ref
        assert call("cdn.ownership", {"refs": [ref]})["items"][0]["shared"] is False

    def test_the_log_of_an_image_an_earlier_version_left_is_emptied_too(self, commit):  # noqa: F811
        jane = user("jane")
        row = store("avatar", owner=jane, name="jane-doe.png")
        hold(ref=f"avatar/{HASH}")
        marks.mark(row, marks.subject_name("account", jane.pk))
        Image.objects.filter(pk=row.pk).update(uploaded_by=None, processing_log="jane-doe.png")
        PendingErasure.objects.create(
            correlation_id="c-1", subject=marks.subject_name("account", jane.pk),
            subject_type="account", subject_key=str(jane.pk),
        )
        commit(collect_released)
        row.refresh_from_db()
        assert is_nameless(row) and row.processing_log == ""

    def test_what_the_row_says_goes_at_once_also_when_the_renaming_waits(self, commit):  # noqa: F811
        jane = user("jane")
        row = store("avatar", owner=jane, name="jane-doe.png", processing_log="jane-doe.png",
                    source_metadata={"exif": {"Artist": "Jane Doe"}})
        hold(ref=f"avatar/{HASH}")
        with patch("stapel_cdn.erasure.make_nameless", return_value=False):
            commit(erase_account, jane.pk)
        row.refresh_from_db()
        assert not is_nameless(row) and row.uploaded_by_id is None
        assert row.processing_log == "" and row.source_metadata is None

    def test_an_error_logged_later_does_not_bring_the_name_back(self, media_root):  # noqa: F811
        """A task that read the row before the erasure may fail after it."""
        row = store("avatar", owner=user("jane"), name="jane-doe.png")
        with patch("stapel_cdn.services.ImageProcessingService.generate_thumbnails_only",
                   side_effect=OSError(f"unable to load {row.original.path}: truncated")):
            with pytest.raises(OSError):
                generate_thumbnails(row.pk)
        row.refresh_from_db()
        assert "jane" not in row.processing_log
        assert f"{HASH}/...: truncated" in row.processing_log

    def test_the_log_goes_when_the_user_row_is_deleted(self):
        jane = user("jane")
        row = store("avatar", owner=jane, name="jane-doe.png", processing_log="jane-doe.png")
        jane.delete()
        row.refresh_from_db()
        assert row.uploaded_by_id is None and row.processing_log == ""

    def test_the_receipt_lists_it_and_does_not_count_it_as_removed(self, commit, receipts):  # noqa: F811
        jane = user("jane")
        store(owner=jane)
        gone = store(owner=jane, file_hash="d" * 64)
        hold(kind=("listings", "listing"))
        hold("7", kind=("chat", "message"))
        commit(ask, jane)
        (receipt,) = receipts()
        assert receipt["counts"] == {
            "objects_removed": 1, "objects_anonymized": 1, "objects_retained": 1,
            "not_deleted": [{
                "ref": REF, "reason": "claim_without_proven_owner",
                "holders": ["chat/message", "listings/listing"],
            }],
        }
        assert not exists(gone) and not PendingErasure.objects.exists()
        # In process the same, however often it is asked.
        for _ in range(2):
            assert CDNGDPRProvider().delete(jane.pk)["not_deleted"] == receipt["counts"]["not_deleted"]

    def test_a_holder_the_host_named_keeps_a_claim_in_the_accounts_own_name(self, settings, commit, receipts):  # noqa: F811
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "ERASURE_RETAINED_REFS": ["shop/item"]}
        jane = user("jane")
        row = store(owner=jane, name=NAME)
        hold(owner=jane)
        hold("8", jane, kind=("chat", "message"))
        commit(ask, jane)
        row.refresh_from_db()
        assert row.refs == ["shop/item/1"] and row.uploaded_by_id is None and is_nameless(row)
        assert receipts()[0]["counts"]["not_deleted"][0]["reason"] == "retained_holder"
        commit(let_go)
        assert not exists(row)

    def test_it_goes_with_its_last_claim(self, commit, receipts, media_root):  # noqa: F811
        jane = user("jane")
        store(owner=jane)
        hold("1")
        hold("2")
        commit(ask, jane)
        commit(let_go, "1")
        assert File.objects.count() == 1
        commit(let_go, "2")
        assert not File.objects.exists() and files_under(media_root) == []
        assert not ErasedUpload.objects.exists()

    def test_somebody_elses_file_under_the_same_name_keeps_it(self, commit):  # noqa: F811
        """Two uploads under one client name are one stored file."""
        jane, bob = user("jane"), user("bob")
        store(owner=jane, name=NAME)
        theirs = store(owner=bob, name=NAME)
        commit(erase_account, jane.pk)
        theirs.refresh_from_db()
        assert theirs.original_filename == NAME and theirs.original.storage.exists(theirs.original.name)


class TestTheNameGoesForSure:
    def test_a_file_that_cannot_be_renamed_keeps_the_erasure_open(self, commit, receipts, media_root):  # noqa: F811
        jane = user("jane")
        row = store(owner=jane, name=NAME)
        hold()
        with patch.object(OverwriteStorage, "delete", side_effect=PermissionError):
            with pytest.raises(MediaErasureIncomplete):
                commit(ask, jane)
        assert receipts() == [] and PendingErasure.objects.count() == 1
        row.refresh_from_db()
        assert row.original.storage.exists(row.original.name)  # still served
        commit(collect_released)
        row.refresh_from_db()
        assert is_nameless(row) and [os.path.basename(f) for f in files_under(media_root)] == [f"media-{row.pk}.pdf"]
        assert len(receipts()) == 1

    def test_interrupted_between_the_file_and_the_row(self, commit, receipts):  # noqa: F811
        jane = user("jane")
        row = store(owner=jane, name=NAME)
        hold()
        old = row.original.name
        CDNGDPRProvider().delete(jane.pk)
        # The file is renamed, the row was not saved.
        File.objects.filter(pk=row.pk).update(original=old, original_filename=NAME)
        with pytest.raises(MediaErasureIncomplete), patch("stapel_cdn.stripping.names_in_use", return_value={"taken"}):
            CDNGDPRProvider().delete(jane.pk)
        CDNGDPRProvider().delete(jane.pk)
        row.refresh_from_db()
        assert is_nameless(row) and row.original.read() == b"bytes"

    def test_a_rolled_back_erasure_renames_nothing(self, commit):  # noqa: F811
        from django.db import transaction

        jane = user("jane")
        row = store(owner=jane, name=NAME)
        hold()

        def rolled_back():
            with pytest.raises(RuntimeError), transaction.atomic():
                assert erase("account", jane.pk) is None
                raise RuntimeError

        commit(rolled_back)
        row.refresh_from_db()
        assert row.uploaded_by == jane and row.original_filename == NAME
        assert row.original.storage.exists(row.original.name)


class TestAfterwards:
    def test_undeclared_released_and_then_the_account_closed(self, commit, media_root):  # noqa: F811
        jane = user("jane")
        row = store(owner=jane)
        hold()
        let_go()
        for job in (collect_released, sweep_unclaimed):
            commit(job, now=timezone.now() + timedelta(days=4000))
        assert exists(row)
        assert commit(erase_account, jane.pk)["objects_removed"] == 1
        assert not exists(row) and files_under(media_root) == []

    def test_an_upload_of_the_same_bytes_is_held_too(self, commit):  # noqa: F811
        bob = user("bob")
        store(owner=user("jane"))
        hold()
        from django.core.files.base import ContentFile

        mine = create_media(
            File, file_hash=HASH, original_filename="b.pdf", file_extension=".pdf",
            original=ContentFile(b"bytes", name="b.pdf"), original_size=5, uploaded_by=bob,
        )
        mine.refresh_from_db()
        assert mine.refs == ["shop/item/1"] and mine.unreferenced_since is None

    def test_a_claim_recorded_on_one_row_only_holds_the_others(self, commit):  # noqa: F811
        """As earlier versions recorded it."""
        one = store(owner=user("jane"))
        two = store(owner=user("bob"), name="b.pdf")
        File.objects.filter(pk=one.pk).update(refs=["shop/item/1"], unreferenced_since=None)
        later = timezone.now() + timedelta(days=400)
        assert sweep_unclaimed(now=later, dry_run=True)["candidates"] == 0
        assert sweep_unclaimed(now=later)["objects_removed"] == 0
        two.refresh_from_db()
        assert two.refs == ["shop/item/1"]
        commit(let_go)
        for row in (one, two):
            row.refresh_from_db()
            assert row.refs == []

    def test_an_import_of_the_same_bytes_is_the_services_own(self, commit, receipts):  # noqa: F811
        """It does not go with the claims that kept the erased account's file."""
        from stapel_cdn.ownership import adopt_left_behind, service_scope_q
        from stapel_cdn.service_imports import is_import

        jane = user("jane")
        store("avatar", owner=jane, name="jane.png")
        ref = f"avatar/{HASH}"
        hold(ref=ref)
        commit(ask, jane)
        row = commit(adopt_left_behind, Image.objects.get(service_scope_q()))
        assert not marks.is_marked(row) and is_import(row) and "jane" not in row.original.name
        hold("9", ref=ref, kind=("profiles", "profile"))
        commit(let_go, ref=ref)
        commit(let_go, "9", ref=ref, kind=("profiles", "profile"))
        assert exists(row)


class TestTheHolderGoesOnShowingIt:
    """The ref is the hash, and every link is made when it is asked for."""

    @pytest.fixture
    def erased(self, commit, receipts):  # noqa: F811
        def run(prefix, name, data):
            jane = user("jane")
            row = store(prefix, owner=jane, name=name, data=data)
            if prefix == "avatar":
                from stapel_cdn.services import ImageProcessingService

                ImageProcessingService.process_image(row)
            hold(ref=f"{prefix}/{HASH}")
            before = self.described(prefix)
            commit(ask, jane)
            return before, self.described(prefix)

        return run

    @staticmethod
    def described(prefix):
        """The same from both functions, as a holder calls them."""
        ref = f"{prefix}/{HASH}"
        one = call("cdn.describe", {"ref": ref, "allow_private_urls": True})
        many = call("cdn.describe_many", {"refs": [ref], "allow_private_urls": True})
        assert many["missing"] == [] and one["ref"] == many["items"][ref]["ref"] == ref
        assert [v["tier"] for v in one["variants"]] == [v["tier"] for v in many["items"][ref]["variants"]]
        return {(v["tier"], v["branch"]): v["url"] for v in one["variants"]}, one

    @pytest.mark.parametrize("prefix,name", [("file", NAME), ("audio", "jane.ogg"), ("video", "jane.mp4")])
    def test_a_file(self, prefix, name, erased):
        from stapel_cdn.tests.test_account_closure import _get

        (before, old), (after, new) = erased(prefix, name, b"the content")
        original = ("original", None)
        # Signed at two moments; the video, which nothing can clean here, stays private.
        same = {"variants": 0, "urls_expire_at": 0}
        assert {**new, **same} == {**old, **same}
        assert list(before) == list(after) == [original]
        assert _get(after[original]) == (200, b"the content")
        assert _get(before[original])[0] == 404

    def test_a_picture_keeps_every_rendition_url(self, erased):
        from stapel_cdn.tests.test_account_closure import _get
        from stapel_cdn.tests.test_erasure_renditions import _jpeg

        (before, _), (after, _) = erased("avatar", "jane.jpg", _jpeg())
        original = ("original", None)
        assert len(after) > 1 and list(before) == list(after)
        for key, url in after.items():
            assert _get(url)[0] == 200, key
            assert (url == before[key]) is (key != original)
        assert _get(before[original])[0] == 404
