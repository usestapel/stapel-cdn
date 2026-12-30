"""Two collectors at once, and a claim against a collector (Postgres only;
``select_for_update`` is a no-op on SQLite). See test_sweep_race_postgres."""
import os
import threading
import time
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import connection, connections, transaction
from django.utils import timezone

from stapel_cdn import collection, ownership
from stapel_cdn.models import File
from stapel_cdn.services import apply_ref_sync
from stapel_cdn.tests.test_collection import HASH, media_root, released, store, user  # noqa: F401

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(connection.vendor != "postgresql", reason="row locks need Postgres"),
]


def in_threads(*targets):
    results, errors = [], []

    def run(target):
        try:
            results.append(target())
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)
        finally:
            connections.close_all()

    threads = [threading.Thread(target=run, args=(t,)) for t in targets]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert errors == []
    return results


def test_two_collections_delete_every_object_once():
    rows = [released(file_hash=f"{i:064d}") for i in range(12)]
    # Both have read the whole queue before either deletes.
    ready = threading.Barrier(2, timeout=30)
    real = collection._in_batches

    def together(queryset):
        found = list(real(queryset))
        if found:
            ready.wait()
        yield from found

    with patch("stapel_cdn.collection._in_batches", together):
        reports = in_threads(collection.collect_released, collection.collect_released)
    assert sum(r["objects_removed"] for r in reports) == 12
    assert [r["failed"] for r in reports] == [0, 0]
    assert not File.objects.exists()
    assert not any(os.path.exists(r.original.path) for r in rows)


def test_two_owners_rows_collected_at_once_leave_no_file():
    """Each run deletes one row of the pair; the second of them unlinks."""
    one = released(owner=user("a"))
    two = store(owner=user("b"), name="other.pdf")
    long_ago = timezone.now() - timedelta(days=30)
    File.objects.update(
        released_at=long_ago, owner_released_at=long_ago, unreferenced_since=long_ago
    )
    in_threads(collection.collect_released, collection.collect_released)
    assert not File.objects.exists()
    assert not os.path.exists(one.original.path) and not os.path.exists(two.original.path)


def test_a_claim_committed_while_the_collector_waits_keeps_the_object():
    row = released()
    claimed, waiting = threading.Event(), threading.Event()
    real = ownership.lock_sibling_group

    def claimer():
        with transaction.atomic():
            assert apply_ref_sync("chat", "message", "2", [], [f"file/{HASH}"])["added"] == 1
            claimed.set()
            assert waiting.wait(30)

    def gated(*args):
        waiting.set()
        return real(*args)

    def collector():
        assert claimed.wait(30)
        with patch("stapel_cdn.ownership.lock_sibling_group", gated):
            return collection.collect_released()

    reports = [r for r in in_threads(claimer, collector) if r]
    assert reports[0]["objects_removed"] == 0
    row.refresh_from_db()
    assert row.refs == ["chat/message/2"] and os.path.exists(row.original.path)


def test_an_erasure_and_the_release_it_waits_for_at_once():
    """Whichever commits first, the file goes."""
    from stapel_cdn.erasure import erase

    for i in range(10):
        owner = user(f"o{i}")
        file_hash = f"{i:064d}"
        row = released(file_hash=file_hash, owner=owner)
        File.objects.filter(pk=row.pk).update(
            refs=["chat/message/1"], released_at=None, unreferenced_since=None
        )

        def erasure(pk=owner.pk):
            with transaction.atomic():
                erase("account", pk)

        def release(file_hash=file_hash):
            apply_ref_sync("chat", "message", "1", [f"file/{file_hash}"], [])

        in_threads(erasure, release)
        assert not File.objects.filter(pk=row.pk).exists(), i
        assert not os.path.exists(row.original.path), i


def test_the_partial_index_serves_the_queue():
    """One released file among many that were never claimed: with statistics over so
    many rows every other way to it costs many times as much."""
    released()
    long_ago = timezone.now() - timedelta(days=30)
    File.objects.bulk_create(
        File(
            file_hash=f"{i:064x}", original_filename="a.pdf", file_extension=".pdf",
            original=f"none/{i}.pdf", original_size=1, unreferenced_since=long_ago,
        )
        for i in range(5000)
    )
    with connection.cursor() as cursor:
        cursor.execute("ANALYZE cdn_file")
    queue = File.objects.filter(collection.released_q())
    assert queue.count() == 1
    assert "cdn_file_released" in queue.explain()


