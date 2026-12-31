"""System checks for stapel-cdn's media submodules (tag ``stapel_cdn``).

Same pattern as ``stapel_core.bus.checks`` E001 (a configured backend whose
transport library isn't installed) and ``stapel_core.django.cdn.checks``
(the client-side counterpart to this module — see cdn-modularity.md
§2.2/§3): a submodule that is configured/enabled but missing its system
binary/library fails silently deep inside the processing pipeline (or, for
``images``, silently degrades to 1x1 placeholder dimensions — §0.3) instead
of at ``manage.py check`` / boot-smoke time.

* **images** (``E001``) — gated on ``"images"`` in
  ``STAPEL_CDN["ENABLED_SUBMODULES"]`` (on by default). libvips is now the
  *only* decoder on the image path — upload validation, admin validation,
  URL-import format detection and every ``Image.save()`` dimension read all go
  through it (Pillow left the library in 0.10). Without it the image path
  cannot work at all, so this is an error, not a degradation. It is gated
  because stapel-cdn also serves as passthrough file storage: a deployment that
  stores PDFs and turns images off has no business being told to install
  libvips.
* **images** (``E004``) — the precise one, one level below E001: libvips is
  present but this *build* of it cannot read a format
  ``ALLOWED_IMAGE_EXTENSIONS`` declares allowed (libvips is modular — compiled
  without libheif it has no ``heifload``, and .heic is then advertised and
  unreadable). This is the defect class E004 exists for: a setting the library
  offers but the deployment cannot honour (same family as CFG006), detectable
  statically at boot rather than as a 503 on somebody's avatar.
* **images** (``E020``) — ``STRIP_LOCATION_METADATA`` is on and the
  sanitiser's interpreter (``SANITIZE_PYTHON``, default this one) cannot import
  pyvips/libvips: every image upload is refused with 503. Independent of
  ``ENABLED_SUBMODULES``. ``W019`` is the same outcome for a child that cannot
  start at all. Both ask the sanitiser child; no check decodes an image in this
  process, because Celery runs the checks in its prefork parent (forksafety.py).
* **video** (``E002``) — VPS/prod-only submodule (cdn-modularity.md §3:
  never installed in the stapel-studio devcontainer). Only checked once a
  host project opts in via ``"video"`` in ``STAPEL_CDN["ENABLED_SUBMODULES"]``.
* **tasks** (``W008``) — the variant queues are named by settings and
  nothing this process can read corroborates that anybody consumes them. The
  live incident: two hardcoded queue names, a fleet that shards queues per
  service, zero consumers, and 201s whose ``variant_*_url``s 404 forever. A
  library cannot see a compose file, so this reports what it *can* see and
  names stapel-tools for the deployment-level (ADO-class) half.
* **recordings** (``E003``) — audio storage is always available
  (passthrough, no extra needed); ffmpeg is what a voice message's duration
  and waveform strip come from, so this fires once a host project opts in
  via ``"recordings"`` in ``STAPEL_CDN["ENABLED_SUBMODULES"]``.
* **kinds** (``W009``) — a ``STAPEL_CDN["MEDIA_KINDS"]`` overlay entry that
  does not parse. The registry is read on every ``cdn.describe``, so a
  malformed entry would otherwise surface as a 500 on an attachment.
* **media** (``W010``) — ffmpeg without ffprobe, or ffprobe without ffmpeg.
  E002/E003 probe for the pair; a split install passes them and then
  produces attachments with a waveform and no duration.
* **media** (``W011``) — an inline-preview byte budget that is not a
  positive number, so the shipped default is what actually bounds the
  payload.
* **describe** (``E005``) — a ``DESCRIBE_PERMISSIONS`` entry that does not
  import, or a ``DESCRIBE_THROTTLE``/``DESCRIBE_ANON_THROTTLE`` rate DRF
  cannot parse. Both are resolved per request, so either one turns every
  ``POST /describe/`` into a 500 — an operator's problem that must be heard
  at boot, not read off an error rate.
* **describe** (``W012``) — an EMPTY ``DESCRIBE_PERMISSIONS``. DRF reads no
  permission classes as "everyone passes", so the accident of an empty list
  publishes the endpoint. ``AllowAny`` says the same thing on purpose and is
  not reported; a blank does not.
* **assets** (``W014``) — ``STAPEL_CDN["DEFAULT_UPLOAD_TYPE"]`` names a
  value that is not in ``ASSET_TYPES``, or ``ASSET_TYPES`` is empty. Either
  way ``POST /upload/image/`` has no reachable 2xx: it refuses every upload
  with ``error.400.invalid_image_type``, because the type it would store is
  not a member of its own model's choices. Reported at boot rather than met
  as a 400 on a working file.
* **tasks** (``W013``) — this process runs a beat schedule for other work
  and has no entry for ``sweep_unclaimed``, so unclaimed media (zero-ref,
  past ``UNCLAIMED_TTL_HOURS``) accumulates forever behind a TTL setting
  that says otherwise. Same shape as stapel-agent's W017: a beat schedule
  that runs *something* looks exactly like one that runs *this*. Silent
  when no schedule exists at all — a host may sweep from cron via
  ``manage.py cdn_sweep_unclaimed`` and never touch beat. ``W021`` is the
  same for ``purge_source_metadata`` once ``SOURCE_METADATA_RETENTION_DAYS``
  is set, and ``W022`` for ``retry_unprocessed``, without which an image
  whose processing message was lost never gets its variants.
  ``W023`` is the same for ``collect_released``, which deletes objects whose
  last reference was released; the sweep covers those too, so either entry
  silences it.
* **images** (``W024``) — location is stripped from the files and kept in
  ``Image.source_metadata`` (``PRESERVE_SOURCE_LOCATION``).
* **collection** (``E028``) — ``RELEASED_TTL_HOURS`` or ``UNCLAIMED_TTL_HOURS``
  is not a number of hours that means something, or ``COLLECT_RELEASED`` is
  neither yes nor no. Nothing is deleted by age under such a value.
* **erasure** (``W025``) — an ``ERASURE_RETAINED_REFS`` entry that is not
  ``<service>/<entity_type>`` and therefore matches no reference.
* **storage** (``E006``) — ``MEDIA_ROOT`` is empty. ``W027`` — it is not a
  directory in this process; an Error in the next minor version.
  ``W026`` — this process does not see the storage the files are served from
  (:mod:`stapel_cdn.storage_identity`); it runs when a consumer starts and with
  ``check --database``.
  ``W029`` — ``STAPEL_CDN`` itself names S3, which the library does not support.
* **signed links** (``W030``, ``I031``) — ``SIGNED_URL_BASE`` is not an address,
  or is not set while a site on another origin calls this API. ``W032`` — a
  ``SIGNED_*_TTL_SECONDS`` is not a whole number of seconds above zero.
* **watermark** (``W015``) — a ``STAPEL_CDN["WATERMARKS"]`` entry whose PNG
  cannot be read, or whose POSITION is unknown, or a
  ``WATERMARK_DEFAULT_SITE`` with no entry. The pipeline logs and leaves the
  rendition clean, so without this the photos just quietly lack the mark.
"""
from __future__ import annotations

import re
import shutil

from django.core import checks

