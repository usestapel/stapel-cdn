"""The strip command next to live traffic (Postgres only: real row locks).

Run with ``STAPEL_TEST_PG_HOST=localhost`` (see ``conftest._test_database``).
"""
import importlib
import threading
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection, connections, transaction

from stapel_cdn import geostrip
from stapel_cdn.models import Image
from stapel_cdn.ownership import create_media, lock_sibling_group
from stapel_cdn.services import ImageProcessingService
from stapel_cdn.tests.test_strip_location import (  # noqa: F401 -- fixture
    _legacy,
    _media,
    assert_no_location,
    jpeg_with_gps,
)

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(connection.vendor != "postgresql", reason="row locks need Postgres"),
]


def _run():
    out = StringIO()
    call_command("cdn_strip_location_metadata", stdout=out, stderr=out)
    return out.getvalue()


def _threads(*jobs):
    errors = []

    def guarded(job):
        try:
            job()
        except BaseException as exc:  # reported below
            errors.append(exc)
        finally:
            connections.close_all()

    threads = [threading.Thread(target=guarded, args=(job,)) for job in jobs]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(120)
    assert not any(t.is_alive() for t in threads), "deadlock"
    assert not errors, errors


@pytest.mark.parametrize("step", ["decode", "render"])
def test_no_lock_is_held_while_it_works(settings, step):
    """Mid-decode and mid-render, the group's own rows can be locked at once,
    and an upload of the same bytes completes."""
    from stapel_core.django.users.models import User

    data = jpeg_with_gps(size=(64, 48))
    image = _legacy(data, "p.jpg")
    settings.STAPEL_CDN = dict(settings.STAPEL_CDN)
    other = User.objects.create_user(username="o", email="o@example.com", password="x-pass-123")
    working, uploaded = threading.Event(), threading.Event()
    target = (geostrip, "metadata_fields") if step == "decode" else (ImageProcessingService, "process_image")
    real = getattr(*target)

    def paused(*args):
        working.set()
        assert uploaded.wait(60)
        return real(*args)

    def upload():
        assert working.wait(60)
        try:
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '2s'")
                lock_sibling_group(Image, image.file_hash, "avatar")
            create_media(
                Image, file_hash=image.file_hash, type="avatar", original_filename="q.jpg",
                original=SimpleUploadedFile("q.jpg", data), original_size=len(data), uploaded_by=other,
            )
        finally:
            uploaded.set()

    output = []
    with patch("stapel_cdn.tasks.process_image_async"), patch.object(*target, paused):
        _threads(lambda: output.append(_run()), upload)
    assert "failed=0" in output[0]
    for row in Image.objects.all():
        with open(row.original.path, "rb") as handle:
            assert_no_location(handle.read())
        assert row.location_stripped_at is not None


def test_two_runs_share_the_queue():
    for n in range(4):
        _legacy(jpeg_with_gps(size=(40 + n, 30)), f"{n}.jpg")
    seen = []
    real = geostrip.sanitize_image

    def counted(data, **kwargs):
        seen.append(len(data))
        return real(data, **kwargs)

    with patch.object(geostrip, "sanitize_image", counted):
        _threads(_run, _run)
    assert len(seen) == 4
    assert not Image.objects.filter(location_stripped_at__isnull=True).exists()


def test_the_index_is_built_concurrently_and_again_after_an_interrupted_build():
    """The migration's own operation, over an index an interrupted build left invalid."""
    from django.apps import apps
    from django.db.migrations.state import ProjectState

    migration = importlib.import_module("stapel_cdn.migrations.0014_location_strip_queue_indexes")
    operation = migration.Migration.operations[0]
    assert migration.Migration.atomic is False
    state = ProjectState.from_apps(apps)

    def build():
        with connection.schema_editor(atomic=False) as editor:
            operation.database_forwards("cdn", editor, state, state)

    def valid():
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass('cdn_image_unstripped')"
            )
            return [row[0] for row in cursor.fetchall()]

    with connection.cursor() as cursor:
        cursor.execute("UPDATE pg_index SET indisvalid = false WHERE indexrelid = 'cdn_image_unstripped'::regclass")
    assert valid() == [False]
    build()
    assert valid() == [True]
    with connection.schema_editor(atomic=False) as editor:
        operation.database_backwards("cdn", editor, state, state)
    assert valid() == []
    with connection.schema_editor(atomic=False, collect_sql=True) as editor:
        operation.database_forwards("cdn", editor, state, state)
    assert any("CREATE INDEX CONCURRENTLY" in line for line in editor.collected_sql)
    build()
