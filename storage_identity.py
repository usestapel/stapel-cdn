"""Is the storage this process sees the one the files are served from?

A process can answer "that file is gone" only for the storage it looks at. The
web process, an event consumer and a worker are deployed apart, and each has a
``MEDIA_ROOT`` of its own to get right. So the storage carries a marker, a file
with a random id, and the database holds the same id
(:class:`~stapel_cdn.models.StorageIdentity`). A process whose storage has the
marker sees the served storage. One that does not deletes nothing and confirms
nothing: the object keeps its row, and a process that does see the storage
finishes it (``collection.collect_released``, or the repeated request).

The marker needs no operator. Until there is one, the first process that finds
at least half of a sample of the stored originals writes it: at an upload, a
deletion, a collection, or the start of a worker. A process that sees none of
them cannot. Before that, a file that was seen and is gone after the delete is
proof enough; one that was missing to begin with is not.

What it cannot tell: a copy of the whole volume carries the marker too.
"""
from __future__ import annotations

import logging
import re
import secrets
import time

logger = logging.getLogger(__name__)

#: In the root of the storage. No media path starts with a dot, and the content
#: is a random id that means nothing outside this database.
MARKER_NAME = ".stapel-cdn-storage"

#: The storage under ``MEDIA_ROOT`` (``storage.cdn_storage``).
MEDIA = "media"
#: Django's default storage when it is another one; only ``Video.original`` uses it.
DEFAULT = "default"

VERIFIED = "verified"
#: No marker was ever written: no process has found the stored files yet.
UNPINNED = "unpinned"
#: The marker is missing here, or it is another one.
MISMATCH = "mismatch"
UNREADABLE = "unreadable"

#: Newest and oldest rows per model that are looked for before a marker is written.
SAMPLE = 10

#: One held object is reported at most this often per process (seconds).
REPORT_AGAIN_AFTER = 3600
#: And an upload tries at most this often to write a marker that is missing.
TRY_AGAIN_AFTER = 60

_ID = re.compile(r"[0-9a-f]{32}")
_reported: dict = {}
_settled: set = set()
_tried: dict = {}


def key_of(storage) -> str:
    from .storage import cdn_storage

    if storage is cdn_storage:
        return MEDIA
    try:
        return MEDIA if storage.path("x") == cdn_storage.path("x") else DEFAULT
    except NotImplementedError:
        return DEFAULT


def has_paths(storage) -> bool:
    try:
        storage.path("x")
    except NotImplementedError:
        return False
    return True


def storages() -> dict:
    """The storages originals are in, by key."""
    from .erasure import media_models

    found = {}
    for model in media_models():
        storage = model._meta.get_field("original").storage
        found.setdefault(key_of(storage), storage)
    return found


def state(storage) -> str:
    """:data:`VERIFIED`, :data:`UNPINNED`, :data:`MISMATCH` or :data:`UNREADABLE`.

    Writes the marker when there is none yet and this storage holds the files.
    Never cached: a volume can be unmounted from a running process.
    """
    from .models import StorageIdentity

    key = key_of(storage)
    marker = StorageIdentity.objects.filter(key=key).values_list("marker", flat=True).first()
    try:
        if marker is None:
            return VERIFIED if _holds_the_files(key, storage) and _pin(key, storage) else UNPINNED
        return VERIFIED if _read(storage) == marker else MISMATCH
    except Exception as exc:  # noqa: BLE001 - whatever a storage backend raises
        logger.warning("cdn: the %s storage could not be read: %s", key, type(exc).__name__)
        return UNREADABLE


def adopt(storage) -> bool:
    """Make this storage the served one, replacing what was recorded.

    For an operator, after files were moved without their marker. False when
    this storage does not hold them.
    """
    key = key_of(storage)
    return _holds_the_files(key, storage) and _pin(key, storage, replace=True)


def _read(storage) -> str | None:
    if not storage.exists(MARKER_NAME):
        return None
    with storage.open(MARKER_NAME, "rb") as handle:
        text = handle.read(64).decode("ascii", "replace").strip()
    return text if _ID.fullmatch(text) else ""


def _pin(key: str, storage, *, replace: bool = False) -> bool:
    """Write the marker and record it. The row goes first: a second process
    waits on it for this transaction and then finds the marker in place. One
    left by a transaction that rolled back is taken over."""
    from django.core.files.base import ContentFile
    from django.db import transaction

    from .models import StorageIdentity

    with transaction.atomic():
        marker = _read(storage) or secrets.token_hex(16)
        row, created = StorageIdentity.objects.get_or_create(key=key, defaults={"marker": marker})
        if not created and not replace:
            return _read(storage) == row.marker
        if not created:
            StorageIdentity.objects.filter(key=key).update(marker=marker)
        if _read(storage) != marker:
            if storage.exists(MARKER_NAME):
                storage.delete(MARKER_NAME)
            storage.save(MARKER_NAME, ContentFile(marker.encode()))
        if _read(storage) != marker:
            raise OSError("the marker was not stored")
    logger.info("cdn: the %s storage is marked as the one files are served from", key)
    return True