E001_IMAGES_LIBRARY_MISSING = "stapel_cdn.images.E001"
E002_VIDEO_BINARY_MISSING = "stapel_cdn.video.E002"
E003_RECORDINGS_BINARY_MISSING = "stapel_cdn.recordings.E003"
E004_IMAGE_FORMAT_UNDECODABLE = "stapel_cdn.images.E004"
W005_DEDUP_SCOPE_INVALID = "stapel_cdn.ownership.W005"
W006_DEDUP_SCOPE_GLOBAL = "stapel_cdn.ownership.W006"
W007_QUOTA_CEILING_INVALID = "stapel_cdn.ownership.W007"
W008_VARIANT_QUEUE_UNPROVEN = "stapel_cdn.tasks.W008"
W009_MEDIA_KINDS_INVALID = "stapel_cdn.kinds.W009"
W010_MEDIA_TOOL_MISSING = "stapel_cdn.media.W010"
W011_PREVIEW_BUDGET_INVALID = "stapel_cdn.media.W011"
E005_DESCRIBE_SEAM_UNUSABLE = "stapel_cdn.describe.E005"
W013_SWEEP_NOT_SCHEDULED = "stapel_cdn.tasks.W013"
W012_DESCRIBE_GUARD_EMPTY = "stapel_cdn.describe.W012"
W014_UPLOAD_TYPE_NOT_CONFIGURED = "stapel_cdn.assets.W014"
W015_WATERMARK_UNUSABLE = "stapel_cdn.watermark.W015"
W016_PRIVATE_MEDIA_PUBLIC = "stapel_cdn.private.W016"
W017_PRIVATE_URL_AUDIENCE = "stapel_cdn.private.W017"
W018_HEIC_UNSANITIZABLE = "stapel_cdn.images.W018"
W019_SANITIZER_NOT_RUNNABLE = "stapel_cdn.images.W019"
E020_SANITIZER_NO_IMAGE_STACK = "stapel_cdn.images.E020"
W021_SOURCE_METADATA_PURGE_NOT_SCHEDULED = "stapel_cdn.tasks.W021"
W022_RETRY_NOT_SCHEDULED = "stapel_cdn.tasks.W022"
W023_COLLECT_NOT_SCHEDULED = "stapel_cdn.tasks.W023"
W024_SOURCE_LOCATION_KEPT = "stapel_cdn.images.W024"
W025_RETAINED_REFS_INVALID = "stapel_cdn.erasure.W025"
E006_MEDIA_ROOT_UNUSABLE = "stapel_cdn.storage.E006"
W026_STORAGE_NOT_VERIFIED = "stapel_cdn.storage.W026"
W027_MEDIA_ROOT_NOT_A_DIRECTORY = "stapel_cdn.storage.W027"
E028_COLLECTION_SETTINGS_INVALID = "stapel_cdn.collection.E028"
E029_VIDEO_PUBLISH_UNPROVEN = "stapel_cdn.media.E029"
W029_S3_NOT_CONNECTED = "stapel_cdn.storage.W029"
W030_SIGNED_URL_BASE_INVALID = "stapel_cdn.private.W030"
I031_SIGNED_URL_BASE_UNSET = "stapel_cdn.private.I031"
W032_SIGNED_LIFETIME_INVALID = "stapel_cdn.private.W032"
W033_VIDEO_NOT_CLEANED = "stapel_cdn.media.W033"


@checks.register("stapel_cdn")
def check_submodule_binaries(app_configs=None, **kwargs):
    """E001/E004 (images), E002/E003 (ffmpeg) — an enabled submodule cannot work."""
    from . import decoders
    from .conf import cdn_settings

    findings = []
    enabled = set(cdn_settings.ENABLED_SUBMODULES)

    # images: libvips is the one decoder on the image path. No libvips, no
    # image path — uploads cannot be validated, dimensions cannot be read,
    # variants cannot be generated.
    if "images" in enabled and not decoders.available():
        findings.append(
            checks.Error(
                "'images' is in STAPEL_CDN['ENABLED_SUBMODULES'] but pyvips "
                "is not importable — libvips is the only image decoder this "
                "library has. Upload validation cannot verify that a file is "
                "an image, Image.save() falls back to 1x1 placeholder "
                "dimensions, and variant generation cannot run at all. With "
                "STAPEL_CDN['STRIP_LOCATION_METADATA'] on (the default) every "
                "image upload is refused with 503 "
                "error.503.image_decoder_unavailable (see E020).",
                hint="Install the system libvips library (apt: "
                     "libvips-dev) and `pip install stapel-cdn[images]`, or "
                     "remove 'images' from ENABLED_SUBMODULES to run this "
                     "deployment as passthrough file storage.",
                id=E001_IMAGES_LIBRARY_MISSING,
            )
        )

    # images: libvips present, but this build cannot read a configured format.
    # Silent when there is no libvips at all — that is E001's subject, and
    # repeating every configured extension underneath it would bury the one
    # finding that matters.
    if "images" in enabled:
        for extension in decoders.undecodable_allowed_extensions():
            loaders = ", ".join(decoders.VIPS_LOADERS[extension])
            findings.append(
                checks.Error(
                    f"STAPEL_CDN['ALLOWED_IMAGE_EXTENSIONS'] declares "
                    f"{extension} allowed, but this libvips build has no "
                    f"loader for it ({loaders} not registered) — every "
                    f"{extension} upload is accepted by the extension "
                    f"allowlist and then refused with "
                    f"error.503.image_decoder_unavailable, which reads to the "
                    f"uploader as their file being rejected.",
                    hint=f"Install a libvips build that can read {extension} "
                         f"(apt: libvips-dev pulls libheif for HEIC/HEIF/AVIF; "
                         f"BMP needs the ImageMagick module), or remove "
                         f"{extension} from "
                         f"STAPEL_CDN['ALLOWED_IMAGE_EXTENSIONS'] so the "
                         f"setting stops advertising what this deployment "
                         f"cannot do.",
                    id=E004_IMAGE_FORMAT_UNDECODABLE,
                )
            )

    # video: VPS/prod-only, opt-in via ENABLED_SUBMODULES.
    if "video" in enabled and shutil.which("ffmpeg") is None:
        findings.append(
            checks.Error(
                "'video' is in STAPEL_CDN['ENABLED_SUBMODULES'] but the "
                "'ffmpeg' binary is not on PATH — VideoProcessingService "
                "cannot measure a video's dimensions or duration and cannot "
                "extract a poster frame. Every video this deployment stores "
                "answers cdn.describe with a null aspect, a null duration "
                "and no preview, so a UI has nothing to reserve space with.",
                hint="Install ffmpeg on this VPS/prod image (never the "
                     "stapel-studio devcontainer — cdn-modularity.md §3) "
                     "or remove 'video' from ENABLED_SUBMODULES. Rows "
                     "stored while it was missing carry meta_reason "
                     "'ffmpeg_missing'/'ffprobe_missing' — run "
                     "`manage.py cdn_backfill_media_meta --retry-degraded` "
                     "once the binary is there.",
                id=E002_VIDEO_BINARY_MISSING,
            )
        )

    # recordings: storage is always available; this only gates the
    # optional ffmpeg-audio compression pass.
    if "recordings" in enabled and shutil.which("ffmpeg") is None:
        findings.append(
            checks.Error(
                "'recordings' is in STAPEL_CDN['ENABLED_SUBMODULES'] but "
                "the 'ffmpeg' binary is not on PATH — a voice message gets "
                "neither its duration (ffprobe) nor its waveform strip "
                "(ffmpeg showwavespic), so a chat bubble has nothing to "
                "render but a filename. Audio STORAGE is unaffected "
                "(passthrough, no binary required), and so is the still-"
                "unimplemented compression pass.",
                hint="Install ffmpeg on this VPS/prod image or remove "
                     "'recordings' from ENABLED_SUBMODULES to keep "
                     "passthrough-only storage with no waveforms. Rows "
                     "stored while it was missing carry meta_reason "
                     "'ffmpeg_missing'/'ffprobe_missing' — run "
                     "`manage.py cdn_backfill_media_meta --retry-degraded` "
                     "once the binary is there.",
                id=E003_RECORDINGS_BINARY_MISSING,
            )
        )

    return findings