def test_an_entity_erasure_keeps_a_claim_that_lands_while_it_reads():
    """The references are edited on the locked row, not on the one read first."""
    from stapel_cdn import erasure

    for others, survivors in (([], ["chat/message/2"]), (["rec/other/1"], ["chat/message/2", "rec/other/1"])):
        File.objects.all().delete()
        row = store()
        File.objects.update(refs=["rec/recording/9", *others], unreferenced_since=None)
        read, claimed = threading.Event(), threading.Event()
        real = erasure._matches

        def slow(*args):
            found = real(*args)
            if found and not read.is_set():
                read.set()
                claimed.wait(20)
            return found

        def claim_it():
            read.wait(20)
            apply_ref_sync("chat", "message", "2", [], [f"file/{HASH}"])
            claimed.set()

        with patch("stapel_cdn.erasure._matches", slow):
            in_threads(lambda: erasure.erase("recording", "9") or {}, claim_it)
        row.refresh_from_db()
        assert sorted(row.refs) == survivors and os.path.exists(row.original.path)


def test_no_row_without_its_file_under_deadlocks():
    """Erasures in core's kind of transaction against claims, releases and
    collectors that lock the same groups in other orders. Some of them deadlock
    and are rolled back; no row may come back without its file."""
    import random

    from django.db import OperationalError

    from stapel_cdn.erasure import erase

    rolled_back = 0
    for round_ in range(12):
        File.objects.all().delete()
        users = [user(f"r{round_}-{i}") for i in range(4)]
        hashes = [f"{round_:032d}{i:032d}" for i in range(6)]
        for i, digest in enumerate(hashes):
            for n, owner in enumerate(users):
                store(file_hash=digest, owner=owner, name=f"o{n}-{i}.pdf", data=digest.encode())
        long_ago = timezone.now() - timedelta(days=30)
        File.objects.update(
            released_at=long_ago, owner_released_at=long_ago, unreferenced_since=long_ago
        )
        errors = []

        def attempt(call):
            for _ in range(6):
                try:
                    return call()
                except OperationalError as exc:
                    errors.append(exc)

        def claimer(seed):
            rnd = random.Random(round_ * 10 + seed)
            for i in range(10):
                refs = [f"file/{h}" for h in rnd.sample(hashes, 2)]
                attempt(lambda: apply_ref_sync("chat", "message", f"{seed}-{i}", [], refs))
                if i % 2:
                    attempt(lambda: apply_ref_sync("chat", "message", f"{seed}-{i}", refs, []))
            return True

        def eraser(owner):
            def go():
                with transaction.atomic():
                    erase("account", owner.pk)
            attempt(go)
            return True

        in_threads(
            *(lambda s=s: claimer(s) for s in range(3)),
            *(lambda o=o: eraser(o) for o in users[:2]),
            lambda: attempt(collection.collect_released),
        )
        rolled_back += len(errors)
        missing = [r.pk for r in File.objects.all() if not os.path.exists(r.original.path)]
        assert missing == [], (round_, rolled_back)


def _upload(owner, name="late.pdf"):
    from django.core.files.base import ContentFile

    return ownership.create_media(
        File, file_hash=HASH, original_filename=name, file_extension=".pdf",
        original=ContentFile(b"bytes", name=name), original_size=5, uploaded_by=owner,
    )


@pytest.mark.parametrize("first", ["claim", "upload"])
def test_an_ownerless_claim_and_an_upload_of_the_same_bytes_at_once(first):
    """Whichever commits first, the claim holds the new upload."""
    from stapel_cdn.services import sweep_unclaimed

    store(owner=user("a"))
    late = user("late")
    moves = {
        "claim": lambda: apply_ref_sync("chat", "message", "1", [], [f"file/{HASH}"]),
        "upload": lambda: _upload(late),
    }
    done = threading.Event()

    def one():
        with transaction.atomic():
            moves[first]()
            done.set()
            time.sleep(1)  # the other one waits for the lock meanwhile

    def other():
        assert done.wait(30)
        moves["upload" if first == "claim" else "claim"]()

    in_threads(one, other)
    later = timezone.now() + timedelta(days=400)
    collection.collect_released(now=later)
    sweep_unclaimed(now=later)
    assert [row.refs for row in File.objects.order_by("pk")] == [["chat/message/1"]] * 2


