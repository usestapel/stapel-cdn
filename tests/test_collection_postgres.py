"""Two collectors at once, and a claim against a collector (Postgres only;
``select_for_update`` is a no-op on SQLite). See test_sweep_race_postgres."""
import os
import threading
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
    long_ago = timezone.now() - timedelta(days=30)  # claims land on the oldest row only
    File.objects.update(released_at=long_ago, unreferenced_since=long_ago)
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
    """Whichever commits first, the file goes and nothing is left to wait for."""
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
    released()
    File.objects.filter(refs=[]).update(unreferenced_since=timezone.now() - timedelta(days=30))
    with connection.cursor() as cursor:
        cursor.execute("SET enable_seqscan = off")
        plan = File.objects.filter(collection.released_q()).explain()
        cursor.execute("RESET enable_seqscan")
    assert "cdn_file_released" in plan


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
        File.objects.update(released_at=long_ago, unreferenced_since=long_ago)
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
