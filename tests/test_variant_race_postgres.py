"""Concurrent variant tasks on one image (Postgres only: real locks).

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
        connection.vendor != "postgresql", reason="advisory and row locks need Postgres"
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


def _run_together(image, first, second):
    """Run two tasks so that both are rendering, or one returned, before either writes."""
    renders = {"thumbnails": 0, "previews": 0}
    errors = []
    both = threading.Barrier(2)

    def gated(name, real):
        def render(*args, **kwargs):
            renders[name] += 1
            try:
                both.wait(3)
            except threading.BrokenBarrierError:
                pass  # the other task did not render
            return real(*args, **kwargs)
        return render

    def worker(task):
        try:
            task(image.pk)
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)
        finally:
            connections.close_all()

    with patch.object(
        ImageProcessingService, "generate_thumbnails_only",
        gated("thumbnails", ImageProcessingService.generate_thumbnails_only),
    ), patch.object(
        ImageProcessingService, "generate_previews_only",
        gated("previews", ImageProcessingService.generate_previews_only),
    ):
        threads = [threading.Thread(target=worker, args=(t,)) for t in (first, second)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        assert not any(thread.is_alive() for thread in threads), "deadlock"
    assert not errors, errors
    image.refresh_from_db()
    return renders


def test_duplicate_previews_render_once(image):
    renders = _run_together(image, tasks.generate_previews, tasks.generate_previews)
    assert renders["previews"] == 1
    assert image.is_processed is True


def test_duplicate_thumbnails_render_once(image):
    renders = _run_together(image, tasks.generate_thumbnails, tasks.generate_thumbnails)
    assert renders["thumbnails"] == 1
    assert {e["branch"] for e in image.variants_meta} == {None}


def test_thumbnails_and_previews_together_lose_nothing(image):
    renders = _run_together(image, tasks.generate_thumbnails, tasks.generate_previews)
    assert renders == {"thumbnails": 1, "previews": 1}
    tiers = {(e["tier"], e["branch"]) for e in image.variants_meta}
    expected = {(size, None) for _n, size in ImageProcessingService.get_thumbnail_sizes()}
    expected |= {
        (size, axis)
        for _n, size in ImageProcessingService.get_preview_sizes() for axis in ("w", "h")
    }
    assert tiers == expected
    assert "Starting thumbnail generation" in image.processing_log
    assert "Starting preview generation" in image.processing_log
