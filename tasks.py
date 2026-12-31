"""
Media processing jobs: celery tasks when celery is installed, inline otherwise.

Celery is optional. With it installed every job below is a celery task under
the same name as before. Without it each job is an
:class:`~stapel_core.background.InlineTask`:
``delay``/``apply_async`` run the function in the calling process (what
celery's eager mode does), so an upload is processed before the request
returns instead of on a worker, and queue routing has no meaning.

Queue routing is CONFIGURATION, not a literal
---------------------------------------------
``generate_thumbnails`` and ``generate_previews`` used to be decorated
``@shared_task(queue="thumbnails")`` / ``@shared_task(queue="previews")``.
Those two strings were the whole routing policy of this library, and they
were invisible from the outside: a deployment that shards work per service
by setting ``CELERY_TASK_DEFAULT_QUEUE`` (and running one worker per queue)
had **zero consumers** on ``thumbnails`` and ``previews``. Nothing raised.
The upload answered 201 with the full ladder of ``variant_*_url``s, the
messages sat in queues no process was listening on, and every one of those
URLs 404'd forever — a whole fleet's image pipeline silently dead.

So the queue names are now settings, resolved at send time:

* ``STAPEL_CDN["THUMBNAILS_QUEUE"]`` / ``STAPEL_CDN["PREVIEWS_QUEUE"]``
* default ``None`` — send with **no** ``queue`` option at all, so the task
  lands on the app's own default queue and a vanilla single-queue worker
  consumes it with no configuration;
* an explicit value for a fleet that shards, matched by its worker's ``-Q``.

Resolution happens per send (``_send`` below), not at decoration time: a
value read while the module is imported would be frozen before a host's
settings were necessarily final, and could not be overridden in a test.
``checks.W008`` reports queue names this process has no in-process evidence
anybody consumes — and is explicit about what a library cannot see.

Periodic task
-------------
``retry_unprocessed`` picks up media stuck without its derived metadata —
images with ``is_processed=False``, videos whose ffprobe/poster pass never
measured anything, recordings with no waveform and no reason recorded. It
is the safety net for exactly the class above (and for "ffmpeg was installed
a week after the upload"), and it only runs if somebody schedules it: wire ``get_cdn_beat_schedule()`` into ``CELERY_BEAT_SCHEDULE``,
on the cadence in ``STAPEL_CDN["RETRY_UNPROCESSED_SCHEDULE"]``
(``checks.W022`` warns when ``CELERY_BEAT_SCHEDULE`` has entries but none for
``retry_unprocessed``).

``retry_unprocessed`` cannot tell a lost message from one still waiting in a
queue, so it sends duplicates whenever the backlog is older than its cutoff.
A variant task whose result already exists therefore returns without
rendering; otherwise every retry adds a full render per waiting image, and
new uploads of any type wait behind work that is already finished.

Nothing is claimed or locked while a task renders. Two workers holding
duplicates at the same moment both render, and a worker that dies takes only
its own message with it: a duplicate never returns because another worker
merely *started*.
"""
import logging
import re
from datetime import datetime, timedelta

from stapel_core.background import InlineTask, background_task

logger = logging.getLogger(__name__)

#: Stable task names — what a beat schedule, a ``task_routes`` map or a
#: worker's ``-Q`` has to reference, kept out of the callers' reach so a
#: refactor cannot silently rename what a deployment routes on.
THUMBNAILS_TASK_NAME = "stapel_cdn.tasks.generate_thumbnails"
PREVIEWS_TASK_NAME = "stapel_cdn.tasks.generate_previews"
RETRY_TASK_NAME = "stapel_cdn.tasks.retry_unprocessed"
SWEEP_TASK_NAME = "stapel_cdn.tasks.sweep_unclaimed"
PURGE_SOURCE_METADATA_TASK_NAME = "stapel_cdn.tasks.purge_source_metadata"
COLLECT_TASK_NAME = "stapel_cdn.tasks.collect_released"