def _sample(key: str) -> list[str]:
    from .erasure import media_models

    names = []
    for model in media_models():
        if key_of(model._meta.get_field("original").storage) != key:
            continue
        rows = model.objects.filter(deleting_since__isnull=True).exclude(original="")
        for order in ("-pk", "pk"):
            names += rows.order_by(order).values_list("original", flat=True)[:SAMPLE]
    return list(dict.fromkeys(n for n in names if n))


def _holds_the_files(key: str, storage) -> bool:
    names = _sample(key)
    present = sum(1 for name in names if storage.exists(name))
    return present > 0 and present * 2 >= len(names)


def nothing_stored(storage) -> bool:
    """Whether no row names a file in this storage: nothing to compare with."""
    return not _sample(key_of(storage))


# -- before a deletion -----------------------------------------------------


def unverified(row) -> str:
    """Why the files of ``row`` cannot be confirmed gone from here; ``""`` when
    they can. Ask before anything is deleted."""
    from .renditions import absolute, derived_dirs
    from .storage import cdn_storage

    storage, name = row.original.storage, row.original.name
    if not name:
        return ""  # nothing was ever stored for it
    needed = {key_of(storage): (storage, lambda: storage.exists(name))}
    if has_paths(storage):  # without paths no rendition was ever rendered
        needed.setdefault(MEDIA, (cdn_storage, lambda: any(
            _is_dir(absolute(rel)) for rel in derived_dirs(row)
        )))
    for key, (where, seen) in needed.items():
        found = state(where)
        if found == VERIFIED:
            continue
        try:
            if found == UNPINNED and seen():
                continue
        except Exception:  # noqa: BLE001 - whatever a storage backend raises
            found = UNREADABLE
        return f"{key} storage: {found}"
    return ""


def _is_dir(path: str) -> bool:
    import os

    return os.path.isdir(path)


def report_held(row, why: str) -> None:
    """One ERROR per held object. It names the row and no path."""
    key, now = (type(row).__name__, row.pk), time.monotonic()
    last = _reported.get(key)
    if last is not None and now - last < REPORT_AGAIN_AFTER:
        return
    if len(_reported) > 10_000:
        _reported.clear()
    _reported[key] = now
    logger.error(
        "cdn: %s %s is not deleted, reason=storage_not_verified (%s): this process does not "
        "see the storage the files are served from. The row is kept; cdn_collect_released "
        "finishes it in a process that does. See manage.py cdn_probe_storage.",
        *key, why,
    )


# -- when a process starts, and after an upload ------------------------------


def report_states(where: str) -> dict:
    """The state of every storage; an ERROR for each that cannot be trusted.
    Never raises: a process that cannot delete can still do its other work."""
    states = {}
    try:
        for key, storage in storages().items():
            states[key] = state(storage)
            if states[key] == VERIFIED or (states[key] == UNPINNED and nothing_stored(storage)):
                continue
            logger.error(
                "cdn: %s does not see the %s storage the files are served from (%s, "
                "reason=storage_not_verified). It goes on without deleting files; give it "
                "the volume of the process that stores uploads.", where, key, states[key],
            )
    except Exception as exc:  # noqa: BLE001 - no table yet, no database
        logger.warning("cdn: the media storage was not checked: %s", type(exc).__name__)
    return states


def on_worker_ready(sender=None, **kwargs) -> None:
    """Celery's ``worker_ready``."""
    report_states("a celery worker")


def after_upload(sender, instance, created, **kwargs) -> None:
    """``post_save`` of the media models: the marker appears with the uploads."""
    from django.db import transaction

    if not created or not instance.original or not instance.original.name:
        return
    storage = instance.original.storage
    try:
        key = (key_of(storage), str(getattr(storage, "location", "")))
    except Exception:  # noqa: BLE001 - an upload does not fail over this
        return
    now = time.monotonic()
    if key in _settled or now - _tried.get(key, -TRY_AGAIN_AFTER) < TRY_AGAIN_AFTER:
        return

    def settle() -> None:
        _tried[key] = time.monotonic()
        if set(report_states("a process that stores uploads").values()) <= {VERIFIED, MISMATCH}:
            _settled.add(key)

    transaction.on_commit(settle, robust=True)


__all__ = [
    "DEFAULT",
    "MARKER_NAME",
    "MEDIA",
    "MISMATCH",
    "UNPINNED",
    "UNREADABLE",
    "VERIFIED",
    "adopt",
    "after_upload",
    "nothing_stored",
    "report_held",
    "report_states",
    "state",
    "storages",
    "unverified",
]
