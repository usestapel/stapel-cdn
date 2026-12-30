"""
Tests that stapel_core.signals.media_processed is sent at pipeline
completion (variant generation is mocked — no libvips needed), and what a
host's own ``pre_save`` / ``post_save`` receivers see of an upload.
"""
import os
from unittest import mock

import pytest
from django.core.files.base import ContentFile
from django.db.models.signals import post_save, pre_save
from stapel_core.signals import media_processed

from stapel_cdn.models import File, Image
from stapel_cdn.services import ImageProcessingService
from stapel_cdn.tests.test_collection import media_root  # noqa: F401


def _make_image(file_hash):
    # original is a stored-name reference; width/height > 1 so
    # process_image never touches pyvips for metadata.
    return Image.objects.create(
        file_hash=file_hash,
        original_filename="test.jpg",
        file_extension=".jpg",
        original=f"product/{file_hash}/test.jpg",
        original_width=800,
        original_height=600,
        original_size=1234,
    )


@pytest.mark.django_db
class TestMediaProcessedSignal:
    def test_signal_sent_on_pipeline_success(self):
        image = _make_image("1" * 64)
        received = []

        def receiver(sender, instance, **kwargs):
            received.append((sender, instance))

        media_processed.connect(receiver)
        try:
            with mock.patch.object(
                ImageProcessingService, "generate_thumbnails_only", return_value="thumbs ok"
            ), mock.patch.object(
                ImageProcessingService, "generate_previews_only", return_value="previews ok"
            ):
                ImageProcessingService.process_image(image)
        finally:
            media_processed.disconnect(receiver)

        assert len(received) == 1
        sender, instance = received[0]
        assert sender is Image
        assert instance.pk == image.pk
        assert instance.is_processed is True

    def test_signal_not_sent_on_failure(self):
        image = _make_image("2" * 64)
        received = []

        def receiver(sender, instance, **kwargs):
            received.append(instance)

        media_processed.connect(receiver)
        try:
            with mock.patch.object(
                ImageProcessingService,
                "generate_thumbnails_only",
                side_effect=RuntimeError("boom"),
            ):
                with pytest.raises(RuntimeError):
                    ImageProcessingService.process_image(image)
        finally:
            media_processed.disconnect(receiver)

        assert received == []
        image.refresh_from_db()
        assert image.is_processed is False


@pytest.fixture
def upload(db, media_root):  # noqa: F811
    """Post one file as a signed-in user; the stored row."""
    from django.contrib.auth import get_user_model
    from django.core.files.uploadedfile import SimpleUploadedFile
    from rest_framework.test import APIClient

    client = APIClient()
    client.force_authenticate(get_user_model().objects.create_user(username="jane", email="jane@example.com"))

    def post(content, name="report.pdf"):
        file = SimpleUploadedFile(name, content, content_type="application/pdf")
        response = client.post("/cdn/api/v1/upload/file/", {"file": file}, format="multipart")
        assert response.status_code == 201, response.data
        return File.objects.get()

    return post


@pytest.fixture
def connected():
    """Connect a host's receiver to ``File`` for one test."""
    made = []

    def connect(signal, receiver):
        signal.connect(receiver, sender=File)
        made.append((signal, receiver))

    yield connect
    for signal, receiver in made:
        signal.disconnect(receiver, sender=File)


class TestHostReceiversOfAnUpload:
    CONTENT = b"%PDF-1.4 hello"

    def test_post_save_reads_the_file(self, upload, connected):
        seen = []

        def scan(sender, instance, created, **kwargs):
            if created:
                seen.append(instance.original.read())  # the first access, nothing rewound

        connected(post_save, scan)
        upload(self.CONTENT)
        assert seen == [self.CONTENT]

    def test_what_pre_save_puts_in_its_place_is_stored(self, upload, connected):
        def replace(sender, instance, **kwargs):
            if instance._state.adding:
                instance.original = ContentFile(b"%PDF-1.4 stamped", name="stamped.pdf")

        connected(pre_save, replace)
        stored = upload(self.CONTENT).original
        assert stored.read() == b"%PDF-1.4 stamped" and stored.name.endswith("/stamped.pdf")
        assert os.listdir(os.path.dirname(stored.path)) == ["stamped.pdf"]