#: Setting key per variant-generation task (checks.W008 reads this map, so
#: the check and the routing can never disagree about which keys exist).
QUEUE_SETTINGS = {
    THUMBNAILS_TASK_NAME: "THUMBNAILS_QUEUE",
    PREVIEWS_TASK_NAME: "PREVIEWS_QUEUE",
}


def queue_options(setting_key: str) -> dict:
    """``{"queue": ...}`` for a configured queue, ``{}`` for the default one.

    An empty dict is the point: passing ``queue=None`` to ``apply_async`` is
    not the same as not passing it, and only the second one means "whatever
    this app's default queue is".
    """
    from .conf import cdn_settings

    name = getattr(cdn_settings, setting_key, None)
    name = str(name).strip() if name else ""
    return {"queue": name} if name else {}


def _send(task, setting_key: str, args=(), kwargs=None):
    """Send ``task`` on the queue ``setting_key`` names (or the app default)."""
    return task.apply_async(
        args=list(args), kwargs=dict(kwargs or {}), **queue_options(setting_key)
    )


def get_cdn_beat_schedule() -> dict:
    """Beat entries for ``retry_unprocessed`` and ``sweep_unclaimed``, plus
    ``purge_source_metadata`` while ``SOURCE_METADATA_RETENTION_DAYS`` is set.

    Wire it into a host's schedule::

        from stapel_cdn.tasks import get_cdn_beat_schedule

        CELERY_BEAT_SCHEDULE = {**get_cdn_beat_schedule(), ...}
    """
    try:
        from celery.schedules import crontab
    except ImportError as exc:
        raise ImportError(
            "get_cdn_beat_schedule() builds celery crontab entries and needs "
            "celery installed. Without celery, run stapel_cdn.tasks."
            "retry_unprocessed and sweep_unclaimed from cron or a timer."
        ) from exc

    from .conf import cdn_settings

    from .source_metadata import retention_days

    retry_schedule = dict(cdn_settings.RETRY_UNPROCESSED_SCHEDULE or {})
    sweep_schedule = dict(cdn_settings.SWEEP_UNCLAIMED_SCHEDULE or {})
    entries = {
        "cdn-retry-unprocessed-images": {
            "task": RETRY_TASK_NAME,
            "schedule": crontab(**retry_schedule),
        },
        "cdn-sweep-unclaimed": {
            "task": SWEEP_TASK_NAME,
            "schedule": crontab(**sweep_schedule),
        },
    }
    if retention_days() is not None:
        purge_schedule = dict(cdn_settings.SOURCE_METADATA_PURGE_SCHEDULE or {})
        entries["cdn-purge-source-metadata"] = {
            "task": PURGE_SOURCE_METADATA_TASK_NAME,
            "schedule": crontab(**purge_schedule),
        }
    return entries


def get_cdn_collect_beat_schedule(*, limit: int = 5000, time_budget: float = 900) -> dict:
    """The beat entry for ``collect_released``.

    A host adds it to the schedule it has::

        CELERY_BEAT_SCHEDULE = {**get_cdn_collect_beat_schedule(), ...}

    Not together with :func:`get_cdn_beat_schedule` unless that one is wanted
    for itself: it schedules ``retry_unprocessed``, ``sweep_unclaimed`` and,
    with ``SOURCE_METADATA_RETENTION_DAYS`` set, ``purge_source_metadata``; the
    sweep deletes every upload that has no claim after
    ``UNCLAIMED_TTL_HOURS``, media from before claims existed included. For the
    retry alone take its ``"cdn-retry-unprocessed-images"`` entry.

    One run deletes at most ``limit`` objects and starts none after
    ``time_budget`` seconds. ``checks.W023`` warns when this process runs beat
    without it.
    """
    try:
        from celery.schedules import crontab
    except ImportError as exc:
        raise ImportError(
            "get_cdn_collect_beat_schedule() builds a celery crontab entry and needs "
            "celery installed. Without celery, run `manage.py cdn_collect_released` "
            "from cron or a timer."
        ) from exc

    from .conf import cdn_settings

    return {
        "cdn-collect-released": {
            "task": COLLECT_TASK_NAME,
            "schedule": crontab(**dict(cdn_settings.COLLECT_RELEASED_SCHEDULE or {})),
            "kwargs": {"limit": limit, "time_budget": time_budget},
        },
    }