def test_an_account_erasure_and_the_release_of_an_ownerless_claim_at_once():
    """Whichever commits first, nothing is left."""
    from stapel_cdn.erasure import erase

    for i in range(10):
        owner = user(f"n{i}")
        file_hash = f"{i:064d}"
        row = store(file_hash=file_hash, owner=owner)
        apply_ref_sync("chat", "message", str(i), [], [f"file/{file_hash}"])
        in_threads(
            lambda: erase("account", owner.pk),
            lambda: apply_ref_sync("chat", "message", str(i), [f"file/{file_hash}"], []),
        )
        assert not File.objects.filter(file_hash=file_hash).exists()
        folder = os.path.dirname(row.original.path)
        assert not os.path.isdir(folder) or os.listdir(folder) == []


class Race:
    """Two moves on two connections. ``lead`` stops where ``at`` is called, with
    whatever locks it has, until ``rival`` has either finished or waits for a
    lock in the database; then it goes on. Nothing is timed."""

    def __init__(self, at, call=1):
        self.target, self.name = at.rsplit(".", 1)
        self.call = call
        self.lead, self.reached = None, threading.Event()
        self.rival_was = None

    def _stop(self, real, rival, seen):
        def stopped(*args, **kwargs):
            if threading.current_thread() is self.lead:
                seen.append(1)
                if len(seen) == self.call:
                    self.reached.set()
                    self.rival_was = self._until_it_waits_or_ends(rival)
            return real(*args, **kwargs)

        return stopped

    def _until_it_waits_or_ends(self, rival):
        for _ in range(3000):
            if rival["done"].wait(0.01):
                return "done"
            if rival.get("pid"):
                with connection.cursor() as cursor:
                    cursor.execute("SELECT 1 FROM pg_locks WHERE pid = %s AND NOT granted", [rival["pid"]])
                    if cursor.fetchone():
                        return "waits"
        raise AssertionError("the rival neither waits nor ends")

    def run(self, lead_move, rival_move, together=False):
        """``together``: the rival starts at once; its move waits for ``reached``."""
        import importlib

        module = importlib.import_module(self.target)
        rival, answers = {"done": threading.Event()}, {}

        def leads():
            self.lead = threading.current_thread()
            try:
                answers["lead"] = lead_move()
            finally:
                self.reached.set()

        def follows():
            assert together or self.reached.wait(60)
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                rival["pid"] = cursor.fetchone()[0]
            try:
                answers["rival"] = rival_move()
            finally:
                rival["done"].set()

        real = getattr(module, self.name)
        with patch.object(module, self.name, self._stop(real, rival, [])):
            in_threads(leads, follows)
        assert self.rival_was, f"{self.name} was not reached"
        return answers["lead"], answers["rival"]


def _claim_of_b():
    return apply_ref_sync("chat", "message", "1", [], [f"file/{HASH}"])


@pytest.mark.parametrize("own_claim", [False, True], ids=["unclaimed", "claimed by its uploader"])
@pytest.mark.parametrize("first", ["closing", "claim"])
def test_an_account_closes_while_somebody_claims_its_file(first, own_claim):
    """The claim is refused or the file is there for it; never taken and lost."""
    from stapel_cdn.erasure import erase, is_nameless

    owner = user("a")
    row = store(owner=owner, name="a-private.pdf")
    if own_claim:
        apply_ref_sync("shop", "item", "1", [], [f"file/{HASH}"], owner.pk)

    def closing():
        return erase("account", owner.pk)

    if first == "closing":
        at = "stapel_cdn.marks.holding" if own_claim else "stapel_cdn.storage_identity.unverified"
        race = Race(at)
        _, claimed = race.run(closing, _claim_of_b)
    else:
        race = Race("stapel_cdn.claims.ownerless")
        claimed, _ = race.run(_claim_of_b, closing)
    collection.collect_released()
    left = File.objects.filter(pk=row.pk).first()
    assert (claimed["added"] == 1) is (left is not None) is (claimed["errors"] == [])
    if left is not None:
        assert left.refs == ["chat/message/1"] and left.uploaded_by_id is None and is_nameless(left)
        assert left.original.read() == b"bytes"
    else:
        assert not os.path.exists(row.original.path)
    assert (left is None) is (first == "closing")
    assert race.rival_was == "waits"


