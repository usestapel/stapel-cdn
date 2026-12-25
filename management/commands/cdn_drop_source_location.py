"""Remove the location, and only the location, from stored metadata copies.

    python manage.py cdn_drop_source_location [--apply] [--limit N]
        [--time-budget SECONDS] [--after ID]

It edits ``Image.source_metadata``, the copy of what an upload carried. Image files
are neither read nor written: originals are stored without metadata, and
``cdn_strip_location_metadata`` does that for old ones.

What goes (``stapel_cdn.location_fields``): the EXIF GPS directory and ``GPS*`` tags
of a copy that holds a position, the GPS and place properties inside XMP, text
chunks that are such a field themselves (``exif:GPSLatitude``), the IPTC
place fields (city, sub-location, province or state, country code and name, content
location), and the coordinates derived from them (``derived.gps``). Every other tag
and IPTC field, the rest of the XMP text and every other text chunk stay byte for byte. A copy without a location
is neither changed nor counted.

What stays although it holds a location is counted as ``not_removed`` and named: an
XMP packet that cannot be edited without losing more (such a copy is not changed at
all), a raw EXIF, IPTC or XMP profile inside a PNG text chunk or an EXIF tag,
coordinates in the text of a chunk or an IPTC field. The maker note and other free
text (captions, comments) are not examined; they may hold or mention a place.

Without ``--apply`` it only counts. The rows are read in primary key order;
``--limit`` counts rows with a location to remove, ``--time-budget`` is in seconds.
A stopped run prints ``last_id``; pass it as ``--after`` to go on from there, or
run again without it: rows already cleaned are only read. The last line on
stdout is stable::

    cdn_drop_source_location summary: scanned=10 located=3 cleaned=3
    not_removed=1 last_id=42 finished=1 dry_run=0

(one line).
"""
import time

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

#: Rows read per query.
BATCH = 500
#: Copies with a location that stays are named up to this many.
SHOWN = 20


class Command(BaseCommand):
    help = (
        "Remove the GPS tags of EXIF, the GPS and place properties of XMP and the place "
        "fields of IPTC from stored Image.source_metadata copies, and nothing else. Copies without a location are not "
        "touched or counted. Dry run unless --apply."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply", action="store_true", help="Write. Without it the command only counts."
        )
        parser.add_argument(
            "--limit", type=int, default=None, metavar="N",
            help="Stop after N rows that hold a location to remove.",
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
        scanned = located = cleaned = not_removed = 0
        last, finished = options["after"], True
        for pk, holds, left in self._rows(last):
            if (limit is not None and located >= limit) or (
                budget is not None and time.monotonic() - clock >= budget
            ):
                finished = False
                break
            scanned += 1
            last = pk
            if left:
                not_removed += 1
                if not_removed <= SHOWN:
                    self.stdout.write(f"image {pk}: location present, not removed ({', '.join(left)})")
            if holds:
                located += 1
                cleaned += int(apply and self._clean(pk))
        if not_removed > SHOWN:
            self.stdout.write(f"location present, not removed: only the first {SHOWN} are named")
        self.stdout.write(
            f"cdn_drop_source_location summary: scanned={scanned} located={located} "
            f"cleaned={cleaned} not_removed={not_removed} last_id={last} "
            f"finished={int(finished)} dry_run={int(not apply)}"
        )

    @staticmethod
    def _rows(after):
        """``(pk, whether there is a location to remove, what keeps one)`` in
        primary key order."""
        from stapel_cdn.location_fields import drop_location
        from stapel_cdn.models import Image

        while True:
            batch = list(
                Image.objects.filter(pk__gt=after, source_metadata__isnull=False)
                .order_by("pk").values_list("pk", "source_metadata")[:BATCH]
            )
            if not batch:
                return
            for pk, meta in batch:
                clean, left = drop_location(meta)
                yield pk, clean is not meta, left
            after = batch[-1][0]

    @staticmethod
    def _clean(pk) -> bool:
        """Rewrite one copy from its value under the row lock, so an erasure or
        a retention purge that cleared it meanwhile is not undone."""
        from stapel_cdn.location_fields import drop_location
        from stapel_cdn.models import Image

        with transaction.atomic():
            meta = (
                Image.objects.select_for_update().filter(pk=pk)
                .values_list("source_metadata", flat=True).first()
            )
            clean, _left = drop_location(meta)
            if clean is meta:
                return False
            Image.objects.filter(pk=pk).update(source_metadata=clean)
            return True