def _without_file_name(image, text: str) -> str:
    """``text`` without the names of files in the object's own directory: an
    error of the image library quotes the path, and the client chose the name."""
    return re.sub(rf"({re.escape(image.file_hash)}[/\\])[^/\\\s'\":,;]+", r"\1...", text)


def _append_log(image, log_text: str):
    """Append log text to image's processing_log field, without file names.

    Appends to the stored log under a row lock, not to the caller's copy: the
    two variant tasks run concurrently and each loaded the row before
    rendering.
    """
    from django.db import transaction

    log_text = _without_file_name(image, log_text)
    with transaction.atomic():
        stored = (
            type(image).objects.select_for_update()
            .filter(pk=image.pk)
            .values_list("processing_log", flat=True)
            .first()
        )
        image.processing_log = f"{stored}\n{log_text}" if stored else log_text
        image.save(update_fields=['processing_log'])


def _thumbnails_done(image) -> bool:
    """Whether every configured thumbnail tier has been written.

    Judged by the ``variants_meta`` entries only the thumbnail pass writes:
    ``is_processed`` is stamped by the previews task, which with separate
    queues may finish long before or after this one.
    """
    from .services import ImageProcessingService

    done = {e.get("tier") for e in image.variants_meta or [] if e.get("branch") is None}
    wanted = {size for _name, size in ImageProcessingService.get_thumbnail_sizes()}
    return wanted <= done


@background_task(name=THUMBNAILS_TASK_NAME)
def generate_thumbnails(image_id: int):
    """Generate thumbnails (16, 32, 64, 120px); a no-op once they exist.

    Carries no ``queue`` option of its own — routing is resolved per send
    from ``STAPEL_CDN["THUMBNAILS_QUEUE"]`` (see the module docstring).
    """
    from .models import Image
    from .services import ImageProcessingService

    try:
        image = Image.objects.get(id=image_id)
        if _thumbnails_done(image):
            logger.debug("Thumbnails of image %s already exist", image_id)
            return
        log = ImageProcessingService.generate_thumbnails_only(image)
        _append_log(image, log)
        logger.info(f"Thumbnails generated for {image.file_hash}")
    except Image.DoesNotExist:
        logger.error(f"Image {image_id} not found")
    except Exception as e:
        logger.error(f"Failed to generate thumbnails for {image_id}: {e}")
        # Log error to processing_log if image exists
        try:
            image = Image.objects.get(id=image_id)
            _append_log(image, f"[{datetime.now().isoformat()}] THUMBNAIL ERROR: {e}")
        except Image.DoesNotExist:
            pass
        raise


@background_task(name=PREVIEWS_TASK_NAME)
def generate_previews(image_id: int, watermark: bool = True):
    """Generate previews (160-1080px); a no-op on a processed image.

    To render them again, reset ``is_processed`` first (the admin action
    does) or run ``manage.py regenerate_media``.

    Carries no ``queue`` option of its own — routing is resolved per send
    from ``STAPEL_CDN["PREVIEWS_QUEUE"]`` (see the module docstring).

    Success here is what makes the variant ladder real: it stamps
    ``variants_ready_at`` and flips ``Image.variants_status`` to ``"ready"``,
    which is the field the upload response and every later GET report. A
    failure leaves both alone — the row stays ``"pending"`` rather than
    advertising URLs that do not exist.
    """
    from django.utils import timezone

    from .models import Image
    from .services import ImageProcessingService

    try:
        image = Image.objects.get(id=image_id)
        if image.is_processed:
            logger.debug("Previews of image %s already exist", image_id)
            return
        log = ImageProcessingService.generate_previews_only(image, watermark)
        _append_log(image, log)
        image.is_processed = True
        image.variants_ready_at = timezone.now()
        image.save(update_fields=['is_processed', 'variants_ready_at'])
        logger.info(f"Previews generated for {image.file_hash}")
    except Image.DoesNotExist:
        logger.error(f"Image {image_id} not found")
    except Exception as e:
        logger.error(f"Failed to generate previews for {image_id}: {e}")
        # Log error to processing_log if image exists
        try:
            image = Image.objects.get(id=image_id)
            _append_log(image, f"[{datetime.now().isoformat()}] PREVIEW ERROR: {e}")
        except Image.DoesNotExist:
            pass
        raise