@checks.register("stapel_cdn")
def check_dedup_scope(app_configs=None, **kwargs):
    """W005/W006 — a ``DEDUP_SCOPE`` that means nothing: an unknown value, or
    ``global``, which is the same as ``owner`` since 0.37."""
    from .conf import cdn_settings
    from .ownership import SCOPE_GLOBAL, SCOPE_OWNER, VALID_DEDUP_SCOPES

    raw = str(cdn_settings.DEDUP_SCOPE or "").strip().lower()
    if raw not in VALID_DEDUP_SCOPES:
        return [
            checks.Warning(
                f"STAPEL_CDN['DEDUP_SCOPE'] is {cdn_settings.DEDUP_SCOPE!r}, "
                f"which is not one of {', '.join(VALID_DEDUP_SCOPES)}. The "
                f"module falls back to {SCOPE_OWNER!r}, so nothing leaks — but "
                f"the setting is not doing what it was written to do.",
                hint=f"Set it to {SCOPE_OWNER!r} or {SCOPE_GLOBAL!r}.",
                id=W005_DEDUP_SCOPE_INVALID,
            )
        ]
    if raw == SCOPE_GLOBAL:
        return [
            checks.Warning(
                "STAPEL_CDN['DEDUP_SCOPE'] is 'global', which is the same as "
                "'owner' since 0.37: every uploader of the same bytes gets a "
                "row of their own, and the bytes are stored once.",
                hint="Remove the setting.",
                id=W006_DEDUP_SCOPE_GLOBAL,
            )
        ]
    return []


@checks.register("stapel_cdn")
def check_owner_quotas(app_configs=None, **kwargs):
    """W007 — a per-owner ceiling nobody can act on.

    A warning rather than an error because the module keeps working: an
    unusable value falls back to the shipped default (``ownership.
    quota_ceiling``), so the deployment is bounded either way. It is reported
    because the failure mode is otherwise invisible — the operator who wrote
    ``MAX_BYTES_PER_OWNER = ""`` believes they configured something, and used
    to get "no ceiling at all" for it.
    """
    from .conf import cdn_settings
    from .ownership import QUOTA_CEILING_KEYS, QUOTA_UNLIMITED, quota_ceiling

    findings = []
    for key in QUOTA_CEILING_KEYS:
        raw = getattr(cdn_settings, key)
        if isinstance(raw, str) and raw.strip().lower() == QUOTA_UNLIMITED:
            continue
        if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
            continue
        findings.append(
            checks.Warning(
                f"STAPEL_CDN['{key}'] is {raw!r}, which is neither "
                f"{QUOTA_UNLIMITED!r} nor a positive number of "
                f"{'objects' if 'OBJECTS' in key else 'bytes'}. The module "
                f"falls back to its shipped default "
                f"({quota_ceiling(key)}) rather than treating an unusable "
                f"value as 'no ceiling', so storage stays bounded — but the "
                f"setting is not doing what it was written to do.",
                hint=f"Set a positive number, or {QUOTA_UNLIMITED!r} to "
                     f"remove the ceiling on purpose. 0 no longer means "
                     f"unlimited: opting out is an explicit act.",
                id=W007_QUOTA_CEILING_INVALID,
            )
        )
    return findings


def _declared_queue_names() -> set[str]:
    """Queue names this *process* can see, from Django settings alone.

    Three sources, and they are the only three a library gets:
    ``CELERY_TASK_QUEUES`` (kombu ``Queue`` objects, dicts or bare strings),
    ``CELERY_TASK_DEFAULT_QUEUE``, and any ``queue`` option pinned in
    ``CELERY_TASK_ROUTES``. A worker's ``-Q`` lives on a command line in a
    compose file; nothing here can read it.
    """
    from django.conf import settings

    names: set[str] = set()

    default_queue = getattr(settings, "CELERY_TASK_DEFAULT_QUEUE", None)
    if default_queue:
        names.add(str(default_queue))

    for entry in getattr(settings, "CELERY_TASK_QUEUES", None) or ():
        name = getattr(entry, "name", None)
        if name is None and isinstance(entry, dict):
            name = entry.get("name") or entry.get("queue")
        if name is None and isinstance(entry, str):
            name = entry
        if name:
            names.add(str(name))

    routes = getattr(settings, "CELERY_TASK_ROUTES", None) or {}
    if isinstance(routes, dict):
        for route in routes.values():
            if isinstance(route, dict) and route.get("queue"):
                names.add(str(route["queue"]))

    return names


@checks.register("stapel_cdn")
def check_variant_queues(app_configs=None, **kwargs):
    """W008 — a variant queue this deployment names and nothing here consumes.

    The defect this exists for was live: ``generate_thumbnails`` and
    ``generate_previews`` were pinned to the literal queues ``thumbnails``
    and ``previews`` inside ``tasks.py``. A deployment that shards per
    service by setting ``CELERY_TASK_DEFAULT_QUEUE`` ran **no** consumer on
    either, so uploads answered 201 with a full ladder of ``variant_*_url``s
    that 404'd forever, and no log line anywhere said so. The queue names are
    settings now (``THUMBNAILS_QUEUE`` / ``PREVIEWS_QUEUE``, default ``None``
    = the app's own default queue, which a vanilla worker already drains).

    **This check is deliberately narrow, and honest about why.** It fires
    only when the settings name an explicit queue that does not appear in
    anything this process can read — ``CELERY_TASK_QUEUES``,
    ``CELERY_TASK_DEFAULT_QUEUE``, ``CELERY_TASK_ROUTES``. A library cannot
    see the fleet's compose file, its systemd units or the ``-Q`` on a worker
    command line, so it cannot *prove* a consumer exists; it can only report
    that nothing in this process's own configuration corroborates the name.
    Deployment-level verification (does a worker for this queue actually
    exist in the deploy?) is ADO-class and lives in stapel-tools, next to
    ADO005 — the same family of "installed, configured, and nobody running
    the process that makes it true".

    Silent by construction in the default single-queue posture: both
    settings unset means both sends carry no ``queue`` option at all, and
    there is nothing to corroborate.
    """
    from .conf import cdn_settings
    from .tasks import QUEUE_SETTINGS

    named = []
    for setting_key in sorted(set(QUEUE_SETTINGS.values())):
        raw = getattr(cdn_settings, setting_key, None)
        value = str(raw).strip() if raw else ""
        if value:
            named.append((setting_key, value))
    if not named:
        return []

    declared = _declared_queue_names()
    unproven = [(key, value) for key, value in named if value not in declared]
    if not unproven:
        return []

    listed = ", ".join(f"STAPEL_CDN['{key}']={value!r}" for key, value in unproven)
    return [
        checks.Warning(
            f"{listed} — this deployment routes variant generation to a "
            f"queue no Django-visible setting mentions "
            f"(CELERY_TASK_QUEUES, CELERY_TASK_DEFAULT_QUEUE, "
            f"CELERY_TASK_ROUTES). If no worker consumes it, uploads still "
            f"answer 201 with every variant_<size>_url filled in and every "
            f"one of them 404s forever — the failure is invisible from both "
            f"ends.",
            hint=(
                "Confirm a worker drains it (`celery -A <app> worker -Q "
                f"{unproven[0][1]}`), declare it in CELERY_TASK_QUEUES so "
                "this check can see it, or drop the setting to send on the "
                "app's default queue. This library cannot read your compose "
                "file or worker command line, so it cannot verify the "
                "consumer — that is an ADO-class check over the deployment "
                "in stapel-tools (stapel-adoption-lint), the same family as "
                "ADO005. Either way, schedule "
                "stapel_cdn.tasks.get_cdn_beat_schedule() so "
                "retry_unprocessed picks up what a lost message stranded."
            ),
            id=W008_VARIANT_QUEUE_UNPROVEN,
        )
    ]


