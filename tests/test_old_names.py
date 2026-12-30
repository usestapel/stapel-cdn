"""The file name of a person who is gone goes for sure: the renaming is written
down on the row until the old file is deleted (``old_name``), whoever deletes the
row meanwhile and whatever fails in between."""
import json
import os
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.db import transaction
from django.utils import timezone

from stapel_cdn import marks
from stapel_cdn.claim_audit import count_claims, unowned_files
from stapel_cdn.collection import collect_released, deletes_deferred
from stapel_cdn.erasure import erase, erase_file, is_nameless, make_nameless
from stapel_cdn.gdpr import MediaErasureIncomplete
from stapel_cdn.models import File, Image, PendingErasure
from stapel_cdn.services import apply_ref_sync
from stapel_cdn.storage import OverwriteStorage
from stapel_cdn.tests.test_collection import (  # noqa: F401
    HASH, MODELS, files_under, media_root, store, user,
)
from stapel_cdn.tests.test_marks import ask, commit, receipts  # noqa: F401
from stapel_cdn.tests.test_what_an_erasure_leaves import NAME, REF, hold, let_go

pytestmark = pytest.mark.django_db


class Died(BaseException):
    """The process is gone."""


def dies():
    return patch("stapel_cdn.erasure._drop_old_name", side_effect=Died)


def refuses():
    return patch.object(OverwriteStorage, "delete", side_effect=PermissionError)


def named(root):
    return [os.path.basename(f) for f in files_under(root)]


def in_a_transaction(fn, *args):
    """As core's handler calls it."""
    with transaction.atomic():
        return fn(*args)


def later(days=400):
    return timezone.now() + timedelta(days=days)


@pytest.fixture
def halfway(commit, receipts):  # noqa: F811
    """Jane's account is erased, somebody's claim keeps the file, and the
    renaming stops between its two steps. Then Bob uploads the same bytes."""

    def run(how=dies, bob=True):
        jane = user("jane")
        row = store(owner=jane, name=NAME)
        hold()
        with how(), pytest.raises((Died, MediaErasureIncomplete)):
            commit(ask, jane)
        if bob:
            store(owner=user("bob"), name="b.pdf")
        return File.objects.get(pk=row.pk)

    return run


class TestTheRowIsDeletedMeanwhile:
    @pytest.mark.parametrize("how", [dies, refuses], ids=["a crash", "a refusal"])
    def test_by_the_release_of_the_claim(self, how, halfway, commit, receipts, media_root):  # noqa: F811
        row = halfway(how)
        assert sorted(named(media_root)) == sorted([NAME, "b.pdf", f"media-{row.pk}.pdf"])
        commit(let_go)
        assert named(media_root) == ["b.pdf"]
        commit(collect_released)
        assert [r["counts"].get("not_deleted") for r in receipts()] in ([], [None])

    def test_by_a_claim_that_finds_its_owner(self, halfway, commit, media_root):  # noqa: F811
        halfway()
        commit(hold, owner=user("bob"))
        assert named(media_root) == ["b.pdf"]

    def test_by_the_erasure_of_the_file(self, halfway, commit, media_root):  # noqa: F811
        halfway(bob=False)
        counts = commit(erase_file, REF)
        assert named(media_root) == []
        assert (counts["blobs_unlinked"], counts["renditions_removed"]) == (1, 0)

    def test_by_an_upload_that_finishes_a_deletion(self, halfway, commit, media_root):  # noqa: F811
        """``create_media`` and a merge finish one with ``finish_deletion``."""
        from stapel_cdn.erasure import finish_deletion

        row = halfway()
        File.objects.filter(pk=row.pk).update(refs=[], deleting_since=timezone.now())
        with transaction.atomic():
            finish_deletion(File.objects.get(pk=row.pk))
        assert named(media_root) == ["b.pdf"]

    def test_the_storage_refuses_the_old_name_again(self, halfway, commit, media_root):  # noqa: F811
        """The row stays: it is the only record of that file."""
        row = halfway(refuses)
        with refuses():
            commit(let_go)
        assert File.objects.filter(pk=row.pk).exists() and PendingErasure.objects.count() == 1
        assert deletes_deferred() == 1
        commit(collect_released)
        assert named(media_root) == ["b.pdf"] and not PendingErasure.objects.exists()

    def test_somebody_else_uploaded_under_the_old_name(self, halfway, commit, media_root):  # noqa: F811
        row = halfway(bob=False)
        theirs = store(owner=user("bob"), name=NAME)
        assert theirs.original.name != row.original.name
        commit(let_go)
        assert named(media_root) == [NAME] and theirs.original.read() == b"bytes"


