"""Deleting stored objects that lost their last reference.

"Nothing references this row" has two meanings, and only one is safe to act on
in a deployment that existed before claims did:

* **released** (``released_at`` set): something held the object and let go. This
  module deletes it once ``RELEASED_TTL_HOURS`` have passed since;
* **never claimed** (``released_at`` NULL): an abandoned upload, or content in
  use by a holder that never sent a claim. Never touched here;
  ``services.sweep_unclaimed`` deletes these for hosts that opted in.

``released_at`` exists since 0.36. :func:`find_released_before_upgrade` finds
what was released earlier, from the clock 0.35 kept, for an operator to review
(``manage.py cdn_audit_orphans``).

Objects of an erased account do not wait for this module (``marks``); it only
retries those whose deletion failed.

Deletion is ``erasure._destroy``: under the lock of the rows over the same
bytes, after asking again whether the row still qualifies. Two runs at once,
or a run and a claim, therefore cannot both act on one row, and a stored file
another row uses stays.
"""
from __future__ import annotations

import logging
import time
from dataclasses import asdict, dataclass
from datetime import timedelta

from django.db.models import F, Q
from django.utils import timezone

logger = logging.getLogger(__name__)

#: Rows fetched per query; none of them is locked by it.
BATCH = 200

#: An upload stamps ``unreferenced_since`` moments before ``created_at``. A
#: stamp this much later was written by a release.
UPLOAD_SKEW = timedelta(hours=1)


@dataclass
class Report:
    candidates: int = 0
    objects_removed: int = 0
    blobs_unlinked: int = 0
    failed: int = 0
    #: Of ``failed``: this process does not see the storage they are served from.
    deferred: int = 0
    remaining: int = 0
    stopped: str = ""

    def as_dict(self) -> dict:
        return asdict(self)


def ttl_hours(key: str) -> float:
    """A positive number of hours from settings, else the shipped default."""
    from .conf import DEFAULTS, cdn_settings

    raw = getattr(cdn_settings, key)
    try:
        hours = float(raw)
        if not 0 < hours < float("inf"):
            raise ValueError
        return hours
    except (TypeError, ValueError):
        logger.warning(
            "STAPEL_CDN[%r] is %r, not a positive number of hours; using the shipped "
            "default %s", key, raw, DEFAULTS[key],
        )
        return float(DEFAULTS[key])


def released_q(now=None) -> Q:
    """Released, unreferenced, and past ``RELEASED_TTL_HOURS``.

    The age is read from ``unreferenced_since``: 0.35 restamps it on every
    release but does not know ``released_at``, so during a rolling deploy it is
    the later, true moment.
    """
    cutoff = (now or timezone.now()) - timedelta(hours=ttl_hours("RELEASED_TTL_HOURS"))
    return Q(
        refs=[], released_at__isnull=False, uncollectable_since__isnull=True,
        unreferenced_since__lt=cutoff,
    )


def collect_released(*, now=None, dry_run=False, limit=None, time_budget=None) -> dict:
    """Delete released objects past the grace period: row, original, renditions.

    ``limit`` counts deletions; rows that fail (a file that cannot be unlinked)
    are reported and passed over, so they cannot hold up the queue.
    ``time_budget`` (seconds) starts no new row after it. What is left is the
    next run's. Idempotent; safe next to a second run. It also receipts the
    erasures that wait although nothing of their subject is left.
    """
    from .marks import marked_rows, settle_complete

    eligible = released_q(now)
    report = _run(
        # Interrupted deletions, then what an erasure left unreferenced: no grace.
        [(lambda model: model.objects.filter(deleting_since__isnull=False), Q(refs=[])),
         (lambda model: marked_rows(model).filter(refs=[], deleting_since__isnull=True), Q(refs=[])),
         (lambda model: model.objects.filter(eligible, deleting_since__isnull=True)
          .exclude(pk__in=marked_rows(model).values("pk")), eligible)],
        dry_run=dry_run, limit=limit, time_budget=time_budget,
    )
    if report.candidates:
        logger.info("cdn: collect_released %s", report.as_dict())
    if not dry_run:
        settle_complete()
    return report.as_dict()


def deletes_deferred() -> int:
    """Objects whose deletion was asked for or begun and that are still there.

    Near zero where a process that sees the storage runs :func:`collect_released`.
    """
    from .erasure import media_models
    from .marks import marked_rows

    return sum(
        model.objects.filter(
            Q(deleting_since__isnull=False) | Q(refs=[], pk__in=marked_rows(model).values("pk"))
        ).count()
        for model in media_models()
    )


# -- released before 0.36 --------------------------------------------------


class ClaimsStartUnknown(RuntimeError):
    """Nothing says since when this database records releases."""


def claims_recorded_since():
    """When migration 0008 gave the rows their ``unreferenced_since`` clock.

    It stamped every existing row with the moment it ran, so a stamp up to
    then says nothing about a release.
    """
    from django.db import connection
    from django.db.migrations.recorder import MigrationRecorder

    recorder = MigrationRecorder(connection)
    if recorder.has_table():
        applied = (
            recorder.migration_qs.filter(app="cdn", name="0008_media_unreferenced_since")
            .values_list("applied", flat=True).first()
        )
        if applied is not None:
            return applied
    raise ClaimsStartUnknown(
        "django_migrations has no cdn.0008_media_unreferenced_since; name the moment "
        "this database began to record releases"
    )