@checks.register("stapel_cdn")
def check_sweep_beat_schedule(app_configs=None, **kwargs):
    """W013 — this process runs beat and nothing sweeps unclaimed media.

    Every upload starts zero-ref with a TTL; ``services.sweep_unclaimed``
    is the only thing that ever reaps what stays unclaimed, and it only
    runs if somebody schedules it. The dangerous deployment is not the one
    with no beat schedule (it plausibly sweeps from cron — this check
    cannot see a crontab and does not pretend to); it is the one whose
    ``CELERY_BEAT_SCHEDULE`` proves beat IS this fleet's scheduler and
    carries entries for other libraries but not this one. There, unclaimed
    media accumulates without bound and nothing ever looks broken: the
    upload succeeded, the draft was abandoned, and the bytes stay.

    Silent when ``collect_released`` is scheduled instead: a deployment with
    media older than claims runs that one alone, on purpose, because the sweep
    deletes whatever has no claim.

    A warning, not an error — storage filling up is a degradation the
    operator may be handling elsewhere, not a boot-stopper.
    """
    from django.conf import settings

    from .tasks import COLLECT_TASK_NAME, SWEEP_TASK_NAME

    schedule = getattr(settings, "CELERY_BEAT_SCHEDULE", None) or {}
    if not schedule:
        return []
    for entry in schedule.values():
        if isinstance(entry, dict) and entry.get("task") in (SWEEP_TASK_NAME, COLLECT_TASK_NAME):
            return []
    return [
        checks.Warning(
            f"CELERY_BEAT_SCHEDULE has no entry for {SWEEP_TASK_NAME}: this "
            "process runs beat for other work, but nothing reaps unclaimed "
            "media, so every upload that is never attached to an entity (or "
            "is detached from its last one) is kept forever regardless of "
            "STAPEL_CDN['UNCLAIMED_TTL_HOURS'].",
            hint=(
                "Schedule get_cdn_collect_beat_schedule() (stapel_cdn.tasks): it "
                "deletes only media whose last reference was released. "
                "get_cdn_beat_schedule() also schedules the sweep, which deletes "
                "EVERY upload without a claim after 48 h: only for a host where "
                "each holder of media sends claims."
            ),
            id=W013_SWEEP_NOT_SCHEDULED,
        )
    ]


@checks.register("stapel_cdn")
def check_collect_beat_schedule(app_configs=None, **kwargs):
    """W023 — this process runs beat and nothing deletes released media.

    The same evidence and the same blind spot as W013: silent without any beat
    schedule (a host may run ``cdn_collect_released`` from cron). Also silent
    with the unclaimed sweep scheduled, which deletes released objects as well.
    It cannot see whether claims are in use: in a split deployment the models
    that send them live in other processes.
    """
    from django.conf import settings

    from .tasks import COLLECT_TASK_NAME, SWEEP_TASK_NAME

    schedule = getattr(settings, "CELERY_BEAT_SCHEDULE", None) or {}
    tasks = {e.get("task") for e in schedule.values() if isinstance(e, dict)}
    if not schedule or tasks & {COLLECT_TASK_NAME, SWEEP_TASK_NAME}:
        return []
    return [
        checks.Warning(
            f"CELERY_BEAT_SCHEDULE has no entry for {COLLECT_TASK_NAME}: a file "
            "whose last reference was released (a deleted message, a replaced "
            "photo) keeps its row and its bytes forever. Files of an erased "
            "account are not affected; they are deleted on release.",
            hint=(
                "Add **get_cdn_collect_beat_schedule() to CELERY_BEAT_SCHEDULE "
                "(stapel_cdn.tasks), or run `manage.py cdn_collect_released` from "
                "cron. It never deletes an object that nothing ever claimed."
            ),
            id=W023_COLLECT_NOT_SCHEDULED,
        )
    ]


@checks.register("stapel_cdn")
def check_source_location(app_configs=None, **kwargs):
    """W024 — the location taken out of the files is kept in the database."""
    from .conf import cdn_settings

    if not (
        cdn_settings.STRIP_LOCATION_METADATA
        and cdn_settings.PRESERVE_SOURCE_METADATA
        and cdn_settings.PRESERVE_SOURCE_LOCATION
    ):
        return []
    return [
        checks.Warning(
            "STAPEL_CDN['PRESERVE_SOURCE_LOCATION'] is on: the place every photo was "
            "taken is removed from the file and kept in Image.source_metadata, "
            "readable with the permission cdn.view_image_source_metadata.",
            hint="Leave it off (the default) unless operators need the coordinates. "
                 "Copies already stored are cleaned by "
                 "`manage.py cdn_drop_source_location --apply`.",
            id=W024_SOURCE_LOCATION_KEPT,
        )
    ]


@checks.register("stapel_cdn")
def check_collection_settings(app_configs=None, **kwargs):
    """E028 — a grace period or the switch of the collection says nothing usable.

    An Error: whoever wrote ``0`` or ``"off"`` meant to stop the deletion, and
    ``COLLECT_RELEASED`` is the way to say it.
    """
    from .collection import TTL_KEYS, InvalidTTL, collector_switch, ttl_hours
    from .conf import cdn_settings

    found = []
    for key in TTL_KEYS:
        try:
            ttl_hours(key)
        except InvalidTTL as exc:
            found.append(str(exc))
    if collector_switch() is None:
        found.append(
            f"STAPEL_CDN['COLLECT_RELEASED'] is {cdn_settings.COLLECT_RELEASED!r}, neither "
            "True nor False. Released media are kept until it is."
        )
    return [
        checks.Error(
            message,
            hint="To keep released media, set STAPEL_CDN['COLLECT_RELEASED'] = False. To "
                 "keep uploads that nothing claimed, do not schedule sweep_unclaimed.",
            id=E028_COLLECTION_SETTINGS_INVALID,
        )
        for message in found
    ]


#: Settings that say S3 by their own name, and values that do.
_S3_KEY = re.compile(r"(^|_)(S3|AWS|BOTO3?)(_|$)", re.IGNORECASE)
_S3_VALUE = re.compile(r"^s3(://|$)", re.IGNORECASE)


def _names_s3(key, value) -> bool:
    if _S3_KEY.search(str(key)):
        return True
    if re.search("STORAGE|BACKEND", str(key), re.IGNORECASE):
        return re.search("s3|boto", repr(value), re.IGNORECASE) is not None
    values = value if isinstance(value, (list, tuple, set, frozenset)) else [value]
    return any(isinstance(v, str) and _S3_VALUE.match(v) for v in values)


@checks.register("stapel_cdn")
def check_s3_not_connected(app_configs=None, **kwargs):
    """W029 — ``STAPEL_CDN`` names S3. Django's ``STORAGES`` and an installed
    boto3 say nothing about this library and are not looked at."""
    from django.conf import settings

    configured = getattr(settings, "STAPEL_CDN", None)
    named = sorted(
        str(key) for key, value in (configured.items() if isinstance(configured, dict) else ())
        if _names_s3(key, value)
    )
    if not named:
        return []
    return [
        checks.Warning(
            f"STAPEL_CDN names S3 ({', '.join(named)}), and stapel-cdn has no S3 storage: "
            "media are written to MEDIA_ROOT on the local file system.",
            hint="Remove these settings and keep MEDIA_ROOT on a volume that every process "
                 "of this service mounts.",
            id=W029_S3_NOT_CONNECTED,
        )
    ]


@checks.register("stapel_cdn")
def check_retained_refs(app_configs=None, **kwargs):
    """W025 — an ``ERASURE_RETAINED_REFS`` entry that can match nothing."""
    from .conf import cdn_settings
    from .marks import as_entries, is_holder_kind

    bad = [v for v in as_entries(cdn_settings.ERASURE_RETAINED_REFS) if not is_holder_kind(v)]
    if not bad:
        return []
    return [
        checks.Warning(
            f"STAPEL_CDN['ERASURE_RETAINED_REFS'] has entries that are not "
            f"'<service>/<entity_type>': {', '.join(repr(v) for v in bad)}. They are "
            "ignored, so files those holders keep hold account erasures open.",
            hint="Use the first two segments of a reference as stored in `refs`, "
                 "e.g. 'workspaces/workspace'.",
            id=W025_RETAINED_REFS_INVALID,
        )
    ]


@checks.register("stapel_cdn")
def check_media_root(app_configs=None, **kwargs):
    """E006 — ``MEDIA_ROOT`` is empty, which means the working directory of
    whatever process reads it. W027 — in this process it does not exist or is
    not a directory.
    """
    import os

    from django.conf import settings

    root = str(settings.MEDIA_ROOT or "")
    hint = (
        "Set it to the directory the media files are served from, the same volume "
        "in every process of this service (web, workers, event consumers)."
    )
    if not root:
        return [checks.Error("MEDIA_ROOT is empty.", hint=hint, id=E006_MEDIA_ROOT_UNUSABLE)]
    if os.path.isdir(root):
        return []
    return [
        checks.Warning(
            "MEDIA_ROOT does not exist or is not a directory in this process.",
            hint=f"{hint} On a new installation the first upload creates it. This becomes "
                 "an Error in the next minor version.",
            id=W027_MEDIA_ROOT_NOT_A_DIRECTORY,
        )
    ]