@background_task()
def process_image_async(image_id: int):
    """Schedule both thumbnail and preview generation."""
    from . import decoders, forksafety
    from .models import Image
    from datetime import datetime

    # Initialize processing log and update dimensions if needed
    try:
        image = Image.objects.get(id=image_id)
        image.processing_log = f"=== Processing started {datetime.now().isoformat()} ==="

        # Update dimensions if not set (1x1 means not yet read)
        if image.original_width <= 1 or image.original_height <= 1:
            pyvips = decoders.vips()
            if pyvips is None:
                raise ImportError("pyvips/libvips is not importable in this interpreter")
            img = pyvips.Image.new_from_file(image.original.path, access='sequential')
            image.original_width = img.width
            image.original_height = img.height
            image.processing_log += f"\nUpdated dimensions: {img.width}x{img.height}"

        image.save(update_fields=['processing_log', 'original_width', 'original_height'])
    except Image.DoesNotExist:
        logger.error(f"Image {image_id} not found")
        return
    except forksafety.LibvipsUnusableAfterFork:
        raise  # this worker cannot run libvips: fail the task, do not queue more
    except Exception as e:
        logger.error(f"Error updating image dimensions: {e}")

    # Schedule tasks: thumbnails first (high priority), then previews.
    # Sent through _send so the configured queue (or the app's default one)
    # applies — .delay() cannot carry a queue option.
    _send(generate_thumbnails, "THUMBNAILS_QUEUE", args=(image_id,))
    # Watermarking is decided per rendition by the pipeline (off unless
    # STAPEL_CDN["WATERMARKS"] or ["WATERMARK"] is configured).
    _send(generate_previews, "PREVIEWS_QUEUE", args=(image_id,))


@background_task()
def process_video_async(video_id: int):
    """Process video variants."""
    from .models import Video
    from .services import VideoProcessingService

    try:
        video = Video.objects.get(id=video_id)
        if not video.is_processed:
            VideoProcessingService.process_video(video)
            logger.info(f"Processed video {video.file_hash}")
    except Video.DoesNotExist:
        logger.error(f"Video {video_id} not found")
    except Exception as e:
        logger.error(f"Failed to process video {video_id}: {e}")
        raise


@background_task()
def process_audio_async(audio_id: int):
    """Measure duration and render the waveform strip for one recording.

    Async for the same reason the image pipeline is (models.py): running
    ffmpeg inside the upload request turns every voice message into a
    request-thread transcode. A recording is *usable the moment it is
    stored* — this pass only adds what a chat bubble needs to draw it.
    """
    from .models import Audio
    from .services import AudioProcessingService

    try:
        audio = Audio.objects.get(id=audio_id)
    except Audio.DoesNotExist:
        logger.error("Audio %s not found", audio_id)
        return
    AudioProcessingService.extract_metadata(audio)
    logger.info("Metadata extracted for audio %s", audio.file_hash)