class TestTheRenamingIsFinished:
    def test_no_receipt_before(self, halfway, commit, receipts, media_root):  # noqa: F811
        row = halfway(refuses)
        with refuses():
            commit(collect_released)
        assert receipts() == [] and PendingErasure.objects.count() == 1
        assert not is_nameless(File.objects.get(pk=row.pk)) and deletes_deferred() == 1
        commit(collect_released)
        assert sorted(named(media_root)) == ["b.pdf", f"media-{row.pk}.pdf"]
        assert len(receipts()) == 1 and deletes_deferred() == 0

    @pytest.mark.parametrize("at", ["_nameless_after_commit", "_move_to_nameless", "_drop_old_name"])
    def test_by_the_collection_when_nobody_waits_for_a_receipt(self, at, commit, media_root):  # noqa: F811
        """``user.deleted`` without a correlation id leaves no request open."""
        jane = user("jane")
        row = store(owner=jane, name=NAME)
        hold()
        stops = patch(f"stapel_cdn.erasure.{at}", side_effect=None if "after" in at else Died)
        try:
            with stops:
                commit(in_a_transaction, erase, "account", jane.pk)
        except Died:
            pass
        assert NAME in named(media_root) and not PendingErasure.objects.exists()
        assert File.objects.get().original_filename == f"media-{row.pk}.pdf"  # the row at once
        with patch("stapel_cdn.collection.collector_switch", return_value=False):
            commit(collect_released)
        assert named(media_root) == [f"media-{row.pk}.pdf"]

    def test_a_dry_run_renames_nothing(self, halfway, media_root):  # noqa: F811
        halfway(bob=False)
        collect_released(dry_run=True)
        assert NAME in named(media_root)


class TestAUserRowDeletedDirectly:
    @pytest.mark.parametrize("prefix", list(MODELS))
    def test_the_file_stays_without_their_name(self, prefix, commit, media_root):  # noqa: F811
        jane = user("jane")
        row = store(prefix, owner=jane, name="jane-doe.png")
        hold(ref=f"{prefix}/{HASH}")
        commit(jane.delete)
        row.refresh_from_db()
        assert is_nameless(row) and named(media_root) == [f"media-{row.pk}.png"]
        assert row.original.read() == b"bytes"
        assert "jane" not in json.dumps(type(row).objects.values().get(), default=str)

    def test_a_deletion_that_is_rolled_back_changes_nothing(self, commit, media_root):  # noqa: F811
        jane = user("jane")
        row = store(owner=jane, name=NAME)

        def rolled_back():
            with pytest.raises(RuntimeError), transaction.atomic():
                jane.delete()
                raise RuntimeError

        commit(rolled_back)
        row.refresh_from_db()
        assert row.original_filename == NAME and row.old_name is None
        assert named(media_root) == [NAME]

    def test_the_process_dies_first(self, commit, media_root):  # noqa: F811
        jane = user("jane")
        row = store(owner=jane, name=NAME)
        with patch("stapel_cdn.erasure._nameless_after_commit"):
            commit(jane.delete)
        assert File.objects.get().original_filename == f"media-{row.pk}.pdf"
        commit(collect_released)
        assert named(media_root) == [f"media-{row.pk}.pdf"]

    def test_what_was_proven_before_counts(self, commit, media_root):  # noqa: F811
        """Claimed in Jane's name while she was there, released afterwards."""
        for with_owner in (False, True):
            jane = user("jane")
            store(owner=jane, name=NAME)
            hold(owner=jane)
            pk = jane.pk
            commit(jane.delete)
            assert count_claims() == {"shop/item": {"own": 1}}
            apply_ref_sync("shop", "item", "1", [], [REF], pk)  # sent once more
            commit(apply_ref_sync, "shop", "item", "1", [REF], [], pk if with_owner else None)
            assert collect_released()["objects_removed"] == 0
            assert collect_released(now=later())["objects_removed"] == 1
            assert named(media_root) == []

    def test_released_in_the_name_of_somebody_who_is_there(self, commit):  # noqa: F811
        jane, bob = user("jane"), user("bob")
        store(owner=jane, name=NAME)
        hold(owner=jane)
        commit(jane.delete)
        commit(apply_ref_sync, "shop", "item", "1", [REF], [], bob.pk)
        assert collect_released(now=later())["objects_removed"] == 0

    def test_what_nothing_proves_stays_and_is_listed(self, commit):  # noqa: F811
        jane = user("jane")
        store(owner=jane, name=NAME)
        hold()
        commit(jane.delete)
        commit(let_go)
        assert collect_released(now=later())["objects_removed"] == 0
        assert unowned_files() == [{"ref": REF, "bytes": 5, "holders": [], "renamed": True}]
        out = StringIO()
        call_command("cdn_audit_claims", "--unowned", stdout=out)
        assert f"unowned {REF} bytes=5 holders=- renamed=1" in out.getvalue()
        assert "unowned_files=1" in out.getvalue()


