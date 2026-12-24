"""Find media nothing accounts for: released before 0.36, or on disk without a row.

    python manage.py cdn_audit_orphans [--limit N]
        [--time-budget SECONDS] [--claims-since DATETIME] [--json]
        [--apply --created-at-is-upload-time] [--delete-rowless]

``cdn_collect_released`` deletes only what 0.36 saw being released. Files of
messages deleted, photos replaced and accounts erased before the upgrade have
no such mark; this command finds them from the clock older releases kept. An
unreferenced row is an orphan when that clock (``unreferenced_since``) was
restarted

* more than an hour after the row was created, and
* after migration ``cdn.0008`` ran, which stamped every row there was;

In this library only the release of a last reference does that. It is an
inference all the same, and one case breaks it: **rows whose ``created_at`` was
set to an older date**, as an import does that keeps the original dates. Their
upload stamp then looks like a release, and a file nothing ever claimed would
be deleted. ``--apply`` therefore needs ``--created-at-is-upload-time``, by which
the operator states that there are no such rows.

``RELEASED_TTL_HOURS`` applies here too. Everything else without a reference is counted as ``undecided`` and
never deleted: nothing shows that it was ever claimed, and content older than
claims looks the same.

Without ``--apply`` nothing is deleted. Before applying, let every service
assert its claims (``manage.py cdn_claims_sync``): a file that is in use and
was never claimed by its present holder is not safe from anything that trusts
claims. ``--claims-since`` (ISO-8601) replaces the moment 0008 was applied, for
a database whose migration history does not say.

**Files without a row** (``stapel_cdn.leftovers``) are listed on every run with
their number and size: directories ``<type>/<hash>`` under MEDIA_ROOT that no media
row belongs to (``rowless``), and files in the directory of a row that no row names
and that are no renditions (``stray``). Only what did not change for 24 hours. This
is what deletions by an earlier version, or by a process without the media volume,
left behind. ``--apply`` does not touch them; ``--delete-rowless``
deletes them and nothing else does. It needs a process that sees the storage the
files are served from (``cdn_probe_storage``); elsewhere the count is
``unmeasured``. Do not use it on a database restored from a backup older than the
files: the uploads in between have no row there.
"""
from datetime import timezone as dt_timezone

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from stapel_cdn.management.bounded import add_bounds, bounds_of, write_report


class Command(BaseCommand):
    help = (
        "Count media whose last reference was released before the upgrade to 0.36, and "
        "stored files without a row. --apply deletes the former. Inferred from created_at: wrong for rows whose "
        "created_at was set by an import; see --created-at-is-upload-time."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply", action="store_true", help="Delete. Without it the command only counts."
        )
        parser.add_argument(
            "--created-at-is-upload-time", action="store_true",
            help="Required by --apply: no media row had its created_at set to another "
                 "moment than its upload (an import with original dates). Where that "
                 "happened, --apply would delete media nothing ever claimed.",
        )
        parser.add_argument(
            "--claims-since", default=None, metavar="DATETIME",
            help="Releases are recorded since this ISO-8601 moment (default: when "
                 "migration cdn.0008 was applied).",
        )
        parser.add_argument(
            "--delete-rowless", action="store_true",
            help="Delete the listed files and directories that no media row accounts for. "
                 "Independent of --apply.",
        )
        add_bounds(parser)

    def handle(self, *args, **options):
        from stapel_cdn import collection

        if options["apply"] and not options["created_at_is_upload_time"]:
            raise CommandError(
                "--apply deletes what created_at makes look released. Add "
                "--created-at-is-upload-time if no media row had created_at set by an "
                "import; if some had, do not apply."
            )
        since = self._moment(options["claims_since"])
        try:
            since = since or collection.claims_recorded_since()
        except collection.ClaimsStartUnknown as exc:
            raise CommandError(f"{exc}: --claims-since") from exc
        dry = not options["apply"]
        report = collection.collect_released_before_upgrade(
            since=since, dry_run=dry, **bounds_of(options)
        )
        _released, undecided = collection.find_released_before_upgrade(since=since)
        rowless = self._rowless(options)
        write_report(
            self, "cdn_audit_orphans", report, dry, options["as_json"],
            undecided=sum(rows.count() for rows in undecided.values()),
            deletes_deferred=collection.deletes_deferred(), **rowless,
        )

    def _rowless(self, options) -> dict:
        """The fields about files without a row; names their directories on stdout."""
        from stapel_cdn import leftovers
        from stapel_cdn import storage_identity as identity
        from stapel_cdn.gdpr import StorageNotVerified
        from stapel_cdn.storage import cdn_storage

        delete = options["delete_rowless"]
        state = identity.state(cdn_storage)
        if state != identity.VERIFIED and not (
            state == identity.UNPINNED and identity.nothing_stored(cdn_storage)
        ):
            if delete:
                raise CommandError(
                    "--delete-rowless: storage_not_verified, this process does not see the "
                    "storage the files are served from (cdn_probe_storage)"
                )
            return {"rowless": "unmeasured"}
        try:
            found = leftovers.scan(delete=delete, **bounds_of(options))
        except StorageNotVerified as exc:
            raise CommandError(f"--delete-rowless: {exc}") from exc
        if options["as_json"]:
            return {"rowless": found.directories, "rowless_report": found.as_dict()}
        for name in found.shown:
            self.stdout.write(f"no row: {name}")
        if found.directories + found.stray_files > len(found.shown) == leftovers.SHOWN:
            self.stdout.write(f"no row: only the first {leftovers.SHOWN} are named")
        if found.stopped:
            self.stdout.write(f"files without a row: stopped by the {found.stopped}")
        return {
            "rowless": found.directories, "rowless_files": found.files,
            "rowless_bytes": found.bytes, "rowless_recent": found.recent,
            "rowless_foreign": found.foreign, "stray_files": found.stray_files,
            "stray_bytes": found.stray_bytes, "rowless_removed": found.removed,
            "rowless_failed": found.failed,
        }

    @staticmethod
    def _moment(value):
        if value is None:
            return None
        try:
            moment = parse_datetime(value.strip())
        except ValueError:
            moment = None
        if moment is None:
            raise CommandError(f"--claims-since {value!r} is not an ISO-8601 date and time")
        return moment if timezone.is_aware(moment) else moment.replace(tzinfo=dt_timezone.utc)
