"""Remove the location from metadata copies stored before 0.36 dropped it.

    python manage.py cdn_drop_source_location [--apply] [--limit N]
        [--time-budget SECONDS] [--after ID]

Since 0.36 ``Image.source_metadata`` is stored without the location unless
``STAPEL_CDN["PRESERVE_SOURCE_LOCATION"]`` is on. Copies stored earlier keep
their coordinates until this command has rewritten them;
``source_metadata.without_location`` says what goes and what stays. The image,
its file and the rest of the copy are not touched.

Without ``--apply`` it only counts. The rows are read in primary key order;
``--limit`` counts rows with a location, ``--time-budget`` is in seconds. A
stopped run prints ``last_id``; pass it as ``--after`` to go on from there, or
run again without it: rows already cleaned are only read. The last line on
stdout is stable::

    cdn_drop_source_location summary: scanned=10 located=3 cleaned=3
    last_id=42 finished=1 dry_run=0

(one line).
"""
import time

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

#: Rows read per query.
BATCH = 500


class Command(BaseCommand):
    help = (
        "Remove GPS and other location fields from Image.source_metadata copies "
        "already stored. Dry run unless --apply."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply", action="store_true", help="Write. Without it the command only counts."
        )
        parser.add_argument(
            "--limit", type=int, default=None, metavar="N",
            help="Stop after N rows that hold a location.",
        )
        parser.add_argument(
            "--time-budget", type=float, default=None, metavar="SECONDS",
            help="Read no new row after this many seconds.",
        )
        parser.add_argument(
            "--after", type=int, default=0, metavar="ID",
            help="Start after this image id (last_id of a stopped run).",
        )

    def handle(self, *args, **options):
        limit, budget = options["limit"], options["time_budget"]
        if limit is not None and limit < 1:
            raise CommandError("--limit must be at least 1")
        if budget is not None and budget <= 0:
            raise CommandError("--time-budget must be positive")
        apply, clock = options["apply"], time.monotonic()
        scanned = located = cleaned = 0
        last, finished = options["after"], True
        for pk, holds in self._rows(last):
            if (limit is not None and located >= limit) or (
                budget is not None and time.monotonic() - clock >= budget
            ):
                finished = False
                break
            scanned += 1
            last = pk
            if holds:
                located += 1
                cleaned += int(apply and self._clean(pk))
        self.stdout.write(
            f"cdn_drop_source_location summary: scanned={scanned} located={located} "
            f"cleaned={cleaned} last_id={last} finished={int(finished)} dry_run={int(not apply)}"
        )

    @staticmethod
    def _rows(after):
        """``(pk, whether the copy holds a location)`` in primary key order."""
        from stapel_cdn.models import Image
        from stapel_cdn.source_metadata import without_location

        while True:
            batch = list(
                Image.objects.filter(pk__gt=after, source_metadata__isnull=False)
                .order_by("pk").values_list("pk", "source_metadata")[:BATCH]
            )
            if not batch:
                return
            for pk, meta in batch:
                yield pk, without_location(meta) is not meta
            after = batch[-1][0]

    @staticmethod
    def _clean(pk) -> bool:
        """Rewrite one copy from its value under the row lock, so an erasure or
        a retention purge that cleared it meanwhile is not undone."""
        from stapel_cdn.models import Image
        from stapel_cdn.source_metadata import without_location

        with transaction.atomic():
            meta = (
                Image.objects.select_for_update().filter(pk=pk)
                .values_list("source_metadata", flat=True).first()
            )
            clean = without_location(meta)
            if clean is meta:
                return False
            Image.objects.filter(pk=pk).update(source_metadata=clean)
            return True