def looks_never_claimed(row) -> bool:
    """Nothing held ``row`` as far as its stamps show: neither ``released_at``
    nor a clock restarted after the upload."""
    if row.refs or row.released_at is not None:
        return False
    clock = row.unreferenced_since
    return clock is None or clock <= row.created_at + UPLOAD_SKEW


def keep(row, since=None) -> None:
    """Take ``row`` off every clock for good (the caller saves :data:`STAMPS`).

    For a row on which references meet bytes that nothing ever claimed. Once the
    references go it would look released, while a holder that sends no claims
    may still use the bytes. Only an erasure deletes it.
    """
    row.uncollectable_since = row.uncollectable_since or since or timezone.now()
    row.unreferenced_since = row.released_at = None


def release(row) -> None:
    """The stamps of a row whose last reference went (the caller saves them)."""
    now = None if row.uncollectable_since else timezone.now()
    row.unreferenced_since = row.released_at = now


#: What :func:`keep` and :func:`release` write.
STAMPS = ("unreferenced_since", "released_at", "uncollectable_since")


def released_before_upgrade_q(since, now=None) -> Q:
    cutoff = (now or timezone.now()) - timedelta(hours=ttl_hours("RELEASED_TTL_HOURS"))
    return Q(
        refs=[],
        released_at__isnull=True,
        uncollectable_since__isnull=True,
        unreferenced_since__gt=since,
        unreferenced_since__lt=cutoff,
    ) & Q(unreferenced_since__gt=F("created_at") + UPLOAD_SKEW)


def find_released_before_upgrade(*, since=None, now=None):
    """``(by model name: released, by model name: undecided)`` querysets.

    ``released``: the clock was restarted after the upload. In this library only
    a release does that, but a host that sets ``created_at`` back (an import with
    original dates) makes an untouched upload look the same. ``undecided``:
    unreferenced, and nothing shows it ever was referenced; these are never
    deleted by the audit.
    """
    from .erasure import media_models

    since = since or claims_recorded_since()
    proven = released_before_upgrade_q(since, now)
    released, undecided = {}, {}
    for model in media_models():
        name = model._meta.model_name
        released[name] = model.objects.filter(proven)
        undecided[name] = model.objects.filter(refs=[], released_at__isnull=True).exclude(proven)
    return released, undecided


def collect_released_before_upgrade(
    *, since=None, now=None, dry_run=True, limit=None, time_budget=None
) -> dict:
    """The audit's ``--apply``: :func:`collect_released` over what
    :func:`find_released_before_upgrade` proved."""
    proven = released_before_upgrade_q(since or claims_recorded_since(), now)
    return _run(
        [(lambda model: model.objects.filter(proven), proven)],
        dry_run=dry_run, limit=limit, time_budget=time_budget,
    ).as_dict()


# -- the loop --------------------------------------------------------------


def _run(passes, *, dry_run, limit, time_budget) -> Report:
    from .erasure import _destroy, _zero_counts, media_models
    from .gdpr import MediaErasureIncomplete, StorageNotVerified
    from .stripping import StrayNames

    report, counts, clock = Report(), _zero_counts(), time.monotonic()
    strays = StrayNames()

    def spent():
        if limit is not None and (
            report.candidates if dry_run else counts["objects_removed"]
        ) >= limit:
            return "limit"
        if time_budget is not None and time.monotonic() - clock >= time_budget:
            return "time budget"
        return ""

    for select, recheck in passes:
        for model in media_models():
            for row in _in_batches(select(model)):
                report.stopped = spent()
                if report.stopped:
                    break
                report.candidates += 1
                if dry_run:
                    continue
                try:
                    _destroy(row, counts, recheck=recheck, strays=strays)
                except MediaErasureIncomplete as exc:
                    report.failed += 1  # logged by _destroy; row and file stay
                    report.deferred += isinstance(exc, StorageNotVerified)
            if report.stopped:
                break
        if report.stopped:
            break
    report.objects_removed = counts["objects_removed"]
    report.blobs_unlinked = counts["blobs_unlinked"]
    report.remaining = sum(
        select(model).count() for select, _recheck in passes for model in media_models()
    )
    return report


def _in_batches(rows):
    """``rows`` by primary key, in batches: no cursor is held open while rows
    are deleted, and a row that failed is not fetched twice."""
    last = 0
    while True:
        batch = list(rows.filter(pk__gt=last).order_by("pk")[:BATCH])
        if not batch:
            return
        yield from batch
        last = batch[-1].pk


__all__ = [
    "ClaimsStartUnknown",
    "Report",
    "claims_recorded_since",
    "deletes_deferred",
    "collect_released",
    "collect_released_before_upgrade",
    "find_released_before_upgrade",
    "keep",
    "looks_never_claimed",
    "release",
    "released_q",
    "ttl_hours",
]