class TestAUserRowDeletedUnderAnEarlierVersion:
    """Its file has the client's name, or a host stored it itself: nothing tells
    the two apart, so the host decides."""

    def test_listed_and_renamed_when_told_to(self, commit, media_root):  # noqa: F811
        row = store(owner=None, name=NAME)
        commit(collect_released, now=later())
        assert named(media_root) == [NAME]
        assert [f["renamed"] for f in unowned_files()] == [False]
        out = StringIO()
        commit(call_command, "cdn_repair_released", "--forget-names", stdout=out)
        assert named(media_root) == [NAME] and "names=1 renamed=0 dry_run=1" in out.getvalue()
        commit(call_command, "cdn_repair_released", "--forget-names", "--apply", stdout=out)
        assert named(media_root) == [f"media-{row.pk}.pdf"]
        assert "names=1 renamed=1 dry_run=0" in out.getvalue()

    def test_not_without_the_option(self, commit, media_root):  # noqa: F811
        store(owner=None, name=NAME)
        commit(call_command, "cdn_repair_released", "--apply", stdout=StringIO())
        assert named(media_root) == [NAME]


def test_a_row_that_is_being_deleted_is_not_renamed(commit, media_root):  # noqa: F811
    row = store(owner=None, name=NAME, deleting_since=timezone.now())
    assert make_nameless(row) is False and named(media_root) == [NAME]


def test_retype_leaves_a_file_that_is_being_renamed(media_root):  # noqa: F811
    store("avatar", owner=None, name="jane.png", refs=["shop/item/1"], old_name="x")
    out = StringIO()
    call_command("retype_images", "--from", "avatar", "--to", "product", "--claimed-by", "shop/item", stdout=out)
    assert Image.objects.get().type == "avatar" and "0 avatar image(s)" in out.getvalue()


def test_what_an_earlier_version_left_marked_is_renamed(commit, media_root):  # noqa: F811
    """0.36.2 kept the name of a file it left with a holder, and noted nothing."""
    row = store(owner=None, name=NAME, refs=["shop/item/1"])
    marks.mark(row, marks.subject_name("account", user("jane").pk))
    commit(collect_released)
    assert named(media_root) == [f"media-{row.pk}.pdf"]


def test_an_original_that_was_replaced_since(commit, media_root):  # noqa: F811
    """The sanitiser stores it under another extension: both names go."""
    from django.core.files.base import ContentFile

    row = store(owner=None, name="jane.pdf")
    before = row.original.storage.save(f"private/file/{HASH}/jane.heic", ContentFile(b"old"))
    File.objects.filter(pk=row.pk).update(old_name=before)
    assert sorted(named(media_root)) == ["jane.heic", "jane.pdf"]
    commit(collect_released)
    assert named(media_root) == [f"media-{row.pk}.pdf"]


def test_marks_are_not_needed(commit, media_root):  # noqa: F811
    row = store(owner=None, name=NAME, old_name="x")
    assert marks.subjects_of(row) == []
    commit(collect_released)
    assert named(media_root) == [f"media-{row.pk}.pdf"]


@pytest.mark.parametrize("name", ["first.pdf", "second.pdf"])
def test_an_upload_that_came_second_leaves_no_file(name, media_root):  # noqa: F811
    """The database refuses its row; the other one is the answer, and nothing
    would name a file it had stored."""
    from django.core.files.base import ContentFile

    from stapel_cdn.ownership import create_media

    bob = user("bob")
    row = store(owner=bob, name="first.pdf")
    with patch.object(OverwriteStorage, "_save") as written, \
            patch.object(OverwriteStorage, "delete") as deleted:
        again = create_media(
            File, file_hash=HASH, original_filename=name, file_extension=".pdf",
            original=ContentFile(b"bytes", name=name), original_size=5, uploaded_by=bob,
        )
    assert not written.called and not deleted.called  # the row is refused before the file is stored
    assert again == row and named(media_root) == ["first.pdf"] and row.original.read() == b"bytes"


@pytest.mark.parametrize("taken", [False, True], ids=["as asked", "under another name"])
def test_the_row_names_the_file_as_it_was_stored(taken, media_root):  # noqa: F811
    from django.core.files.base import ContentFile
    from django.core.files.storage import FileSystemStorage

    from stapel_cdn.ownership import create_media

    never_overwrites = FileSystemStorage.get_available_name
    if taken:
        store(owner=user("jane"), name="cv.pdf")
    with patch.object(OverwriteStorage, "get_available_name", never_overwrites):
        row = create_media(
            File, file_hash=HASH, original_filename="cv.pdf", file_extension=".pdf",
            original=ContentFile(b"bytes", name="cv.pdf"), original_size=5, uploaded_by=user("bob"),
        )
    stored = File.objects.get(pk=row.pk).original
    assert stored.name == row.original.name and stored.read() == b"bytes"
    assert os.path.basename(os.path.dirname(stored.name)) == HASH
    assert (os.path.basename(stored.name) == "cv.pdf") is not taken
