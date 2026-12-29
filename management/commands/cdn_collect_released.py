"""Delete stored objects whose last reference was released: row and bytes.

    python manage.py cdn_collect_released [--dry-run] [--limit N]
        [--time-budget SECONDS] [--json]

The command form of ``stapel_cdn.tasks.collect_released`` for hosts that
schedule outside celery beat. An object goes once
``STAPEL_CDN["RELEASED_TTL_HOURS"]`` have passed since its uploader's own claim,
the last one on it, was released; one referenced again before that stays. An
object nothing ever claimed is never touched (``cdn_sweep_unclaimed`` is the
command for those), nor is one that an ownerless claim holds or was the last to
hold (``cdn_audit_claims`` counts these).

With ``STAPEL_CDN["COLLECT_RELEASED"]`` off it says so and only finishes erasures;
an unusable TTL is an error, after the erasures were worked on.

Idempotent, safe next to another run, and resumable: ``--limit`` (deletions)
and ``--time-budget`` stop between objects and the next run goes on. The last
line on stdout is stable::

    cdn_collect_released summary: candidates=3 removed=3 blobs=2 failed=0
    remaining=0 dry_run=0

(one line). ``failed``: the file could not be deleted; row and file are kept.
``deferred=N`` follows it when N of those failed because this process does not
see the storage the files are served from (``cdn_probe_storage``); run the
command where the uploads are stored.
"""
from django.core.management.base import BaseCommand, CommandError

from stapel_cdn.management.bounded import add_bounds, bounds_of, write_report


class Command(BaseCommand):
    help = (
        "Delete media whose last reference was released more than "
        "STAPEL_CDN['RELEASED_TTL_HOURS'] ago. Never touches media nothing ever claimed."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true", help="Count what would go; delete nothing."
        )
        add_bounds(parser)

    def handle(self, *args, **options):
        from stapel_cdn.collection import InvalidTTL, collect_released

        dry = options["dry_run"]
        try:
            report = collect_released(dry_run=dry, **bounds_of(options))
        except InvalidTTL as exc:
            raise CommandError(str(exc)) from exc
        if not report["collecting"] and not options["as_json"]:
            self.stdout.write(
                "cdn_collect_released: COLLECT_RELEASED is off, released media are kept"
            )
        write_report(self, "cdn_collect_released", report, dry, options["as_json"])
