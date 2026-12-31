"""Uploads of bytes that have no row yet, beside each other and beside an erasure, and
who takes several contents at once (Postgres only). Who comes first is decided by the locks: a step begins when the
one before it has ended or waits for a lock."""
import hashlib
import os
import threading

import pytest
from django.core.files.storage import filesystem
from django.db import connection, transaction
from django.db.models.signals import post_delete, pre_save

from stapel_cdn import erasure, ownership, video_place
from stapel_cdn.actions import handle_user_merged
from stapel_cdn.models import Audio, File, Image, Video
from stapel_cdn.ownership import lock_sibling_group
from stapel_cdn.services import VideoProcessingService, apply_ref_sync
from stapel_cdn.tests.test_collection import store
from stapel_cdn.tests.test_video_place import ann, bob, clip, media_root, upload  # noqa: F401
from stapel_cdn.tests.test_user_merged import _event

REAL_VIDEOS = True  # conftest.py
pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(connection.vendor != "postgresql", reason="row locks need Postgres"),
]


class Step(threading.Thread):
    """``act`` in a thread; :meth:`settled` returns when it has ended or waits for a lock."""

    def __init__(self, act):
        super().__init__(daemon=True)
        self.act, self.answer, self.error = act, None, None
        self.known, self.pid = threading.Event(), None
        self.start()

    def run(self):
        try:
            with connection.cursor() as cursor:
                cursor.execute("select pg_backend_pid()")
                self.pid = cursor.fetchone()[0]
            self.known.set()
            self.answer = self.act()
        except BaseException as exc:  # reported by result()
            self.error = exc
        finally:
            connection.close()

    def settled(self):
        assert self.known.wait(30)
        for _ in range(6000):
            if not self.is_alive():
                return self
            with connection.cursor() as cursor:
                cursor.execute("select cardinality(pg_blocking_pids(%s))", [self.pid])
                if cursor.fetchone()[0]:
                    return self
            self.join(0.01)
        raise AssertionError("neither ended nor waiting for a lock")

    def result(self):
        self.join(60)
        assert not self.is_alive()
        if self.error:
            raise self.error
        return self.answer


class Pause:
    """Stops the first call after ``passed`` others until :attr:`go` is set."""

    def __init__(self, real, passed=0):
        self.real, self.first = real, threading.Semaphore(passed + 1)
        self.passed = passed
        self.reached, self.go = threading.Event(), threading.Event()

    def __call__(self, *args, **kwargs):
        if self.first.acquire(blocking=False):
            self.passed -= 1
            if self.passed >= 0:
                return self.real(*args, **kwargs)
            self.reached.set()
            assert self.go.wait(60)
        return self.real(*args, **kwargs)


def paused_upload(monkeypatch, where, who, data):
    """An upload whose directory or whose row is written, and nothing is committed."""
    if where == "directory":
        pause = Pause(filesystem.os.open)
        monkeypatch.setattr(filesystem, "os", _OsWith(pause))
    else:
        pause = Pause(VideoProcessingService._write_poster)
        monkeypatch.setattr(VideoProcessingService, "_write_poster", pause)
    step = Step(lambda: upload(who, data, "ann.mp4"))
    assert pause.reached.wait(60)
    return step, pause


class _OsWith:
    def __init__(self, open_):
        self.open = open_

    def __getattr__(self, name):
        return getattr(os, name)


def originals(root):
    return sorted(p.name for p in root.rglob("*.mp4"))


def test_three_uploads_of_new_bytes_do_not_deadlock(media_root, ann, bob, clip, monkeypatch):  # noqa: F811
    first, pause = paused_upload(monkeypatch, "row", ann, clip)
    others = [Step(lambda: upload(bob, clip, "bob.mp4")).settled()]
    others.append(Step(lambda: upload(ann, clip, "again.mp4")).settled())
    pause.go.set()
    answers = [step.result().status_code for step in (first, *others)]
    assert all(code in (200, 201) for code in answers), answers
    assert Video.objects.count() == 2
    assert originals(media_root) == ["ann.mp4", "bob.mp4"]


@pytest.mark.parametrize("where", ["directory", "row"])
def test_an_erasure_leaves_the_file_of_an_upload_that_is_not_committed(
    media_root, ann, bob, clip, monkeypatch, where,  # noqa: F811
):
    first, pause = paused_upload(monkeypatch, where, ann, clip)

    def comes_and_goes():
        assert upload(bob, clip, "bob.mp4").status_code == 201
        erasure.erase_account(bob.pk)

    other = Step(comes_and_goes).settled()
    pause.go.set()
    assert first.result().status_code == 201
    other.result()
    row = Video.objects.get()
    assert row.uploaded_by == ann and os.path.exists(row.original.path)
    assert originals(media_root) == ["ann.mp4"]


