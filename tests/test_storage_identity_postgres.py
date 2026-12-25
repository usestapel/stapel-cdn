"""Processes at once over one storage (Postgres only; see test_collection_postgres)."""
import os
import threading
import time
from contextlib import contextmanager
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import CommandError, call_command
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
        cdn_storage.delete("private/.stapel-cdn-storage")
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
            return leftovers.scan(delete=True, sole_database=True, allow_majority=True)

        in_threads(upload, clean)
        row = File.objects.get(file_hash=digest)
        assert os.path.exists(row.original.path), i
    assert HASH not in str(files_under(media_root))


@contextmanager
def another_database():
    """The same code over a second database, as another deployment has it."""
    name, other = connection.settings_dict["NAME"], f"{connection.settings_dict['NAME']}_other"

    def use(database):
        connection.close()
        connection.settings_dict["NAME"] = database

    with connection._nodb_cursor() as cursor:
        connection.close()
        cursor.execute(f'DROP DATABASE IF EXISTS "{other}"')
        cursor.execute(f'CREATE DATABASE "{other}" TEMPLATE "{name}"')
    try:
        use(other)
        yield
    finally:
        use(name)
        with connection._nodb_cursor() as cursor:
            cursor.execute(f'DROP DATABASE "{other}"')


def test_two_databases_on_one_volume(media_root):  # noqa: F811
    def age_all():
        long_ago = time.time() - 7 * 86400
        for root, _dirs, names in os.walk(media_root):
            for path in [root, *(os.path.join(root, n) for n in names)]:
                os.utime(path, (long_ago, long_ago))

    def audit(*args):
        call_command("cdn_audit_orphans", "--claims-since", "2020-01-01T00:00:00Z", *args, stdout=StringIO())

    for i in range(6):
        store(file_hash=f"{i:064d}")
    assert state(cdn_storage) == "verified"
    marker = (media_root / "private" / ".stapel-cdn-storage").read_text()
    ours = files_under(media_root)
    with another_database():
        File.objects.all().delete()
        StorageIdentity.objects.all().delete()
        for i in range(10, 12):
            store(file_hash=f"{i:064d}")
        age_all()
        assert state(cdn_storage) == "unadopted" and not StorageIdentity.objects.exists()
        for flags in ((), ("--sole-database", "--allow-majority")):
            with pytest.raises(CommandError, match="storage_not_verified"):
                audit("--delete-rowless", *flags)
        call_command("cdn_probe_storage", "--adopt", stdout=StringIO())
        with pytest.raises(CommandError, match="--sole-database"):
            audit("--delete-rowless")
    assert set(ours) <= set(files_under(media_root)) and File.objects.count() == 6
    assert (media_root / "private" / ".stapel-cdn-storage").read_text() == marker
    assert state(cdn_storage) == "verified"
    everything = files_under(media_root)
    with pytest.raises(CommandError, match="--sole-database"):  # it made the marker, all the same
        audit("--delete-rowless")
    assert files_under(media_root) == everything and len(everything) == 8
