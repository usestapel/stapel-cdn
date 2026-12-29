"""Find media nothing accounts for: released before 0.36, or on disk without a row.

    python manage.py cdn_audit_orphans [--limit N]
        [--time-budget SECONDS] [--claims-since DATETIME] [--json]
        [--apply --created-at-is-upload-time]
        [--delete-rowless --sole-database [--allow-majority]]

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

Nor does that clock say **whose** claim was released: before 0.37.0 no claim declared
an owner. ``--apply`` deletes such a file whoever released it, which the scheduled jobs
do not do. Without a need to free that space, leave it out.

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
and that are no renditions (``stray``). Only what did not change for 24 hours.
``--delete-rowless`` deletes the directories and nothing else does; stray files are
named and never deleted.

"No row" means no row in *this* database, so ``--delete-rowless`` must not be used

* **where another database uses the same volume**, a clone of this one included: its
  files have no row here. Nothing can detect that, so the command always asks for
  ``--sole-database``, which states that no other database uses the volume;
* **on a database older than the files**, restored from a backup: the uploads in
  between have no row. When more than half of all directories have none, those
  changed in the last 24 hours included, nothing is deleted without
  ``--allow-majority``. A smaller gap is not noticed.

It needs a process that sees the storage the files are served from
(``cdn_probe_storage``); elsewhere the count is ``unmeasured``.

``removed`` counts the rows deleted by ``--apply`` and the directories deleted by
``--delete-rowless`` (``rowless_removed``); ``dry_run=1`` means that neither was given.
"""
from datetime import timezone as dt_timezone

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from stapel_cdn.management.bounded import add_bounds, bounds_of, write_report


class Command(BaseCommand):
    help = (
        "Count media whose last reference was released before the upgrade to 0.36, and "
        "stored files without a row. --apply deletes the former. Inferred from created_at: "
        "wrong for rows whose created_at was set by an import; see "
        "--created-at-is-upload-time. --delete-rowless deletes directories without a row in "
        "this database: not for a volume that another database uses, nor for a database "
        "restored from a backup older than the files."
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
            help="Delete the directories that no media row of this database belongs to. "
                 "Independent of --apply. Always needs --sole-database, and is refused "
                 "where most directories have no row.",
        )
        parser.add_argument(
            "--sole-database", action="store_true",
            help="Required by --delete-rowless: no other database uses this media volume, a "
                 "clone of this one included. Its files have no row here and would be deleted.",
        )
        parser.add_argument(
            "--allow-majority", action="store_true",
            help="For --delete-rowless: more than half of the directories have no row, and "
                 "this database is not older than the files.",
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
        try:
            report = collection.collect_released_before_upgrade(
                since=since, dry_run=dry, **bounds_of(options)
            )
        except collection.InvalidTTL as exc:
            raise CommandError(str(exc)) from exc
        _released, undecided = collection.find_released_before_upgrade(since=since)
        rowless = self._rowless(options)
        rowless["removed"] = report["objects_removed"] + rowless.pop("directories_removed", 0)
        write_report(
            self, "cdn_audit_orphans", report, dry and not options["delete_rowless"], options["as_json"],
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
        if identity.state(cdn_storage) not in identity.GOOD:
            if delete:
                raise CommandError(
                    "--delete-rowless: storage_not_verified, this process does not see the "
                    "storage the files are served from (cdn_probe_storage)"
                )
            return {"rowless": "unmeasured"}
        try:
            found = leftovers.scan(
                delete=delete, sole_database=options["sole_database"],
                allow_majority=options["allow_majority"], **bounds_of(options),
            )
        except (StorageNotVerified, leftovers.NotArmed) as exc:
            raise CommandError(f"--delete-rowless: {exc}") from exc
        if options["as_json"]:
            return {
                "rowless": found.directories, "rowless_report": found.as_dict(),
                "directories_removed": found.removed,
            }
        for name in found.shown:
            self.stdout.write(f"no row: {name}")
        if found.directories > len(found.shown):
            self.stdout.write(f"no row: only the first {leftovers.SHOWN} are named")
        for name in found.strays[:leftovers.SHOWN]:
            self.stdout.write(f"not named by a row, never deleted: {name}")
        if len(found.strays) > leftovers.SHOWN:
            self.stdout.write(f"not named by a row: the first {leftovers.SHOWN}; --json has all")
        if found.mostly_rowless and not found.stopped:
            self.stdout.write(
                "more directories without a row than with one: this database may be older than "
                "the volume, or another database may use it"
            )
        if found.stopped:
            self.stdout.write(f"files without a row: stopped by the {found.stopped}")
        return {
            "rowless": found.directories, "rowless_files": found.files,
            "rowless_bytes": found.bytes, "rowless_recent": found.recent,
            "rowless_foreign": found.foreign, "stray_files": found.stray_files,
            "stray_bytes": found.stray_bytes, "rowless_removed": found.removed,
            "rowless_failed": found.failed, "directories_removed": found.removed,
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