def test_two_accounts_over_the_same_bytes_close_at_once():
    """Both are marked before either lets go, and somebody's claim is on both
    rows: exactly one stays for it, and it is nobody's."""
    from stapel_cdn import gdpr
    from stapel_cdn.erasure import erase, is_nameless

    one, two = user("a"), user("b")
    store(owner=one, name="a-private.pdf")
    store(owner=two, name="b-private.pdf")
    _claim_of_b()
    race = Race("stapel_cdn.marks.holding")
    both = threading.Barrier(2, timeout=60)
    real = gdpr.CDNGDPRProvider.purge_unreferenced

    def marked(self, *args):
        both.wait()
        if threading.current_thread() is not race.lead:
            assert race.reached.wait(60)
        return real(self, *args)

    with patch.object(gdpr.CDNGDPRProvider, "purge_unreferenced", marked):
        race.run(lambda: erase("account", one.pk), lambda: erase("account", two.pk), together=True)
    collection.collect_released()
    (left,) = File.objects.all()
    assert left.uploaded_by_id is None and left.refs == ["chat/message/1"] and is_nameless(left)
    assert left.original.read() == b"bytes"
    assert os.listdir(os.path.dirname(left.original.path)) == [f"media-{left.pk}.pdf"]
    assert race.rival_was == "waits"


@pytest.mark.parametrize("name", ["cv.pdf", "late.pdf"], ids=["same name", "another name"])
@pytest.mark.parametrize("at,call,rival_was", [
    ("stapel_cdn.erasure._unlink", 1, "waits"),
    # Between the two transactions of a deletion nothing is locked.
    ("stapel_cdn.ownership.lock_sibling_group", 2, "done"),
    ("stapel_cdn.claims.spread", 1, "waits"),
], ids=["during the unlink", "before the second transaction", "upload first"])
def test_an_upload_while_the_last_row_over_the_bytes_is_deleted(at, call, rival_was, name):
    gone, late = released(owner=user("a")), user("late")
    race = Race(at, call)
    if at.endswith("spread"):
        race.run(lambda: _upload(late, name).pk, collection.collect_released)
    else:
        race.run(collection.collect_released, lambda: _upload(late, name).pk)
    (left,) = File.objects.all()
    assert left.pk != gone.pk and left.uploaded_by == late
    assert left.original.read() == b"bytes"
    assert os.listdir(os.path.dirname(left.original.path)) == [name]
    assert race.rival_was == rival_was


@pytest.mark.parametrize("call", [1, 2], ids=["before the copy", "between its two steps"])
@pytest.mark.parametrize("ends", ["released", "declared"])
def test_an_upload_and_the_end_of_the_claim_while_a_file_is_renamed(call, ends):
    """The row goes in the middle of the renaming, and the old name with it."""
    from stapel_cdn.erasure import erase

    owner, late = user("a"), user("late")
    row = store(owner=owner, name="a-private.pdf")
    _claim_of_b()

    def rival():
        _upload(late)
        old, new = ([f"file/{HASH}"], []) if ends == "released" else ([], [f"file/{HASH}"])
        return apply_ref_sync("chat", "message", "1", old, new, late.pk)

    race = Race("stapel_cdn.erasure._locked_nameless", call)
    race.run(lambda: erase("account", owner.pk), rival)
    collection.collect_released()
    assert not File.objects.filter(pk=row.pk).exists()
    assert os.listdir(os.path.dirname(row.original.path)) == ["late.pdf"]
    assert race.rival_was == "done"


def test_a_refused_upload_touches_no_file_of_an_upload_not_yet_committed():
    """Two uploads of one person at once, and somebody else's under the name of the
    refused one, stored and not committed."""
    one, other = user("a"), user("c")
    waiting, stored = threading.Event(), threading.Event()
    refused_waits, go = threading.Event(), threading.Event()

    def not_committed_yet(owner, name, there, until):
        with transaction.atomic():
            pk = _upload(owner, name).pk
            there.set()
            assert until.wait(60)
        return pk

    def refused():
        assert stored.wait(60) and waiting.wait(60)
        refused_waits.set()
        pk = _upload(one, "y.pdf").pk
        go.set()  # it is through; only now the other one commits
        return pk

    def first():
        with transaction.atomic():
            pk = _upload(one, "x.pdf").pk
            waiting.set()
            assert refused_waits.wait(60)
            time.sleep(0.5)  # the second upload waits for this one's commit
        return pk

    pks = in_threads(lambda: not_committed_yet(other, "y.pdf", stored, go), first, refused)
    assert len(set(pks)) == 2 == File.objects.count()
    for row in File.objects.all():
        assert row.original.read() == b"bytes"
    assert sorted(os.listdir(os.path.dirname(row.original.path))) == ["x.pdf", "y.pdf"]