#: Commands that receive claims and erasures; none has a start hook of its own.
CONSUMER_COMMANDS = ("consume_actions", "consume_cdn_events", "serve_functions")


def _served_storage_messages(process: str) -> list:
    from .storage_identity import GOOD, UNADOPTED, UNPINNED, report_states

    found = report_states(process)
    bad = [f"{label}: {state}" for label, state in found.items() if state not in GOOD]
    if not bad:
        return []
    return [
        checks.Warning(
            f"This process does not see the storage media files are served from "
            f"({', '.join(bad)}). It deletes no file, and an erasure it handles stays open "
            "until a process that does see it runs cdn_collect_released.",
            hint="Mount the media volume of the web process here at MEDIA_ROOT; verify with "
                 "`manage.py cdn_probe_storage`."
                 + (" `unadopted`: the volume carries another database's marker; if it is the "
                    "right one, `manage.py cdn_probe_storage --adopt`."
                    if UNADOPTED in found.values() else "")
                 + (" `unpinned`: if this is that volume and the missing files are lost, "
                    "`manage.py cdn_probe_storage --adopt --assert-serving-volume`."
                    if UNPINNED in found.values() else ""),
            id=W026_STORAGE_NOT_VERIFIED,
        )
    ]


@checks.register("stapel_cdn")
def check_consumer_storage(app_configs=None, **kwargs):
    """W026 when a consumer starts: this process does not see the storage the
    files are served from.

    It reads the database, so it does so for :data:`CONSUMER_COMMANDS` only.
    It cannot see the other processes: run ``cdn_probe_storage`` in each.
    """
    import sys

    command = sys.argv[1] if len(sys.argv) > 1 else ""
    return _served_storage_messages(command) if command in CONSUMER_COMMANDS else []


@checks.register(checks.Tags.database)
def check_served_storage(app_configs=None, databases=None, **kwargs):
    """W026 with ``manage.py check --database default``."""
    import sys

    # Not tagged "stapel_cdn": `check --tag stapel_cdn` reads no database.
    # `migrate` runs the database checks too, in a job that needs no media.
    return _served_storage_messages("manage.py check") if databases and "check" in sys.argv[:2] else []


@checks.register("stapel_cdn")
def check_retry_beat_schedule(app_configs=None, **kwargs):
    """W022 — ``CELERY_BEAT_SCHEDULE`` has entries, none for the retry.

    ``tasks.retry_unprocessed`` is the only thing that picks up an upload
    whose processing message was lost. The check reads that one setting, so
    it is silent when the schedule may live elsewhere: no entries at all (a
    timer may call the task), or django-celery-beat, whose schedule is in the
    database.
    """
    from django.apps import apps
    from django.conf import settings

    from .tasks import RETRY_TASK_NAME

    schedule = getattr(settings, "CELERY_BEAT_SCHEDULE", None) or {}
    scheduler = str(getattr(settings, "CELERY_BEAT_SCHEDULER", None) or "")
    in_database = "django_celery_beat" in scheduler or apps.is_installed("django_celery_beat")
    if not schedule or in_database:
        return []
    for entry in schedule.values():
        if isinstance(entry, dict) and entry.get("task") == RETRY_TASK_NAME:
            return []
    return [
        checks.Warning(
            f"CELERY_BEAT_SCHEDULE schedules other work but has no entry for "
            f"{RETRY_TASK_NAME}: unless it is scheduled elsewhere, an upload "
            "whose processing message was lost is never retried and its "
            "variant URLs 404 forever.",
            hint=(
                "Add this entry to CELERY_BEAT_SCHEDULE: "
                f"'cdn-retry-unprocessed-images': {{'task': '{RETRY_TASK_NAME}', "
                "'schedule': crontab(minute='*/5')}. If the retry is scheduled "
                "outside `CELERY_BEAT_SCHEDULE`, silence this check instead."
            ),
            id=W022_RETRY_NOT_SCHEDULED,
        )
    ]


@checks.register("stapel_cdn")
def check_source_metadata_purge_schedule(app_configs=None, **kwargs):
    """W021 — a retention is set, this process runs beat, nothing purges.

    ``SOURCE_METADATA_RETENTION_DAYS`` promises that what uploads carried
    (GPS included) is cleared after N days; only
    ``tasks.purge_source_metadata`` keeps that promise. Same shape and the
    same blind spot as W013: silent without any beat schedule (a host may
    run ``manage.py cdn_purge_source_metadata`` from cron, which this check
    cannot see).
    """
    from django.conf import settings

    from .source_metadata import retention_days
    from .tasks import PURGE_SOURCE_METADATA_TASK_NAME

    try:
        days = retention_days()
    except (TypeError, ValueError):
        days = 0
    schedule = getattr(settings, "CELERY_BEAT_SCHEDULE", None) or {}
    if days is None or not schedule:
        return []
    for entry in schedule.values():
        if isinstance(entry, dict) and entry.get("task") == PURGE_SOURCE_METADATA_TASK_NAME:
            return []
    return [
        checks.Warning(
            f"STAPEL_CDN['SOURCE_METADATA_RETENTION_DAYS'] is set but "
            f"CELERY_BEAT_SCHEDULE has no entry for {PURGE_SOURCE_METADATA_TASK_NAME}: "
            "image source metadata (GPS included) is kept past the retention "
            "the setting promises.",
            hint=(
                "CELERY_BEAT_SCHEDULE = {**get_cdn_beat_schedule(), ...} "
                "(stapel_cdn.tasks) — or run `manage.py cdn_purge_source_metadata` "
                "from cron on a host that schedules outside beat."
            ),
            id=W021_SOURCE_METADATA_PURGE_NOT_SCHEDULED,
        )
    ]


@checks.register("stapel_cdn")
def check_media_kinds(app_configs=None, **kwargs):
    """W009 — a ``MEDIA_KINDS`` overlay entry that does not parse.

    The registry is read on every ``cdn.describe``, so a malformed entry
    would otherwise surface as a 500 on somebody's attachment. A warning
    rather than an error because the failure is contained: nothing renders
    against a kind that could not be built, and the shipped kinds still
    resolve — but the host wrote an entry that is doing nothing.
    """
    from .kinds import MediaKindConfigError, get_media_kinds

    try:
        get_media_kinds()
    except MediaKindConfigError as exc:
        return [
            checks.Warning(
                str(exc),
                hint="An entry is {'model': 'image'|'video'|'audio'|'file', "
                     "'extensions': (...), 'asset_types': (...), 'preview': "
                     "'blur'|'poster'|'waveform'|None, 'animated': bool}, or "
                     "None to remove a builtin kind.",
                id=W009_MEDIA_KINDS_INVALID,
            )
        ]
    return []


@checks.register("stapel_cdn")
def check_media_tools(app_configs=None, **kwargs):
    """W010 — half of ffmpeg is installed, which is worse than neither.

    ffmpeg and ffprobe normally ship together, and E002/E003 above probe
    for ``ffmpeg``. A deployment that has one without the other (a slim
    image that copied a single binary, a distro that splits the package)
    passes those checks and then silently produces attachments with a
    waveform and no duration, or a duration and no poster — a partial
    result that looks like a partial *file* rather than a partial install.
    Only reported once a submodule that uses them is enabled.
    """
    from . import probes
    from .conf import cdn_settings

    enabled = set(cdn_settings.ENABLED_SUBMODULES)
    if not enabled & {"video", "recordings"}:
        return []

    missing = []
    if not probes.ffmpeg_available():
        missing.append("ffmpeg")
    if not probes.ffprobe_available():
        missing.append("ffprobe")
    # Both missing is E002/E003's subject; this is about the split install.
    if len(missing) != 1:
        return []

    absent = missing[0]
    present = "ffprobe" if absent == "ffmpeg" else "ffmpeg"
    lost = (
        "poster frames and waveform strips"
        if absent == "ffmpeg"
        else "durations and video dimensions"
    )
    return [
        checks.Warning(
            f"'{present}' is on PATH but '{absent}' is not. The media "
            f"metadata pass will produce {lost} for nothing it stores, and "
            f"every affected row records meta_reason "
            f"'{absent}_missing' — the attachment looks half-broken to a UI "
            f"while the deployment looks correctly configured.",
            hint=f"Install the full ffmpeg suite (it ships '{absent}' too) "
                 f"on this image, then run `manage.py "
                 f"cdn_backfill_media_meta --retry-degraded`.",
            id=W010_MEDIA_TOOL_MISSING,
        )
    ]


