"""Remove location metadata from the images already in storage.

    python manage.py cdn_strip_location_metadata [--dry-run]

Since 0.34.0 every new original is re-encoded without metadata before it is
written (``STAPEL_CDN["STRIP_LOCATION_METADATA"]``); this is the sweep for what
was stored before. Per ``(type, file_hash)`` group -- the unit that shares one
blob on disk -- under the sibling-group lock:

1. inspect the stored original and every variant with libvips (EXIF, XMP,
   IPTC and friends; a group is "done" only when ALL of them are clean);
2. re-render the variants from the original (they are written without
   metadata), THEN
3. atomically replace the original with its metadata-free re-encode
   (``geostrip.sanitize_image``: JPEG q95, PNG lossless, HEIC/AVIF become
   JPEG with the stored name and ``file_extension`` updated on every row);
4. read everything back; a group that still carries metadata is reported as
   failed.

A crash anywhere leaves the group not-done, so the next run picks it up.
``file_hash`` is not recomputed. Any exception is caught per group (reported
as failed, the sweep continues). ``--dry-run`` only inspects: nothing is
re-encoded or written. Idempotent -- a clean group is skipped untouched.
"""
import os

from django.core.management.base import BaseCommand
from django.db import transaction


class Command(BaseCommand):
    help = (
        "Strip EXIF/XMP/IPTC metadata (incl. GPS) from stored image originals "
        "and variants. Idempotent."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Count the groups that carry metadata; re-encode and write nothing.",
        )

    def handle(self, *args, **options):
        from stapel_cdn.models import Image

        dry = options["dry_run"]
        report = {"groups": 0, "stripped": 0, "clean": 0, "missing": 0, "failed": 0, "rows_updated": 0}
        groups = Image.objects.order_by().values_list("type", "file_hash").distinct()
        for image_type, file_hash in list(groups):
            report["groups"] += 1
            label = f"{image_type}/{file_hash[:12]}"
            try:
                outcome = self._group(Image, image_type, file_hash, dry, report)
            except Exception as exc:  # one bad group must not stop the sweep
                report["failed"] += 1
                self.stderr.write(f"  FAILED {label}: {type(exc).__name__}: {exc}")
                continue
            if outcome == "stripped":
                self.stdout.write(f"  {'would strip' if dry else 'stripped'} {label}")

        verb = "would strip" if dry else "stripped"
        self.stdout.write(
            f"cdn_strip_location_metadata: {verb} {report['stripped']} group(s) "
            f"of {report['groups']}; {report['clean']} already clean, "
            f"{report['missing']} missing, {report['failed']} failed, "
            f"{report['rows_updated']} row(s) updated"
        )

    # -- one group ---------------------------------------------------------

    def _group(self, Image, image_type, file_hash, dry, report):
        from stapel_cdn.geostrip import metadata_fields, sanitize_image
        from stapel_cdn.ownership import lock_sibling_group
        from stapel_cdn.services import ImageProcessingService

        with transaction.atomic():
            rows = lock_sibling_group(Image, file_hash, image_type)
            if not rows:
                return "empty"
            lead = rows[0]
            storage = lead.original.storage
            name = lead.original.name
            if not name or not storage.exists(name):
                report["missing"] += 1
                self.stderr.write(f"  missing {image_type}/{file_hash[:12]}: no stored original")
                return "missing"

            with storage.open(name, "rb") as handle:
                raw = handle.read()
            variants = self._variant_paths(lead)
            dirty = bool(metadata_fields(raw)) or any(
                metadata_fields(self._read(p)) for p in variants
            )
            if not dirty:
                report["clean"] += 1
                return "clean"
            report["stripped"] += 1
            if dry:
                return "stripped"

            # Variants first: they never depend on what the original carries.
            self._rerender(lead, ImageProcessingService)
            if metadata_fields(raw):
                clean = sanitize_image(raw)
                self._replace_original(Image, rows, storage, name, clean, report)
            # Judge by reading back, original and variants.
            lead.refresh_from_db()
            leftovers = metadata_fields(self._read(storage.path(lead.original.name)))
            for path in self._variant_paths(lead):
                leftovers += metadata_fields(self._read(path))
            if leftovers:
                raise RuntimeError(f"metadata still present after the rewrite: {leftovers}")
            return "stripped"

    @staticmethod
    def _read(path):
        with open(path, "rb") as handle:
            return handle.read()

    def _replace_original(self, Image, rows, storage, name, clean, report):
        stem = os.path.splitext(name)[0]
        new_name = stem + clean.extension
        path = storage.path(new_name)
        tmp = path + ".geostrip"
        with open(tmp, "wb") as out:
            out.write(clean.data)
        os.replace(tmp, path)  # atomic: readers see the old or the new file
        report["rows_updated"] += Image.objects.filter(pk__in=[r.pk for r in rows]).update(
            original=new_name,
            file_extension=clean.extension,
            original_size=len(clean.data),
            original_width=clean.width,
            original_height=clean.height,
        )
        if new_name != name and storage.exists(name):
            storage.delete(name)

    @staticmethod
    def _variant_paths(image):
        from django.conf import settings

        from stapel_cdn.management.commands.regenerate_media import _VARIANT_FILE_RE
        from stapel_cdn.protected import CLEAN_DIR, protected_rel_dir
        from stapel_cdn.renditions import image_public_dir

        paths = []
        for rel in (image_public_dir(image), os.path.join(protected_rel_dir(image), CLEAN_DIR)):
            directory = os.path.join(settings.MEDIA_ROOT, rel)
            if os.path.isdir(directory):
                paths += [
                    os.path.join(directory, n)
                    for n in sorted(os.listdir(directory))
                    if _VARIANT_FILE_RE.match(n)
                ]
        return paths

    @staticmethod
    def _rerender(image, service):
        from stapel_cdn.management.commands.regenerate_media import Command as Regen

        Regen()._remove_variant_files(image)
        image.variants_meta = []
        image.is_processed = False
        image.save(update_fields=["variants_meta", "is_processed"])
        service.process_image(image)
