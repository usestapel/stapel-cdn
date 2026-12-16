"""Remove location metadata from the images already in storage.

    python manage.py cdn_strip_location_metadata [--dry-run] [--apply-stored-size-policy]

Since 0.34.0 every new original is re-encoded without metadata before it is
written (``STAPEL_CDN["STRIP_LOCATION_METADATA"]``); this is the sweep for what
was stored before. Per ``(type, file_hash)`` group -- the unit that shares one
blob on disk -- under the sibling-group lock:

1. inspect the stored original and every variant with libvips (EXIF, XMP,
   IPTC and friends; a group is "done" only when ALL of them are clean);
2. capture what each dirty original carries into ``Image.source_metadata``
   of its rows that have none yet (``PRESERVE_SOURCE_METADATA``), committed
   in its own transaction BEFORE any file is rewritten, so a crash later in
   the group cannot lose it; a row that already holds metadata is never
   overwritten. Only rows WITH an owner are captured: a row whose owner was
   erased, or a service-owned one (``uploaded_by`` NULL, e.g. an imported
   avatar), would hold personal data no account erasure can reach. Rows
   older than ``SOURCE_METADATA_RETENTION_DAYS`` are not captured either;
3. re-render the variants from the original (they are written without
   metadata), THEN
4. atomically replace each distinct stored original of the group with its
   metadata-free re-encode
   (``geostrip.sanitize_image``: JPEG q95, PNG lossless, HEIC/AVIF become
   JPEG with the stored name and ``file_extension`` updated on every row);
5. read everything back; a group that still carries metadata is reported as
   failed.

Resolution is kept: a privacy sweep does not shrink old photos. The
stored-size policy of new uploads (``MAX_STORED_PIXELS``,
``MAX_STORED_IMAGE_SIZE``) applies only with ``--apply-stored-size-policy``.

A crash anywhere leaves the group not-done, so the next run picks it up.
``file_hash`` is not recomputed. Any exception is caught per group (reported
as failed, the sweep continues). ``--dry-run`` only inspects: nothing is
re-encoded or written; it reports how many rows would get metadata captured.
Idempotent -- a clean group is skipped untouched.
"""
import os

from django.core.management.base import BaseCommand
from django.db import transaction