@checks.register("stapel_cdn")
def check_preview_budget(app_configs=None, **kwargs):
    """W011 — an inline-preview budget nobody can act on.

    A warning, not an error, for the reason W007 is: the module stays
    bounded either way (``metadata.preview_budget`` falls back to the
    shipped default rather than treating an unusable value as "no limit").
    It is reported because the operator who wrote
    ``MICRO_PREVIEW_MAX_BYTES = "8kb"`` believes they raised the ceiling.
    """
    from .conf import cdn_settings
    from .metadata import DEFAULT_PREVIEW_BUDGET

    raw = cdn_settings.MICRO_PREVIEW_MAX_BYTES
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return []
    return [
        checks.Warning(
            f"STAPEL_CDN['MICRO_PREVIEW_MAX_BYTES'] is {raw!r}, which is not "
            f"a positive number of bytes. The module falls back to "
            f"{DEFAULT_PREVIEW_BUDGET} rather than inlining unbounded base64 "
            f"into every attachment payload — but the setting is not doing "
            f"what it was written to do.",
            hint="Set a positive byte count measured on the finished data: "
                 "URI (a 16px WebP LQIP is ~300-800 B, a waveform strip "
                 "~1.5-3 KB). There is no 'unlimited': base64 in a JSON "
                 "payload is page weight, and page weight has a ceiling.",
            id=W011_PREVIEW_BUDGET_INVALID,
        )
    ]


@checks.register("stapel_cdn")
def check_describe_seam(app_configs=None, **kwargs):
    """E005/W012 — the guard and the rate of ``POST /describe/``.

    Both settings are resolved per request rather than pinned at import, which
    is what lets a host swap them without subclassing a view — and also what
    would otherwise turn an authoring mistake into a 500 on every attachment a
    page tries to draw, discovered from an error rate. The same argument as
    W009: a registry read inside a request is checked at boot.

    E005 for a dotted path that will not import or a rate DRF cannot parse:
    the endpoint cannot be served at all in this deployment. W012 for an
    empty guard: DRF reads no permission classes as "everyone passes", so a
    blank list publishes the endpoint to anonymous callers — which is a
    legitimate deployment, but one that says so with ``AllowAny``.
    """
    from django.utils.module_loading import import_string
    from rest_framework.throttling import SimpleRateThrottle

    from .conf import cdn_settings

    errors = []

    guard = cdn_settings.DESCRIBE_PERMISSIONS
    for dotted_path in guard or []:
        try:
            import_string(dotted_path)
        except ImportError as exc:
            errors.append(
                checks.Error(
                    f"STAPEL_CDN['DESCRIBE_PERMISSIONS'] names "
                    f"{dotted_path!r}, which does not import ({exc}). The "
                    f"guard is resolved per request, so every POST "
                    f"/cdn/api/v1/describe/ would answer 500 — no attachment "
                    f"on any page could be described.",
                    hint="Name an importable DRF permission class. The "
                         "default is stapel_cdn.permissions."
                         "IsAuthenticatedOrService (the seam the read "
                         "endpoints use); see CONFIG.MD.",
                    id=E005_DESCRIBE_SEAM_UNUSABLE,
                )
            )

    if not guard:
        errors.append(
            checks.Warning(
                "STAPEL_CDN['DESCRIBE_PERMISSIONS'] is empty, so POST "
                "/cdn/api/v1/describe/ has NO guard: DRF reads no permission "
                "classes as 'everyone passes'. Any anonymous caller holding a "
                "media ref can resolve its render metadata.",
                hint="If that is intended, say it: "
                     "['rest_framework.permissions.AllowAny'] — and set "
                     "DESCRIBE_ANON_THROTTLE, which is then the only brake. "
                     "Otherwise restore the default, "
                     "['stapel_cdn.permissions.IsAuthenticatedOrService'].",
                id=W012_DESCRIBE_GUARD_EMPTY,
            )
        )

    for key in ("DESCRIBE_THROTTLE", "DESCRIBE_ANON_THROTTLE"):
        rate = getattr(cdn_settings, key)
        if not rate:
            # Falsy is "no throttle for this class of caller", not a mistake.
            continue
        try:
            SimpleRateThrottle.parse_rate(None, rate)
        except (ValueError, TypeError, IndexError, AttributeError):
            errors.append(
                checks.Error(
                    f"STAPEL_CDN[{key!r}] is {rate!r}, which DRF cannot parse "
                    f"as a throttle rate. The rate is read per request, so "
                    f"every POST /cdn/api/v1/describe/ would answer 500.",
                    hint="Use '<number>/<second|minute|hour|day>', e.g. "
                         "'60/min'. Leave it empty to run that class of "
                         "caller unthrottled.",
                    id=E005_DESCRIBE_SEAM_UNUSABLE,
                )
            )

    return errors


__all__ = [
    "E001_IMAGES_LIBRARY_MISSING",
    "E004_IMAGE_FORMAT_UNDECODABLE",
    "E002_VIDEO_BINARY_MISSING",
    "E003_RECORDINGS_BINARY_MISSING",
    "W005_DEDUP_SCOPE_INVALID",
    "W006_DEDUP_SCOPE_GLOBAL",
    "W007_QUOTA_CEILING_INVALID",
    "W008_VARIANT_QUEUE_UNPROVEN",
    "W009_MEDIA_KINDS_INVALID",
    "W010_MEDIA_TOOL_MISSING",
    "W011_PREVIEW_BUDGET_INVALID",
    "E005_DESCRIBE_SEAM_UNUSABLE",
    "W012_DESCRIBE_GUARD_EMPTY",
    "W013_SWEEP_NOT_SCHEDULED",
    "W014_UPLOAD_TYPE_NOT_CONFIGURED",
    "W022_RETRY_NOT_SCHEDULED",
    "W023_COLLECT_NOT_SCHEDULED",
    "W024_SOURCE_LOCATION_KEPT",
    "W025_RETAINED_REFS_INVALID",
    "E006_MEDIA_ROOT_UNUSABLE",
    "W026_STORAGE_NOT_VERIFIED",
    "W027_MEDIA_ROOT_NOT_A_DIRECTORY",
    "check_collect_beat_schedule",
    "check_retained_refs",
    "check_source_location",
    "check_describe_seam",
    "check_dedup_scope",
    "check_media_kinds",
    "check_media_tools",
    "check_owner_quotas",
    "check_preview_budget",
    "check_retry_beat_schedule",
    "check_submodule_binaries",
    "check_sweep_beat_schedule",
    "check_variant_queues",
]


