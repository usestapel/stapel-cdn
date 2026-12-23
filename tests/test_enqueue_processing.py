"""Every image type is processed promptly, and the retry sweep is idempotent.

A FIFO stands in for the broker, because the defect only exists in a queue
with a backlog: ``retry_unprocessed`` re-queued images whose first messages
were still waiting, every duplicate rendered the whole ladder again, and an
image uploaded later waited behind all of them with its variants missing.
"""
from collections import deque
from datetime import timedelta
from io import BytesIO
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone

from stapel_cdn import tasks
from stapel_cdn.models import Image, get_image_type_choices
from stapel_cdn.services import ImageProcessingService

pytestmark = pytest.mark.django_db

ASSET_TYPES = [choice[0] for choice in get_image_type_choices()]


def _upload(seed: int, image_type: str) -> Image:
    from PIL import Image as PILImage

    buffer = BytesIO()
    PILImage.new("RGB", (200, 160), (seed, 20, 30)).save(buffer, "PNG")
    data = buffer.getvalue()
    return Image.objects.create(
        type=image_type,
        file_hash=f"{seed:064x}",
        original_filename="a.png",
        file_extension=".png",
        original=SimpleUploadedFile("a.png", data, content_type="image/png"),
    )


class FifoBroker:
    """Holds messages until ``drain`` and records which previews were rendered."""

    def __init__(self):
        self.messages = deque()
        self.rendered = []

    def drain(self):
        render = ImageProcessingService.generate_previews_only

        def recording(image, *args, **kwargs):
            self.rendered.append(image.pk)
            return render(image, *args, **kwargs)

        with patch.object(ImageProcessingService, "generate_previews_only", recording):
            while self.messages:
                task, args, kwargs = self.messages.popleft()
                task(*args, **kwargs)


@pytest.fixture
def broker(monkeypatch, settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)
    fifo = FifoBroker()
    for task in (tasks.process_image_async, tasks.generate_thumbnails, tasks.generate_previews):
        monkeypatch.setattr(
            task, "apply_async",
            lambda args=(), kwargs=None, _task=task, **options:
                fifo.messages.append((_task, tuple(args), dict(kwargs or {}))),
        )
        monkeypatch.setattr(
            task, "delay",
            lambda *args, _task=task, **kwargs: fifo.messages.append((_task, args, kwargs)),
        )
    return fifo


def _age(*images):
    Image.objects.filter(pk__in=[i.pk for i in images]).update(
        created_at=timezone.now() - timedelta(minutes=10)
    )


@pytest.mark.parametrize("image_type", ASSET_TYPES)
def test_creating_an_image_of_any_type_gets_it_processed(
    broker, django_capture_on_commit_callbacks, image_type
):
    with django_capture_on_commit_callbacks(execute=True):
        image = _upload(1, image_type)
    broker.drain()
    image.refresh_from_db()
    assert image.is_processed is True
    assert {e["branch"] for e in image.variants_meta} == {None, "w", "h"}