class Command(BaseCommand):
    help = (
        "Strip EXIF/XMP/IPTC metadata (incl. GPS) from stored image originals "
        "and variants. Idempotent."
    )
    #: ``--apply-stored-size-policy``: downscale / quality-step old originals.
    _policy = False

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Count the groups that carry metadata; re-encode and write nothing.",
        )
        parser.add_argument(
            "--apply-stored-size-policy",
            action="store_true",
            help=(
                "Also apply MAX_STORED_PIXELS / MAX_STORED_IMAGE_SIZE to the rewritten "
                "originals (downscale, quality steps). Default: keep their resolution."
            ),
        )

    def handle(self, *args, **options):
        from stapel_cdn.models import Image

        dry = options["dry_run"]
        self._policy = bool(options.get("apply_stored_size_policy"))
        report = {
            "groups": 0, "stripped": 0, "clean": 0, "missing": 0, "failed": 0,
            "rows_updated": 0, "captured": 0,
        }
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
            f"{report['rows_updated']} row(s) updated; "
            f"{'would capture' if dry else 'captured'} source metadata for "
            f"{report['captured']} row(s)"
        )

    # -- one group ---------------------------------------------------------

    def _capture(self, Image, image_type, file_hash, dry, report):
        """Phase 1: source metadata of dirty originals into rows lacking it.

        Its own transaction, committed before phase 2 rewrites any file.
        Returns ``{sha256(raw): Sanitized}`` so phase 2 does not decode the
        same bytes twice.
        """
        import hashlib

        from stapel_cdn.geostrip import metadata_fields, preserve_source_metadata, sanitize_image
        from stapel_cdn.ownership import lock_sibling_group
        from stapel_cdn.source_metadata import retention_cutoff

        if not preserve_source_metadata():
            return {}
        cutoff = retention_cutoff()
        done = {}
        with transaction.atomic():
            rows = lock_sibling_group(Image, file_hash, image_type)
            pending = [
                r for r in rows
                if r.source_metadata is None
                and r.original.name
                and r.uploaded_by_id is not None
                and (cutoff is None or r.created_at >= cutoff)
            ]
            if not pending:
                return {}
            storage = rows[0].original.storage
            for name in sorted({r.original.name for r in pending}):
                if not storage.exists(name):
                    continue
                with storage.open(name, "rb") as handle:
                    raw = handle.read()
                if not metadata_fields(raw):
                    continue  # clean file: nothing left to capture
                targets = [r.pk for r in pending if r.original.name == name]
                if dry:
                    report["captured"] += len(targets)
                    continue
                clean = sanitize_image(raw, stored_size_policy=self._policy)
                done[hashlib.sha256(raw).hexdigest()] = clean
                if clean.source_metadata is not None:
                    report["captured"] += Image.objects.filter(
                        pk__in=targets, source_metadata__isnull=True
                    ).update(source_metadata=clean.source_metadata)
        return done

    def _group(self, Image, image_type, file_hash, dry, report):
        import hashlib

        from stapel_cdn.geostrip import metadata_fields, sanitize_image
        from stapel_cdn.ownership import lock_sibling_group
        from stapel_cdn.services import ImageProcessingService

        captured = self._capture(Image, image_type, file_hash, dry, report)
        label = f"{image_type}/{file_hash[:12]}"
        with transaction.atomic():
            rows = lock_sibling_group(Image, file_hash, image_type)
            if not rows:
                return "empty"
            lead = rows[0]
            storage = lead.original.storage
            # Rows of one group may sit on different stored names (another
            # uploader, another filename); every distinct file is judged and
            # rewritten on its own.
            names = sorted({r.original.name for r in rows if r.original.name})
            present = [n for n in names if storage.exists(n)]
            if not present:
                report["missing"] += 1
                self.stderr.write(f"  missing {label}: no stored original")
                return "missing"

            raws = {}
            for name in present:
                with storage.open(name, "rb") as handle:
                    raws[name] = handle.read()
            dirty_names = [n for n in present if metadata_fields(raws[n])]
            variants = self._variant_paths(lead)
            variants_dirty = any(metadata_fields(self._read(p)) for p in variants)
            if not dirty_names and not variants_dirty:
                report["clean"] += 1
                return "clean"
            report["stripped"] += 1
            if dry:
                return "stripped"

            written = []
            retired = []
            try:
                # Variants first: they never depend on what the original carries.
                self._rerender(lead, ImageProcessingService)
                for name in dirty_names:
                    clean = captured.get(hashlib.sha256(raws[name]).hexdigest()) or sanitize_image(
                        raws[name], stored_size_policy=self._policy
                    )
                    new_name = os.path.splitext(name)[0] + clean.extension
                    existed = storage.exists(new_name)
                    self._write(storage, new_name, clean.data)
                    if new_name != name:
                        if not existed:
                            written.append(new_name)  # only files THIS attempt created
                        retired.append(name)
                    report["rows_updated"] += Image.objects.filter(
                        pk__in=[r.pk for r in rows if r.original.name == name]
                    ).update(
                        original=new_name,
                        file_extension=clean.extension,
                        original_size=len(clean.data),
                        original_width=clean.width,
                        original_height=clean.height,
                        reencode_report=clean.report,
                    )
                # Judge by reading back every row's file and every variant.
                leftovers = []
                for row in Image.objects.filter(pk__in=[r.pk for r in rows]):
                    leftovers += metadata_fields(self._read(storage.path(row.original.name)))
                for path in self._variant_paths(lead):
                    leftovers += metadata_fields(self._read(path))
                if leftovers:
                    raise RuntimeError(f"metadata still present after the rewrite: {leftovers}")
            except Exception:
                # The DB rolls back to the old names: keep their files, drop
                # the new ones this attempt created.
                for new_name in written:
                    storage.delete(new_name)
                raise

            # Old files go only once the new state is committed, and only
            # when no row still points at them.
            def retire(names=tuple(retired)):
                for name in names:
                    if not Image.objects.filter(original=name).exists() and storage.exists(name):
                        storage.delete(name)

            transaction.on_commit(retire)
            return "stripped"

    @staticmethod
    def _write(storage, name, data):
        path = storage.path(name)
        tmp = path + ".geostrip"
        with open(tmp, "wb") as out:
            out.write(data)
        os.replace(tmp, path)  # atomic: readers see the old or the new file

    @staticmethod
    def _read(path):
        with open(path, "rb") as handle:
            return handle.read()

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