@checks.register("stapel_cdn")
def check_default_upload_type(app_configs=None, **kwargs):
    """W014 — the fixed type ``/upload/image/`` stores is not storable.

    ``Image.type``'s choices, the emitted ``TypeEnum`` and the ref prefixes
    that route to ``Image`` are all generated from
    ``STAPEL_CDN["ASSET_TYPES"]``. So is the type this endpoint stores, since
    0.23.0 — before that it was the literal ``"product"``, which the shipped
    default does not contain, and the endpoint answered 400 to every upload on
    an out-of-the-box install while the contract it emitted declared a 201.

    Reading the type from the setting makes the two agree by construction,
    with one hole left: a deployment can still name a ``DEFAULT_UPLOAD_TYPE``
    that is not in its own ``ASSET_TYPES``, or leave ``ASSET_TYPES`` empty. In
    both cases the endpoint correctly refuses — and a refusal that is correct
    for a reason nobody can see from the response is precisely what a boot
    check is for. W-level: the rest of the module works, and a deployment that
    never uses this endpoint is entitled to the configuration.
    """
    from .conf import cdn_settings
    from .models import get_default_upload_type, get_image_type_choices

    valid = [choice[0] for choice in get_image_type_choices()]
    if not valid:
        return [
            checks.Warning(
                'STAPEL_CDN["ASSET_TYPES"] is empty, so Image.type has no '
                "valid value and POST /upload/image/ refuses every upload "
                "with error.400.invalid_image_type.",
                hint=(
                    "Name at least one asset type. The shipped default is "
                    '("avatar",); a host that overrode ASSET_TYPES with an '
                    "empty collection almost certainly meant to extend it."
                ),
                id=W014_UPLOAD_TYPE_NOT_CONFIGURED,
            )
        ]

    named = cdn_settings.DEFAULT_UPLOAD_TYPE
    if named and named not in valid:
        return [
            checks.Warning(
                f'STAPEL_CDN["DEFAULT_UPLOAD_TYPE"] is {named!r}, which is '
                f"not in ASSET_TYPES ({', '.join(sorted(valid))}). "
                "POST /upload/image/ refuses every upload with "
                "error.400.invalid_image_type, because a row of that type "
                "would not be a member of Image.type's own choices and the "
                "emitted TypeEnum would not admit it.",
                hint=(
                    f"Add {named!r} to ASSET_TYPES, or point "
                    "DEFAULT_UPLOAD_TYPE at a type that is already there. "
                    "Leaving DEFAULT_UPLOAD_TYPE unset makes callers name "
                    "the type (the request's `type` field) whenever "
                    "ASSET_TYPES has more than one entry."
                ),
                id=W014_UPLOAD_TYPE_NOT_CONFIGURED,
            )
        ]

    # Belt: the resolver must answer something storable whenever the two
    # settings agree. A future edit that reintroduces a literal fails here.
    resolved = get_default_upload_type()
    if resolved is not None and resolved not in valid:
        return [
            checks.Warning(
                f"the type POST /upload/image/ would store ({resolved!r}) is "
                f"not in ASSET_TYPES ({', '.join(sorted(valid))}).",
                hint=(
                    "This is a library bug, not a configuration one: the "
                    "stored type is meant to be read from ASSET_TYPES. "
                    "Please report it."
                ),
                id=W014_UPLOAD_TYPE_NOT_CONFIGURED,
            )
        ]
    return []


@checks.register("stapel_cdn")
def check_watermarks(app_configs=None, **kwargs):
    """W015 — a per-site watermark that would silently not be drawn."""
    import os

    from .conf import cdn_settings
    from .watermarks import POSITIONS

    specs = cdn_settings.WATERMARKS or {}
    found = []
    if not isinstance(specs, dict):
        return [
            checks.Warning(
                'STAPEL_CDN["WATERMARKS"] must be a dict of site key -> spec.',
                id=W015_WATERMARK_UNUSABLE,
            )
        ]
    for key, spec in specs.items():
        path = str((spec or {}).get("PATH") or "")
        if not path or not os.access(path, os.R_OK):
            found.append(
                checks.Warning(
                    f'STAPEL_CDN["WATERMARKS"][{key!r}]["PATH"] ({path!r}) is not '
                    "a readable file; that site's renditions stay clean.",
                    id=W015_WATERMARK_UNUSABLE,
                )
            )
        position = (spec or {}).get("POSITION")
        if position and position not in POSITIONS:
            found.append(
                checks.Warning(
                    f'STAPEL_CDN["WATERMARKS"][{key!r}]["POSITION"] is {position!r}; '
                    f"expected one of {', '.join(POSITIONS)} (bottom-right is used).",
                    id=W015_WATERMARK_UNUSABLE,
                )
            )
    default = cdn_settings.WATERMARK_DEFAULT_SITE
    if default and default not in specs:
        found.append(
            checks.Warning(
                f'STAPEL_CDN["WATERMARK_DEFAULT_SITE"] is {default!r}, which has no '
                "WATERMARKS entry.",
                id=W015_WATERMARK_UNUSABLE,
            )
        )
    return found


@checks.register("stapel_cdn")
def check_private_media_urls(app_configs=None, **kwargs):
    """W016 — private objects are handed out on the public media route.

    What this cannot see: whether the web server in front actually denies the
    private and protected prefixes. That is measured from outside by
    ``manage.py cdn_probe_private_media``, which fetches a canary through
    the public media URL.
    """
    from .conf import cdn_settings
    from .protected import PRIVATE_URLS_PUBLIC, private_prefix, private_urls_mode

    found = []
    raw = str(cdn_settings.PRIVATE_MEDIA_URLS or "").strip().lower()
    if private_urls_mode() == PRIVATE_URLS_PUBLIC and private_prefix():
        found.append(
            checks.Warning(
                'STAPEL_CDN["PRIVATE_MEDIA_URLS"] is "public": documents, archives '
                f"and voice notes under {private_prefix()!r} are handed out as "
                "public media URLs, readable by anyone who learns one.",
                hint='Use "signed" (the default) and deny the prefix on the public '
                "media route; verify with manage.py cdn_probe_private_media.",
                id=W016_PRIVATE_MEDIA_PUBLIC,
            )
        )
    elif raw not in ("signed", "public"):
        found.append(
            checks.Warning(
                f'STAPEL_CDN["PRIVATE_MEDIA_URLS"] is {cdn_settings.PRIVATE_MEDIA_URLS!r}; '
                'expected "signed" or "public". Treated as "signed".',
                id=W016_PRIVATE_MEDIA_PUBLIC,
            )
        )
    if not private_prefix():
        found.append(
            checks.Warning(
                'STAPEL_CDN["PRIVATE_MEDIA_PREFIX"] is empty: documents, archives '
                "and voice notes are stored beside public media and their URLs "
                "are public.",
                hint='Set it (default "private") and deny it on the public media route.',
                id=W016_PRIVATE_MEDIA_PUBLIC,
            )
        )
    return found


@checks.register("stapel_cdn")
def check_video_publish_unproven(app_configs=None, **kwargs):
    """E029 — ``VIDEO_PUBLISH_UNPROVEN`` is neither ``"copy"`` nor ``"withhold"``."""
    from .conf import cdn_settings
    from .video_place import publish_unproven_is_valid

    if publish_unproven_is_valid():
        return []
    return [
        checks.Error(
            f"STAPEL_CDN['VIDEO_PUBLISH_UNPROVEN'] is {cdn_settings.VIDEO_PUBLISH_UNPROVEN!r}; "
            'it is read as "withhold".',
            hint='Set it to "copy" or "withhold".', id=E029_VIDEO_PUBLISH_UNPROVEN,
        )
    ]


@checks.register("stapel_cdn")
def check_video_cleaning(app_configs=None, **kwargs):
    """W033 — videos are accepted and this process has no ffmpeg to write them
    without their metadata, whatever ``ENABLED_SUBMODULES`` says."""
    from . import video_clean
    from .conf import cdn_settings

    if not cdn_settings.ALLOWED_VIDEO_EXTENSIONS or video_clean.available():
        return []
    strict = cdn_settings.VIDEO_REQUIRE_CLEAN is True
    return [
        checks.Warning(
            "Videos are accepted and ffmpeg or ffprobe is not on PATH. "
            + ("Every video upload answers 503 (VIDEO_REQUIRE_CLEAN)." if strict else
               "They are stored as they come, with their metadata, and the answer says "
               '"metadata_removed": false.'),
            hint="Install ffmpeg in the image of the web process and of the worker, or set "
                 'STAPEL_CDN["ALLOWED_VIDEO_EXTENSIONS"] to an empty list.',
            id=W033_VIDEO_NOT_CLEANED,
        )
    ]