def test_avatar_is_not_starved_by_retries_of_a_backlog(
    broker, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        backlog = [_upload(n, "product") for n in (1, 2, 3)]
    # The worker took the first hop; the variant messages are still waiting
    # when the periodic retry runs, twice.
    for _ in backlog:
        task, args, kwargs = broker.messages.popleft()
        task(*args, **kwargs)
    _age(*backlog)
    assert tasks.retry_unprocessed() == 3
    assert tasks.retry_unprocessed() == 3

    with django_capture_on_commit_callbacks(execute=True):
        avatar = _upload(9, "avatar")
    broker.drain()

    assert broker.rendered == [i.pk for i in backlog] + [avatar.pk]
    avatar.refresh_from_db()
    assert avatar.is_processed is True


def test_retry_processes_an_image_whose_messages_were_lost(broker):
    image = _upload(1, "avatar")  # on_commit never ran: nothing was sent
    assert not broker.messages
    _age(image)
    assert tasks.retry_unprocessed() == 1
    broker.drain()
    image.refresh_from_db()
    assert image.is_processed is True

    assert tasks.retry_unprocessed() == 0
    assert not broker.messages


def test_rerunning_the_tasks_on_a_processed_image_changes_nothing(broker):
    image = _upload(1, "avatar")
    tasks.generate_thumbnails(image.pk)
    tasks.generate_previews(image.pk)
    before = Image.objects.filter(pk=image.pk).values().get()

    with patch.object(
        ImageProcessingService, "generate_thumbnails_only", return_value="again"
    ) as thumbs, patch.object(
        ImageProcessingService, "generate_previews_only", return_value="again"
    ) as previews:
        tasks.generate_thumbnails(image.pk)
        tasks.generate_previews(image.pk)

    thumbs.assert_not_called()
    previews.assert_not_called()
    assert Image.objects.filter(pk=image.pk).values().get() == before


def test_thumbnails_still_run_when_previews_finished_first(broker):
    """Separate queues: ``is_processed`` alone does not prove thumbnails exist."""
    image = _upload(1, "avatar")
    tasks.generate_previews(image.pk)
    tasks.generate_thumbnails(image.pk)
    image.refresh_from_db()
    assert {e["branch"] for e in image.variants_meta} == {None, "w", "h"}


def test_retries_do_not_render_thumbnails_again_while_previews_wait(broker):
    """Separate queues: the previews worker is behind, thumbnails are done."""
    image = _upload(1, "avatar")
    _age(image)
    render = ImageProcessingService.generate_thumbnails_only
    with patch.object(
        ImageProcessingService, "generate_thumbnails_only", side_effect=render
    ) as thumbs:
        tasks.generate_thumbnails(image.pk)
        for _ in range(3):
            assert tasks.retry_unprocessed() == 1
        for task, args, kwargs in broker.messages:
            if task is tasks.generate_thumbnails:
                task(*args, **kwargs)
    image.refresh_from_db()
    assert image.is_processed is False
    assert thumbs.call_count == 1


def test_a_worker_that_dies_does_not_take_the_duplicate_with_it(broker):
    """Nothing is claimed at the start, so the next message does the work."""
    image = _upload(1, "avatar")
    with patch.object(
        ImageProcessingService, "generate_thumbnails_only", side_effect=SystemExit
    ), pytest.raises(SystemExit):
        tasks.generate_thumbnails(image.pk)
    tasks.generate_previews(image.pk)  # is_processed is now True
    tasks.generate_thumbnails(image.pk)
    image.refresh_from_db()
    assert {e["branch"] for e in image.variants_meta} == {None, "w", "h"}


@pytest.mark.django_db(transaction=True)
def test_no_transaction_is_open_while_a_task_renders(broker):
    from django.db import connection

    image = _upload(1, "avatar")
    broker.messages.clear()
    seen = []

    def render(*args, **kwargs):
        seen.append(connection.in_atomic_block)
        return "log"

    with patch.object(ImageProcessingService, "generate_thumbnails_only", render), \
            patch.object(ImageProcessingService, "generate_previews_only", render):
        tasks.generate_thumbnails(image.pk)
        tasks.generate_previews(image.pk)
    assert seen == [False, False]


def test_thumbnails_run_again_for_a_newly_configured_tier(broker):
    image = _upload(1, "avatar")
    tasks.generate_thumbnails(image.pk)
    tasks.generate_previews(image.pk)
    with override_settings(STAPEL_CDN={"THUMBNAIL_SIZES": (16, 48)}):
        tasks.generate_thumbnails(image.pk)
    image.refresh_from_db()
    assert {e["tier"] for e in image.variants_meta if e["branch"] is None} == {16, 48}


def test_overlapping_passes_keep_each_others_results(broker):
    """Two workers hold copies of the row loaded before either one wrote."""
    image = _upload(1, "avatar")
    for_previews = Image.objects.get(pk=image.pk)
    for_thumbnails = Image.objects.get(pk=image.pk)

    tasks._append_log(
        for_thumbnails, ImageProcessingService.generate_thumbnails_only(for_thumbnails)
    )
    tasks._append_log(
        for_previews, ImageProcessingService.generate_previews_only(for_previews)
    )

    image.refresh_from_db()
    assert {e["branch"] for e in image.variants_meta} == {None, "w", "h"}
    assert "Starting thumbnail generation" in image.processing_log
    assert "Starting preview generation" in image.processing_log


def test_admin_regenerate_renders_both_passes_in_either_order(broker, admin_user, rf):
    from django.contrib import admin

    image = _upload(1, "avatar")
    tasks.generate_thumbnails(image.pk)
    tasks.generate_previews(image.pk)

    model_admin = admin.site._registry[Image]
    with patch.object(model_admin, "message_user"):
        model_admin.regenerate_variants_async(rf.post("/"), Image.objects.filter(pk=image.pk))

    tasks.generate_previews(image.pk)
    with patch.object(
        ImageProcessingService, "generate_thumbnails_only", return_value="again"
    ) as thumbs:
        tasks.generate_thumbnails(image.pk)
    thumbs.assert_called_once()


def test_resetting_the_flag_alone_can_skip_thumbnails(broker):
    """Why the admin action also clears the thumbnail entries (inversion)."""
    image = _upload(1, "avatar")
    tasks.generate_thumbnails(image.pk)
    tasks.generate_previews(image.pk)
    Image.objects.filter(pk=image.pk).update(is_processed=False)

    tasks.generate_previews(image.pk)
    with patch.object(
        ImageProcessingService, "generate_thumbnails_only", return_value="again"
    ) as thumbs:
        tasks.generate_thumbnails(image.pk)
    thumbs.assert_not_called()


class TestRetryScheduleCheck:
    """W022 — beat runs for other work and nothing retries unprocessed media."""

    def _ids(self):
        from stapel_cdn.checks import check_retry_beat_schedule

        return [finding.id for finding in check_retry_beat_schedule()]

    def test_silent_without_a_beat_schedule(self):
        with override_settings(CELERY_BEAT_SCHEDULE={}):
            assert self._ids() == []

    def test_hint_names_only_the_retry_entry(self):
        """The full schedule also turns on the sweep, which deletes media."""
        from stapel_cdn.checks import check_retry_beat_schedule

        with override_settings(CELERY_BEAT_SCHEDULE={"other": {"task": "x"}}):
            [finding] = check_retry_beat_schedule()
        assert tasks.RETRY_TASK_NAME in finding.hint
        assert "get_cdn_beat_schedule" not in finding.hint
        assert "sweep" not in finding.hint

    def test_the_entry_in_the_hint_can_be_pasted(self):
        """An operator copies it into settings, so it has to parse as printed."""
        from stapel_cdn.checks import check_retry_beat_schedule

        with override_settings(CELERY_BEAT_SCHEDULE={"other": {"task": "x"}}):
            [finding] = check_retry_beat_schedule()
        printed = finding.hint.split("CELERY_BEAT_SCHEDULE: ", 1)[1].split(". If ", 1)[0]
        schedule = eval(f"{{{printed}}}", {"crontab": lambda **kwargs: kwargs})
        assert schedule == {
            "cdn-retry-unprocessed-images": {
                "task": tasks.RETRY_TASK_NAME, "schedule": {"minute": "*/5"},
            }
        }
        with override_settings(CELERY_BEAT_SCHEDULE=schedule):
            assert self._ids() == []

    def test_warns_when_only_the_sweep_is_scheduled(self):
        schedule = {"sweep": {"task": tasks.SWEEP_TASK_NAME, "schedule": 3600}}
        with override_settings(CELERY_BEAT_SCHEDULE=schedule):
            assert self._ids() == ["stapel_cdn.tasks.W022"]

    def test_silent_when_the_schedule_lives_in_the_database(self):
        schedule = {"other": {"task": "x"}}
        with override_settings(
            CELERY_BEAT_SCHEDULE=schedule,
            CELERY_BEAT_SCHEDULER="django_celery_beat.schedulers:DatabaseScheduler",
        ):
            assert self._ids() == []
        with override_settings(CELERY_BEAT_SCHEDULE=schedule), patch(
            "django.apps.apps.is_installed", lambda name: name == "django_celery_beat"
        ):
            assert self._ids() == []

    def test_silent_with_the_entry_the_hint_names(self):
        schedule = {"retry": {"task": tasks.RETRY_TASK_NAME, "schedule": 300}}
        with override_settings(CELERY_BEAT_SCHEDULE=schedule):
            assert self._ids() == []