@pytest.mark.parametrize("where", ["directory", "row"])
def test_a_failed_upload_leaves_the_file_of_one_that_is_not_committed(
    media_root, ann, clip, monkeypatch, where,  # noqa: F811
):
    first, pause = paused_upload(monkeypatch, where, ann, clip)
    file_hash = hashlib.sha256(clip).hexdigest()
    other = Step(lambda: video_place.forget_failed_upload(file_hash)).settled()
    pause.go.set()
    assert first.result().status_code == 201
    other.result()
    assert os.path.exists(Video.objects.get().original.path)


@pytest.mark.parametrize("model,kind", [(Image, "avatar"), (Video, None), (File, None), (Audio, None)])
def test_a_content_without_rows_is_taken_by_one(model, kind):
    seen = []
    for signal in (pre_save, post_delete):
        signal.connect(lambda **kw: seen.append(kw["instance"]), sender=model, weak=False, dispatch_uid="seen")

    def take():
        with transaction.atomic():
            return lock_sibling_group(model, "a" * 64, kind)

    try:
        with transaction.atomic():
            assert take() == []
            other = Step(take).settled()
            assert other.is_alive()
            with transaction.atomic():  # another content is free
                assert lock_sibling_group(model, "b" * 64, kind) == []
        assert other.result() == []
    finally:
        for signal in (pre_save, post_delete):
            signal.disconnect(sender=model, dispatch_uid="seen")
    assert seen == [] and not model.objects.exists()


def test_who_waited_for_a_content_locks_the_row_made_meanwhile():
    with transaction.atomic():
        assert lock_sibling_group(File, "a" * 64) == []

        def take():
            with transaction.atomic():
                return [row.pk for row in lock_sibling_group(File, "a" * 64)]

        other = Step(take).settled()
        row = File.objects.create(
            file_hash="a" * 64, original_filename="a.pdf", file_extension=".pdf", original_size=1,
        )
    assert other.result() == [row.pk]


def test_who_waited_for_a_content_and_found_rows_leaves_its_place_free(ann):  # noqa: F811
    """Else the maker of a public copy, who holds the rows, would wait for the waiter."""
    taken, go = threading.Event(), threading.Event()
    row = {"file_hash": "a" * 64, "original_filename": "a.pdf", "file_extension": ".pdf", "original_size": 1}

    def take():
        with transaction.atomic():
            lock_sibling_group(File, "a" * 64)
            taken.set()
            assert go.wait(60)

    with transaction.atomic():
        assert lock_sibling_group(File, "a" * 64) == []
        waiter = Step(take).settled()
        File.objects.create(uploaded_by=ann, **row)
    assert taken.wait(60)
    copy = Step(lambda: File.objects.create(**row)).settled()
    waits = copy.is_alive()
    go.set()
    waiter.result(), copy.result()
    assert not waits


@pytest.mark.parametrize("act", ["merge", "account", "entity"])
def test_several_contents_are_taken_in_one_order(ann, bob, monkeypatch, act):  # noqa: F811
    one, two = "1" * 64, "2" * 64
    store(file_hash=one, owner=bob)
    store(file_hash=two, owner=bob)
    # The content of the higher first rows comes first in the walk over Ann's rows.
    for file_hash in ((two, one) if act == "account" else (one, two)):
        store(file_hash=file_hash, owner=ann, refs=["shop/item/1"], declared_claims={"shop/item/1": True})
    acts = {
        "merge": lambda: handle_user_merged(_event(from_user_id=str(ann.pk), into_user_id=str(bob.pk))),
        "account": lambda: erasure.erase("account", ann.pk),
        "entity": lambda: erasure.erase_entity("item", "1"),
    }
    pause = Pause(ownership.lock_sibling_group, passed=1)
    monkeypatch.setattr(ownership, "lock_sibling_group", pause)

    def in_one_transaction():
        with transaction.atomic():
            acts[act]()

    first = Step(in_one_transaction)
    assert pause.reached.wait(60) or first.result()
    claim = Step(lambda: apply_ref_sync(
        "chat", "message", "1", [], [f"file/{one}", f"file/{two}"])).settled()
    pause.go.set()
    first.result()
    assert claim.result()["errors"] == []
    left = File.objects.exclude(refs=[])
    assert {row.file_hash for row in left if "chat/message/1" in row.refs} == {one, two}


def test_a_claim_that_waited_for_a_deleted_row_finds_the_new_one(ann, bob):  # noqa: F811
    old = store(owner=ann)
    with transaction.atomic():
        assert lock_sibling_group(File, old.file_hash)
        claim = Step(lambda: apply_ref_sync(
            "chat", "message", "1", [], [f"file/{old.file_hash}"])).settled()
        File.objects.filter(pk=old.pk).delete()
        new = store(owner=bob)
    assert claim.result() == {"added": 1, "removed": 0, "errors": []}
    new.refresh_from_db()
    assert new.refs == ["chat/message/1"]