@checks.register("stapel_cdn")
def check_signed_url_base(app_configs=None, **kwargs):
    """W030 — ``SIGNED_URL_BASE`` is not an address and is not used. I031 — a
    site on another origin calls this API (its CORS settings say so) and signed
    links are relative: a client that does not resolve them against the API's
    address asks the site for them."""
    from django.conf import settings

    from .conf import cdn_settings
    from .protected import signed_url_base

    if signed_url_base():
        return []
    if cdn_settings.SIGNED_URL_BASE:
        return [
            checks.Warning(
                f'STAPEL_CDN["SIGNED_URL_BASE"] is {cdn_settings.SIGNED_URL_BASE!r}, which is '
                "not an absolute http(s) address. It is ignored: signed links are relative.",
                hint='Write scheme and host: "https://api.example.com".',
                id=W030_SIGNED_URL_BASE_INVALID,
            )
        ]
    if not any(getattr(settings, key, None) for key in (
        "CORS_ALLOWED_ORIGINS", "CORS_ALLOWED_ORIGIN_REGEXES", "CORS_ALLOW_ALL_ORIGINS",
    )):
        return []
    return [
        checks.Info(
            "A site on another origin calls this API (CORS_* names one), and signed media "
            "links are relative to the API.",
            hint='Set STAPEL_CDN["SIGNED_URL_BASE"] to the public address of the API, '
                 '"https://api.example.com", unless every client resolves the links against it.',
            id=I031_SIGNED_URL_BASE_UNSET,
        )
    ]


@checks.register("stapel_cdn")
def check_signed_lifetimes(app_configs=None, **kwargs):
    """W032 — a lifetime of signed links is no number of seconds above zero:
    no link of that kind opens."""
    from .conf import cdn_settings, host_has_set
    from .protected import lifetime

    found = []
    for key, kind in (
        ("SIGNED_MEDIA_TTL_SECONDS", "documents, archives and protected images"),
        ("SIGNED_VIDEO_TTL_SECONDS", "private videos"),
        ("SIGNED_AUDIO_TTL_SECONDS", "recordings"),
    ):
        if not host_has_set(key):
            continue
        try:
            usable = lifetime(key) > 0
        except (TypeError, ValueError, OverflowError):
            usable = False
        if not usable:
            found.append(
                checks.Warning(
                    f"{key} is {getattr(cdn_settings, key)!r}, which is not a whole number of "
                    f"seconds above zero. Signed links to {kind} do not open.",
                    hint=f"Write the seconds as a number ({key}=3600), or leave it out for the default.",
                    id=W032_SIGNED_LIFETIME_INVALID,
                )
            )
    return found


@checks.register("stapel_cdn")
def check_private_url_audience(app_configs=None, **kwargs):
    """W017 — private URLs go to callers who do not own the object.

    ``PRIVATE_URL_AUDIENCE = "any"`` hands a signed link to a private or
    protected object to every caller an endpoint's guard admits, so the
    consuming service's own access decision (who may read a chat attachment)
    can be stepped around by asking ``POST /describe/`` directly. The comm
    functions answer every call with it as well. An unknown
    value is named here and treated as ``"owner"``.
    """
    from .access import AUDIENCE_ANY, AUDIENCES, audience
    from .conf import cdn_settings

    raw = str(cdn_settings.PRIVATE_URL_AUDIENCE or "").strip().lower()
    if raw not in AUDIENCES:
        return [
            checks.Warning(
                f'STAPEL_CDN["PRIVATE_URL_AUDIENCE"] is '
                f"{cdn_settings.PRIVATE_URL_AUDIENCE!r}; expected one of "
                f"{', '.join(AUDIENCES)}. Treated as \"owner\".",
                id=W017_PRIVATE_URL_AUDIENCE,
            )
        ]
    if audience() == AUDIENCE_ANY:
        return [
            checks.Warning(
                'STAPEL_CDN["PRIVATE_URL_AUDIENCE"] is "any": POST /describe/ '
                "and the other HTTP answers hand a signed link to a private "
                "object to any caller that passes the endpoint guard, and "
                "cdn.describe / cdn.describe_many to every service that calls "
                "them, also when the call names no viewer; not only to its owner.",
                hint='Use "owner" (the default); a front end that draws other '
                "people's private media reads it through the service that "
                "decides who may see it (e.g. a chat attachment link).",
                id=W017_PRIVATE_URL_AUDIENCE,
            )
        ]
    return []


@checks.register("stapel_cdn")
def check_heic_sanitizable(app_configs=None, **kwargs):
    """W018: HEIC/HEIF is allowed and location stripping is on, but the
    sanitiser's libvips cannot decode HEVC, so every iPhone upload would be
    refused. Asked of the sanitiser child: never decode in this process (see
    :func:`geostrip.sanitizer_capabilities`)."""
    from . import geostrip
    from .conf import cdn_settings

    if not cdn_settings.STRIP_LOCATION_METADATA:
        return []
    allowed = {e.lower() for e in cdn_settings.ALLOWED_IMAGE_EXTENSIONS}
    if not allowed & {".heic", ".heif"}:
        return []
    try:
        if geostrip.sanitizer_capabilities()["heic"]:
            return []
    except geostrip.LocationStripRefused:
        return []  # the sanitiser cannot run at all: E020/W019 say so
    return [
        checks.Warning(
            "STAPEL_CDN['STRIP_LOCATION_METADATA'] is on and .heic/.heif uploads "
            "are allowed, but this libvips cannot decode HEVC (no heifload, or "
            "libheif without an HEVC decoder plugin): every HEIC upload is "
            "re-encoded before storage and will be refused "
            "(error.400.image_not_sanitizable).",
            hint="Install libheif with its HEVC (libde265) plugin, or remove "
                 ".heic/.heif from STAPEL_CDN['ALLOWED_IMAGE_EXTENSIONS'].",
            id=W018_HEIC_UNSANITIZABLE,
        )
    ]


@checks.register("stapel_cdn")
def check_sanitizer_runs(app_configs=None, **kwargs):
    """E020: no image stack where the sanitiser runs; W019: the child cannot run.

    Either way every image upload is refused (503 image_decoder_unavailable).
    Independent of ENABLED_SUBMODULES: the sanitiser runs whenever
    STRIP_LOCATION_METADATA is on.
    """
    from . import geostrip
    from .conf import cdn_settings

    if not cdn_settings.STRIP_LOCATION_METADATA:
        return []
    try:
        geostrip.sanitizer_capabilities()
    except geostrip.LocationStripRefused as exc:
        reason = getattr(exc, "reason", str(exc))
        if isinstance(exc, geostrip.LocationStripNoImageStack):
            return [
                checks.Error(
                    "STAPEL_CDN['STRIP_LOCATION_METADATA'] is on but pyvips/libvips "
                    f"is not importable by the image sanitiser ({reason}): every "
                    "image upload will be refused with "
                    "503 error.503.image_decoder_unavailable.",
                    hint="Install the image stack (`pip install stapel-cdn[images]` "
                         "and the system libvips, apt: libvips-dev) into the "
                         "interpreter the sanitiser runs (STAPEL_CDN['SANITIZE_PYTHON'], "
                         "default: this one), or set "
                         "STAPEL_CDN['STRIP_LOCATION_METADATA'] = False on a "
                         "deployment that stores no images.",
                    id=E020_SANITIZER_NO_IMAGE_STACK,
                )
            ]
        return [
            checks.Warning(
                "STAPEL_CDN['STRIP_LOCATION_METADATA'] is on but the image "
                f"sanitiser child cannot run ({reason}); every image upload will be "
                "refused (503 error.503.image_decoder_unavailable).",
                hint="Set STAPEL_CDN['SANITIZE_PYTHON'] to the interpreter of the "
                     "environment stapel_cdn is installed in (under uWSGI/mod_wsgi "
                     "sys.executable is the server); the child runs "
                     "`python -I -m stapel_cdn._sanitize_worker`, so a source "
                     "checkout that is only on sys.path does not work.",
                id=W019_SANITIZER_NOT_RUNNABLE,
            )
        ]
    return []
