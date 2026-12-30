"""Deleting stored objects that lost their last reference.

"Nothing references this row" has two meanings, and only one is safe to act on
in a deployment that existed before claims did:

* **released by its uploader** (``owner_released_at`` equal to ``released_at``):
  the last claim released was the uploader's own (``claims``: a proven one). Or
  nobody uploaded it, a service imported it (``service_imports``), and its last
  claim went, whoever made that.
  This module deletes it once ``RELEASED_TTL_HOURS`` have passed;
* **never claimed** (``released_at`` NULL, the clock not restarted since the
  upload): an abandoned upload, or content in use by a holder that never sent a
  claim. Never touched here; ``services.sweep_unclaimed`` deletes these for
  hosts that opted in.

Everything else is kept by both jobs: a row whose last claim was ownerless
starts no clock when that claim goes (:func:`release`), and a claim that is
there holds it, whichever row over the same bytes it was recorded on. The
erasure of its uploader deletes it. ``claim_audit`` counts what is kept, and lists
what has no uploader any more, which only the erasure of the file itself deletes.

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

from django.core.exceptions import ImproperlyConfigured
from django.db.models import F, Q
from django.utils import timezone

from .service_imports import imported_q, is_import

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
    #: ``COLLECT_RELEASED``: False when only erasures were worked on.
    collecting: bool = True

    def as_dict(self) -> dict:
        return asdict(self)


#: The longest accepted grace period, in hours (1000 years): what date arithmetic
#: bears. ``876000`` (100 years) is what hosts set to keep everything.
MAX_TTL_HOURS = 8_784_000

#: The settings :func:`ttl_hours` reads.
TTL_KEYS = ("RELEASED_TTL_HOURS", "UNCLAIMED_TTL_HOURS")


class InvalidTTL(ImproperlyConfigured):
    """A grace period that means nothing. Nothing is deleted by age under it."""


def ttl_hours(key: str) -> float:
    """The grace period ``STAPEL_CDN[key]`` in hours; :class:`InvalidTTL` for a
    value that is not one (``checks.E028`` reports it at start)."""
    from .conf import cdn_settings

    raw = getattr(cdn_settings, key)
    try:
        if isinstance(raw, bool):
            raise ValueError
        hours = float(raw)
        if not 0 < hours <= MAX_TTL_HOURS:  # NaN fails it too
            raise ValueError
        return hours
    except (TypeError, ValueError, OverflowError):
        raise InvalidTTL(
            f"STAPEL_CDN[{key!r}] is {raw!r}; it has to be a number of hours above 0 and "
            f"at most {MAX_TTL_HOURS}. Nothing is deleted by age until it is."
        ) from None


_ON = frozenset({"1", "true", "yes", "on"})
_OFF = frozenset({"0", "false", "no", "off"})


def collector_switch() -> bool | None:
    """``STAPEL_CDN["COLLECT_RELEASED"]``; None for a value that says neither
    yes nor no: nothing is collected, and ``checks.E028`` reports it."""
    from .conf import cdn_settings

    raw = cdn_settings.COLLECT_RELEASED
    if isinstance(raw, bool):
        return raw
    word = str(raw).strip().lower()
    return True if word in _ON else False if word in _OFF else None


def released_by_owner_q() -> Q:
    """The last claim to go was the uploader's own, or it is an import, which has
    none: there a stamp of an earlier version counts as well.

    Equality, not a flag: a process of the previous release restamps
    ``released_at`` on every release and does not know the other column.
    """
    return Q(released_at__isnull=False) & (Q(released_at=F("owner_released_at")) | imported_q())


def released_by_others_q() -> Q:
    """Stamped as released, and nothing shows that its uploader released it."""
    return Q(refs=[], released_at__isnull=False, deleting_since__isnull=True) & (
        Q(owner_released_at__isnull=True)
        | Q(released_at__lt=F("owner_released_at"))
        | Q(released_at__gt=F("owner_released_at"))
    ) & ~imported_q()


def unclaimed_q(now=None) -> Q:
    """What ``services.sweep_unclaimed`` deletes: past ``UNCLAIMED_TTL_HOURS``,
    and never claimed or released by its uploader. The latter not while
    ``COLLECT_RELEASED`` is off."""
    cutoff = (now or timezone.now()) - timedelta(hours=ttl_hours("UNCLAIMED_TTL_HOURS"))
    # As in looks_never_claimed.
    whose = Q(released_at__isnull=True, unreferenced_since__lte=F("created_at") + UPLOAD_SKEW)
    if collector_switch():
        whose |= released_by_owner_q()
    return whose & Q(refs=[], unreferenced_since__lt=cutoff, uncollectable_since__isnull=True)


def released_q(now=None) -> Q:
    """Released by its uploader, unreferenced, and past ``RELEASED_TTL_HOURS``.

    The age is read from ``unreferenced_since``: 0.35 restamps it on every
    release but does not know ``released_at``, so during a rolling deploy it is
    the later, true moment.
    """
    cutoff = (now or timezone.now()) - timedelta(hours=ttl_hours("RELEASED_TTL_HOURS"))
    return released_by_owner_q() & Q(
        refs=[], uncollectable_since__isnull=True, unreferenced_since__lt=cutoff
    )


def collect_released(*, now=None, dry_run=False, limit=None, time_budget=None) -> dict:
    """Delete released objects past the grace period: row, original, renditions.

    ``limit`` counts deletions; rows that fail (a file that cannot be unlinked)
    are reported and passed over, so they cannot hold up the queue.
    ``time_budget`` (seconds) starts no new row after it. What is left is the
    next run's. Idempotent; safe next to a second run. It also finishes the
    account erasures that were left open, and receipts them, and every renaming of
    a file whose uploader is gone (``erasure.make_nameless``).

    With ``COLLECT_RELEASED`` off only these two are worked on. With an
    unusable ``RELEASED_TTL_HOURS`` as well, and then :class:`InvalidTTL` is raised.
    """
    from .marks import finish_open_accounts, finish_renamings, marked_rows, settle_complete

    detached = finish_open_accounts(dry_run=dry_run)
    if not dry_run:
        finish_renamings()
    # Interrupted deletions, then what an erasure left unreferenced: no grace,
    # and neither the switch nor the TTL stops them.
    passes = [
        (lambda model: model.objects.filter(deleting_since__isnull=False), Q(refs=[])),
        (lambda model: marked_rows(model).filter(refs=[], deleting_since__isnull=True), Q(refs=[])),
    ]
    unusable = None
    switched_on = bool(collector_switch())
    if switched_on:
        try:
            eligible = released_q(now)
        except InvalidTTL as exc:
            unusable = exc
        else:
            passes.append((
                lambda model: model.objects.filter(eligible, deleting_since__isnull=True)
                .exclude(pk__in=marked_rows(model).values("pk")), eligible,
            ))
    report = _run(passes, dry_run=dry_run, limit=limit, time_budget=time_budget)
    report.collecting = switched_on
    if dry_run:  # still referenced: the passes above do not see them yet
        report.candidates += detached
        report.remaining += detached
    if report.candidates:
        logger.info("cdn: collect_released %s", report.as_dict())
    if not dry_run:
        settle_complete()
    if unusable:
        raise unusable
    return report.as_dict()


def deletes_deferred() -> int:
    """Objects whose deletion was asked for or begun and that are still there, and
    those whose old file name has still to go.

    Near zero where a process that sees the storage runs :func:`collect_released`.
    """
    from .erasure import media_models
    from .marks import marked_rows

    return sum(
        model.objects.filter(
            Q(deleting_since__isnull=False) | Q(old_name__isnull=False)
            | Q(refs=[], pk__in=marked_rows(model).values("pk"))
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
    hold(row)


def hold(row) -> None:
    """No clock runs on ``row`` (the caller saves :data:`STAMPS`)."""
    row.unreferenced_since = row.released_at = row.owner_released_at = None


def release(row, *, by_owner: bool) -> None:
    """The stamps of a row whose last reference went (the caller saves them).

    ``by_owner``: the claim that went had declared an owner, and that is the
    uploader of ``row``. Any other release starts no clock, so neither job
    deletes the row because of it. An import has no uploader: every release counts.
    """
    due = (by_owner or is_import(row)) and not row.uncollectable_since
    now = timezone.now() if due else None
    row.unreferenced_since = row.released_at = row.owner_released_at = now


#: What :func:`keep`, :func:`hold` and :func:`release` write.
STAMPS = ("unreferenced_since", "released_at", "owner_released_at", "uncollectable_since")


def kept_q() -> Q:
    """Unreferenced, and taken by neither job at any age: nothing shows that its
    uploader let go of it, nor that it was never claimed."""
    return Q(refs=[], deleting_since__isnull=True) & (
        Q(uncollectable_since__isnull=False)
        | Q(unreferenced_since__isnull=True)
        | Q(released_at__isnull=True, unreferenced_since__gt=F("created_at") + UPLOAD_SKEW)
        | released_by_others_q()
    )


def held_by_another_row(row) -> bool:
    """Whether an ownerless claim on another row over the same bytes holds the
    unlocked ``row``: what a dry run asks and ``erasure._destroy`` finds out."""
    from .claims import ownerless
    from .marks import is_marked
    from .ownership import siblings_of

    return bool(ownerless(siblings_of(row))) and not is_marked(row)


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
                if dry_run and held_by_another_row(row):
                    continue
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
    "InvalidTTL",
    "MAX_TTL_HOURS",
    "collector_switch",
    "hold",
    "released_by_others_q",
    "released_by_owner_q",
    "unclaimed_q",
    "Report",
    "claims_recorded_since",
    "deletes_deferred",
    "collect_released",
    "collect_released_before_upgrade",
    "find_released_before_upgrade",
    "held_by_another_row",
    "keep",
    "kept_q",
    "looks_never_claimed",
    "release",
    "released_q",
    "ttl_hours",
]
