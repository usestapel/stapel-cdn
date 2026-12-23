"""Parallel variant writes on one image lose nothing (Postgres only: real row locks).

Run with ``STAPEL_TEST_PG_HOST=localhost`` (see ``conftest._test_database``).
"""
import threading
from io import BytesIO
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, connections

from stapel_cdn import tasks
from stapel_cdn.models import Image
from stapel_cdn.services import ImageProcessingService

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(
        connection.vendor != "postgresql", reason="row locks need Postgres"
    ),
]


@pytest.fixture
def image(settings, tmp_path):
    from PIL import Image as PILImage

    settings.MEDIA_ROOT = str(tmp_path)
    buffer = BytesIO()
    PILImage.new("RGB", (200, 160), (9, 20, 30)).save(buffer, "PNG")
    with patch("stapel_cdn.tasks.process_image_async"):
        return Image.objects.create(
            type="avatar",
            file_hash="d" * 64,
            original_filename="a.png",
            file_extension=".png",
            original=SimpleUploadedFile("a.png", buffer.getvalue(), content_type="image/png"),
        )


def _in_parallel(*jobs):
    errors = []

    def run(job):
        try:
            job()
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)
        finally:
            connections.close_all()

    threads = [threading.Thread(target=run, args=(job,)) for job in jobs]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert not any(thread.is_alive() for thread in threads), "deadlock"
    assert not errors, errors


def test_thumbnails_and_previews_together_lose_nothing(image):
    """Both tasks have loaded the row before either one writes to it."""
    both_loaded = threading.Barrier(2)

    def gated(real):
        def render(*args, **kwargs):
            both_loaded.wait(10)
            return real(*args, **kwargs)
        return render

    with patch.object(
        ImageProcessingService, "generate_thumbnails_only",
        gated(ImageProcessingService.generate_thumbnails_only),
    ), patch.object(
        ImageProcessingService, "generate_previews_only",
        gated(ImageProcessingService.generate_previews_only),
    ):
        _in_parallel(
            lambda: tasks.generate_thumbnails(image.pk),
            lambda: tasks.generate_previews(image.pk),
        )

    image.refresh_from_db()
    expected = {(size, None) for _n, size in ImageProcessingService.get_thumbnail_sizes()}
    expected |= {
        (size, axis)
        for _n, size in ImageProcessingService.get_preview_sizes() for axis in ("w", "h")
    }
    assert {(e["tier"], e["branch"]) for e in image.variants_meta} == expected
    assert "Starting thumbnail generation" in image.processing_log
    assert "Starting preview generation" in image.processing_log


def test_parallel_log_writes_lose_no_lines(image):
    start = threading.Barrier(4)

    def writer(name):
        def write():
            row = Image.objects.get(pk=image.pk)
            start.wait(10)
            for n in range(25):
                tasks._append_log(row, f"{name}-{n}")
        return write

    _in_parallel(*(writer(name) for name in "abcd"))

    image.refresh_from_db()
    lines = image.processing_log.splitlines()
    assert sorted(lines) == sorted(f"{name}-{n}" for name in "abcd" for n in range(25))
