"""Remove location metadata from the originals already in storage.

    python manage.py cdn_strip_location_metadata [--dry-run]

Since 0.34.0 every new original is stripped before it is written
(``STAPEL_CDN["STRIP_LOCATION_METADATA"]``); this is the sweep for what was
stored before. Per ``(type, file_hash)`` group -- the unit that shares one blob
on disk -- it takes the sibling-group lock, strips the stored original in
place (lossless: ``geostrip.strip_location``, no re-encode), updates
``original_size`` on every row of the group and re-renders the variants, which
may carry the old metadata themselves.

``file_hash`` is not recomputed: it keeps naming the bytes the client sent.
Idempotent -- a group whose original is already clean is skipped untouched, so
a second run rewrites nothing. ``--dry-run`` reports what a run would rewrite
and writes nothing.
"""
import os

from django.core.management.base import BaseCommand
from django.db import transaction


class Command(BaseCommand):
    help = (
        "Strip EXIF/XMP/IPTC location metadata from stored image originals "
        "(in place, lossless) and re-render their variants. Idempotent."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Count the originals that carry location metadata; write nothing.",
        )

    def handle(self, *args, **options):
        from stapel_cdn.geostrip import GeoStripError, strip_location_or_reencode
        from stapel_cdn.models import Image
        from stapel_cdn.ownership import lock_sibling_group
        from stapel_cdn.services import ImageProcessingService

        dry = options["dry_run"]
        report = {"groups": 0, "stripped": 0, "clean": 0, "missing": 0, "failed": 0, "rows_updated": 0}

        groups = (
            Image.objects.order_by()
            .values_list("type", "file_hash")
            .distinct()
        )
        for image_type, file_hash in list(groups):
            report["groups"] += 1
            label = f"{image_type}/{file_hash[:12]}"
            try:
                with transaction.atomic():
                    rows = lock_sibling_group(Image, file_hash, image_type)
                    if not rows:
                        continue
                    lead = rows[0]
                    names = sorted({r.original.name for r in rows if r.original.name})
                    storage = lead.original.storage
                    present = [n for n in names if storage.exists(n)]
                    if not present:
                        report["missing"] += 1
                        self.stderr.write(f"  missing {label}: no stored original")
                        continue
                    pending = []
                    for name in present:
                        with storage.open(name, "rb") as handle:
                            raw = handle.read()
                        clean = strip_location_or_reencode(raw, lead.file_extension)
                        if clean is not raw:
                            pending.append((name, clean))
                    if not pending:
                        report["clean"] += 1
                        continue
                    report["stripped"] += 1
                    if dry:
                        self.stdout.write(f"  would strip {label} ({len(rows)} row(s))")
                        continue
                    for name, clean in pending:
                        path = storage.path(name)
                        tmp = path + ".geostrip"
                        with open(tmp, "wb") as out:
                            out.write(clean)
                        os.replace(tmp, path)
                        report["rows_updated"] += Image.objects.filter(
                            pk__in=[r.pk for r in rows if r.original.name == name]
                        ).update(original_size=len(clean))
                if dry:
                    continue
                # Variants carry their own copy of the metadata until re-rendered.
                lead.refresh_from_db()
                self._rerender(lead, ImageProcessingService)
                self.stdout.write(f"  stripped {label} ({len(rows)} row(s))")
            except (GeoStripError, OSError, ValueError) as exc:
                report["failed"] += 1
                self.stderr.write(f"  FAILED {label}: {exc}")

        verb = "would strip" if dry else "stripped"
        summary = (
            f"cdn_strip_location_metadata: {verb} {report['stripped']} original(s) "
            f"of {report['groups']} group(s); {report['clean']} already clean, "
            f"{report['missing']} missing, {report['failed']} failed, "
            f"{report['rows_updated']} row(s) updated"
        )
        self.stdout.write(summary)

    def _rerender(self, image, service):
        from stapel_cdn.management.commands.regenerate_media import Command as Regen

        Regen()._remove_variant_files(image)
        image.variants_meta = []
        image.is_processed = False
        image.save(update_fields=["variants_meta", "is_processed"])
        service.process_image(image)