@background_task()
def retry_unprocessed():
    """
    Periodic task: re-queue media stuck without its derived metadata for
    more than 5 minutes — images with ``is_processed=False``, videos whose
    ffprobe/poster pass never produced measured facts, and recordings with
    neither a waveform nor a named reason for not having one.

    A degraded row is picked up too, deliberately: the commonest reason a
    video has no duration is that ffmpeg was not installed *yet*, and the
    retry is what makes installing it enough.
    """
    from . import video_place
    from .models import Audio, Image, Video
    from django.utils import timezone

    cutoff = timezone.now() - timedelta(minutes=5)
    retried = 0

    stuck_images = Image.objects.filter(
        is_processed=False,
        created_at__lt=cutoff,
        deleting_since__isnull=True,
    )
    for image in stuck_images:
        logger.info(f"Retrying unprocessed image {image.id} ({image.file_hash[:8]})")
        _append_log(image, f"[{datetime.now().isoformat()}] RETRY: re-queued by periodic task")
        _send(generate_thumbnails, "THUMBNAILS_QUEUE", args=(image.id,))
        _send(generate_previews, "PREVIEWS_QUEUE", args=(image.id,))
        retried += 1

    stuck_videos = Video.objects.filter(
        is_processed=False, created_at__lt=cutoff, deleting_since__isnull=True
    )
    for video in stuck_videos:
        logger.info("Retrying unprocessed video %s (%s)", video.id, video.file_hash[:8])
        process_video_async.delay(video.id)
        retried += 1

    stuck_audio = Audio.objects.filter(
        preview_b64="", meta_reason="", created_at__lt=cutoff, deleting_since__isnull=True
    )
    for audio in stuck_audio:
        logger.info("Retrying unprocessed audio %s (%s)", audio.id, audio.file_hash[:8])
        process_audio_async.delay(audio.id)
        retried += 1

    retried += video_place.settle_waiting()

    if retried:
        logger.info(f"Retried {retried} unprocessed media objects")
    return retried



@background_task(name=SWEEP_TASK_NAME)
def sweep_unclaimed():
    """Reap media that is zero-ref AND past ``UNCLAIMED_TTL_HOURS``.

    A thin wrapper over ``services.sweep_unclaimed`` — the management
    command ``cdn_sweep_unclaimed`` wraps the same function, so beat and an
    operator's shell run THE mechanism, not two copies of the loop.
    Scheduled by ``get_cdn_beat_schedule()`` on the cadence in
    ``STAPEL_CDN["SWEEP_UNCLAIMED_SCHEDULE"]``; nothing schedules itself
    (``checks.W013`` warns when this process runs beat and the entry is
    missing).
    """
    from .services import sweep_unclaimed as run_sweep

    return run_sweep()


@background_task(name=COLLECT_TASK_NAME)
def collect_released(limit=None, time_budget=None):
    """Delete objects whose last reference was released more than
    ``RELEASED_TTL_HOURS`` ago; never one that nothing ever claimed.

    A thin wrapper over ``collection.collect_released``, as the command
    ``cdn_collect_released`` is. Scheduled by
    ``get_cdn_collect_beat_schedule()`` on
    ``STAPEL_CDN["COLLECT_RELEASED_SCHEDULE"]``.
    """
    from .collection import collect_released as run

    return run(limit=limit, time_budget=time_budget)


@background_task(name=PURGE_SOURCE_METADATA_TASK_NAME)
def purge_source_metadata():
    """Clear ``Image.source_metadata`` older than ``SOURCE_METADATA_RETENTION_DAYS``.

    A thin wrapper over ``source_metadata.purge_expired_source_metadata``
    (the command ``cdn_purge_source_metadata`` wraps the same function); a
    no-op while the setting is unset. Scheduled by ``get_cdn_beat_schedule()``
    on ``STAPEL_CDN["SOURCE_METADATA_PURGE_SCHEDULE"]`` once retention is set
    (``checks.W021`` warns when this process runs beat without the entry).
    """
    from .source_metadata import purge_expired_source_metadata

    return purge_expired_source_metadata()


__all__ = [
    "InlineTask",
    "THUMBNAILS_TASK_NAME",
    "PREVIEWS_TASK_NAME",
    "RETRY_TASK_NAME",
    "SWEEP_TASK_NAME",
    "PURGE_SOURCE_METADATA_TASK_NAME",
    "COLLECT_TASK_NAME",
    "QUEUE_SETTINGS",
    "queue_options",
    "get_cdn_beat_schedule",
    "get_cdn_collect_beat_schedule",
    "generate_thumbnails",
    "generate_previews",
    "process_audio_async",
    "process_image_async",
    "process_video_async",
    "retry_unprocessed",
    "purge_source_metadata",
    "collect_released",
    "sweep_unclaimed",
]
