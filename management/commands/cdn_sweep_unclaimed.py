"""Reap media that is zero-ref AND past its unclaimed TTL — bytes and row.

    python manage.py cdn_sweep_unclaimed [--dry-run [--as-of +49h] [--json]]

The operator's handle on the same mechanism the beat entry runs
(``stapel_cdn.tasks.sweep_unclaimed``): both wrap
``services.sweep_unclaimed``, so cron-driven deployments and celery-beat
deployments reap with one implementation. The TTL clock is
``unreferenced_since`` — stamped at upload, cleared by a claim, restamped
when the last ref is detached — never ``created_at``, so nothing that is
referenced is ever touched and nothing recently detached goes before its
grace window (``STAPEL_CDN["UNCLAIMED_TTL_HOURS"]``) has passed.

A candidate is what nothing ever claimed, or what its own uploader's claim
released last. Media that an ownerless claim holds, or was the last to hold, stay
(``cdn_audit_claims`` counts them).

Idempotent: a second run over a swept table removes nothing.

The probe: ``--dry-run --as-of +49h --json`` lists the refs the sweep WOULD
reap with the clock moved ``--as-of`` ahead (``+<n>m|h|d`` or an ISO-8601
instant). Run it after an upgrade. ``candidates`` is a list of
``{ref, row_id, claimed_sibling, blob_would_unlink}``, one per ROW the sweep
would delete: a younger owner-duplicate of a claimed ref is a candidate with
``claimed_sibling: true`` and ``blob_would_unlink: false`` (the claimed row
keeps the bytes). A ref whose candidate has ``claimed_sibling: false`` is not
held by any row and goes once the TTL passes. ``unique_refs`` counts distinct
refs among the candidates, ``blobs_to_unlink`` the distinct blobs the sweep
would remove; ``candidate_count`` counts rows. ``--as-of`` is accepted only with ``--dry-run`` — a
destructive sweep on a moved clock is not a tool anyone should have.
"""
import json
import re
from datetime import datetime, timedelta, timezone as dt_timezone

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

_OFFSET = re.compile(r"^\+(\d+(?:\.\d+)?)([mhd])$")
_UNIT = {"m": "minutes", "h": "hours", "d": "days"}


def parse_as_of(value: str, *, base=None):
    """``+49h`` / ``+2d`` / ``+30m`` relative to *base* (now), or an ISO-8601
    instant (naive means UTC)."""
    base = base or timezone.now()
    m = _OFFSET.match(value.strip())
    if m:
        return base + timedelta(**{_UNIT[m.group(2)]: float(m.group(1))})
    try:
        moment = datetime.fromisoformat(value.strip())
    except ValueError:
        raise CommandError(
            f"--as-of {value!r}: expected +<n>m, +<n>h, +<n>d or an ISO-8601 instant"
        ) from None
    if timezone.is_naive(moment):
        moment = moment.replace(tzinfo=dt_timezone.utc)
    return moment


class Command(BaseCommand):
    help = (
        "Delete media that nothing references and whose unclaimed TTL "
        "(STAPEL_CDN['UNCLAIMED_TTL_HOURS']) has expired — bytes and row."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Count what would be reaped and delete nothing.",
        )
        parser.add_argument(
            "--as-of",
            dest="as_of",
            default=None,
            help="With --dry-run only: evaluate the sweep at this moment "
                 "(+49h, +2d, +30m or an ISO-8601 instant).",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            dest="as_json",
            help="Print the report as JSON; a dry run lists the candidate refs.",
        )

    def handle(self, *args, **options):
        from ...collection import InvalidTTL
        from ...services import sweep_unclaimed

        dry_run = options["dry_run"]
        as_of = options.get("as_of")
        if as_of is not None and not dry_run:
            raise CommandError(
                "--as-of moves the clock and is accepted only with --dry-run"
            )
        now = parse_as_of(as_of) if as_of is not None else None

        try:
            report = sweep_unclaimed(dry_run=dry_run, now=now)
        except InvalidTTL as exc:
            raise CommandError(str(exc)) from exc
        if options.get("as_json"):
            details = report.get("candidate_details")
            payload = {
                "dry_run": dry_run,
                "as_of": (now or timezone.now()).isoformat(),
                "candidates": details if dry_run else report["candidates"],
                "candidate_count": report["candidates"],
                "objects_removed": report["objects_removed"],
                "blobs_unlinked": report["blobs_unlinked"],
                "stranded": report["stranded"],
            }
            if dry_run:
                payload["unique_refs"] = len({d["ref"] for d in details})
                payload["blobs_to_unlink"] = len(
                    {d["ref"] for d in details if d["blob_would_unlink"]}
                )
            self.stdout.write(json.dumps(payload, sort_keys=True))
            return
        verb = "would reap" if dry_run else "reaped"
        self.stdout.write(
            f"{verb} {report['candidates'] if dry_run else report['objects_removed']} "
            f"object(s), {report['blobs_unlinked']} blob(s) unlinked, "
            f"{report['stranded']} stranded"
        )
