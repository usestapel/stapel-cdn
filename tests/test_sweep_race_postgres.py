"""The sweep's unlink versus an upload of the same bytes (Postgres only).

``erasure._destroy`` decides "no other row holds this blob" and then unlinks it;
the storage overwrites in place, so an upload of identical bytes that lands
between the decision and the unlink leaves a live row without a file. The fix
is a row lock on the ``(model, type, hash)`` group that both sides take, which
SQLite cannot exercise (``select_for_update`` is a no-op there). Run with
``STAPEL_TEST_PG_HOST=localhost`` (see ``conftest._test_database``).
"""
import threading
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.files.base import ContentFile
from django.db import connection, connections
from django.utils import timezone

from stapel_cdn import ownership
from stapel_cdn.models import File
from stapel_cdn.ownership import create_media
from stapel_cdn.services import sweep_unclaimed

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(
        connection.vendor != "postgresql", reason="row locks need Postgres"
    ),
]

HASH = "e" * 64
BYTES = b"the same bytes, twice"


def _stale_row(owner=None):
    row = File.objects.create(
        file_hash=HASH, original_filename="d.bin", file_extension=".bin",
        original=ContentFile(BYTES, name="d.bin"), original_size=len(BYTES),
        refs=[], uploaded_by=owner,
    )
    File.objects.filter(pk=row.pk).update(
        unreferenced_since=timezone.now() - timedelta(days=30)
    )
    return row


def test_an_upload_between_the_decision_and_the_unlink_keeps_its_file():
    from django.contrib.auth import get_user_model

    other = get_user_model().objects.create_user(
        username="up", email="up@x.example", password="x"
    )
    row = _stale_row()
    path = row.original.path

    decided = threading.Event()
    go = threading.Event()
    real = ownership.shared_binary_exists
    errors: list[BaseException] = []

    def gated(instance):
        answer = real(instance)
        decided.set()          # the sweep has decided "nobody else holds it"
        go.wait(10)
        return answer

    def sweeper():
        try:
            with patch("stapel_cdn.ownership.shared_binary_exists", gated):
                sweep_unclaimed()
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)
        finally:
            connections.close_all()

    def uploader():
        try:
            create_media(
                File, file_hash=HASH, original_filename="d.bin",
                file_extension=".bin",
                original=ContentFile(BYTES, name="d.bin"),
                original_size=len(BYTES), uploaded_by=other,
            )
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)
        finally:
            connections.close_all()

    t1 = threading.Thread(target=sweeper)
    t1.start()
    assert decided.wait(10)
    t2 = threading.Thread(target=uploader)
    t2.start()
    t2.join(1.5)               # unlocked: done already; locked: still waiting
    go.set()
    t1.join(15)
    t2.join(15)

    assert not errors, errors
    mine = File.objects.filter(uploaded_by=other)
    assert mine.count() == 1
    import os

    assert os.path.exists(mine.get().original.path), (
        "a live row lost its file to the sweep's unlink"
    )
    assert path == mine.get().original.path
