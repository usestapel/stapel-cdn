"""Processes at once over one storage (Postgres only; see test_collection_postgres)."""
import os
import threading
from unittest.mock import patch

import pytest
from django.db import connection, transaction

from stapel_cdn import collection, leftovers
from stapel_cdn.models import File, PendingErasure, StorageIdentity
from stapel_cdn.ownership import create_media
from stapel_cdn.storage import cdn_storage
from stapel_cdn.storage_identity import state
from stapel_cdn.tests.test_collection import HASH, files_under, media_root, store, user  # noqa: F401
from stapel_cdn.tests.test_collection_postgres import in_threads
from stapel_cdn.tests.test_marks import ask

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(connection.vendor != "postgresql", reason="row locks need Postgres"),
]


def test_two_processes_write_one_marker():
    for _ in range(10):
        with patch("stapel_cdn.storage_identity.after_upload"):
            store()
        StorageIdentity.objects.all().delete()
        if cdn_storage.exists(".stapel-cdn-storage"):
            cdn_storage.delete(".stapel-cdn-storage")
        ready = threading.Barrier(4, timeout=30)

        def look():
            ready.wait()
            return state(cdn_storage)

        assert in_threads(*[look] * 4) == ["verified"] * 4
        assert state(cdn_storage) == "verified" and StorageIdentity.objects.count() == 1
        File.objects.all().delete()


@pytest.mark.parametrize("asked_again", [False, True])
def test_two_workers_finish_a_deferred_erasure_with_one_receipt(
    settings, media_root, tmp_path, asked_again,  # noqa: F811
):
    owner = user()
    rows = [store(file_hash=f"{i:064d}", owner=owner) for i in range(8)]
    with patch("stapel_core.comm.emit") as emit:
        def receipts():
            return [c.args[1] for c in emit.call_args_list if c.args[0] == "gdpr.section.erased"]

        settings.MEDIA_ROOT = str(tmp_path / "elsewhere")
        ask(owner)
        assert File.objects.count() == 8 and receipts() == []
        assert collection.deletes_deferred() == 8
        settings.MEDIA_ROOT = str(media_root)
        ready = threading.Barrier(2 + asked_again, timeout=30)

        def work(call):
            def go():
                ready.wait()
                return call()
            return go

        in_threads(
            work(collection.collect_released), work(collection.collect_released),
            *([work(lambda: ask(owner))] if asked_again else []),
        )
        collection.collect_released()
        assert not File.objects.exists() and files_under(media_root) == []
        first, *more = receipts()
        # A request that is repeated after the end is answered again, by core,
        # under the same receipt id.
        assert len(more) <= asked_again
        assert {r["receipt_id"] for r in more} <= {first["receipt_id"]}
        if not asked_again:
            assert first["counts"]["objects_removed"] == len(rows)
        assert not PendingErasure.objects.exists()


def test_an_upload_and_the_removal_of_its_leftover_directory(media_root):  # noqa: F811
    """Whichever is first, a row never ends up without its file."""
    import time

    from django.core.files.base import ContentFile

    store(file_hash="1" * 64)
    assert state(cdn_storage) == "verified"
    for i in range(25):
        digest = f"{i:063d}a"
        home = media_root / "private" / "file" / digest
        home.mkdir(parents=True)
        (home / "old.pdf").write_bytes(b"old")
        long_ago = time.time() - 7 * 86400
        os.utime(home / "old.pdf", (long_ago, long_ago))
        os.utime(home, (long_ago, long_ago))
        ready = threading.Barrier(2, timeout=30)

        def upload(digest=digest):
            ready.wait()
            for _ in range(5):
                try:
                    with transaction.atomic():
                        return create_media(
                            File, original=ContentFile(b"new", name="new.pdf"), file_hash=digest,
                            original_filename="new.pdf", file_extension=".pdf", original_size=3,
                        )
                except FileNotFoundError:
                    continue  # its directory was renamed between mkdir and open

        def clean():
            ready.wait()
            return leftovers.scan(delete=True)

        in_threads(upload, clean)
        row = File.objects.get(file_hash=digest)
        assert os.path.exists(row.original.path), i
    assert HASH not in str(files_under(media_root))
