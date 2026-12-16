"""Clear image source metadata older than the retention window.

    python manage.py cdn_purge_source_metadata [--dry-run]

``Image.source_metadata`` (what an upload carried: EXIF incl. GPS, XMP,
IPTC) is kept while the image exists unless
``STAPEL_CDN["SOURCE_METADATA_RETENTION_DAYS"]`` is set; then rows created
more than that many days ago lose it. This is the operator's handle on the
mechanism the beat entry runs (``stapel_cdn.tasks.purge_source_metadata``):
both wrap ``source_metadata.purge_expired_source_metadata``. The image, its
file and its re-encode report stay. Idempotent; a no-op without the setting.
"""
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = (
        "Clear Image.source_metadata on rows older than "
        "STAPEL_CDN['SOURCE_METADATA_RETENTION_DAYS']."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Count the rows that would be cleared; write nothing.",
        )

    def handle(self, *args, **options):
        from stapel_cdn.source_metadata import purge_expired_source_metadata, retention_days

        days = retention_days()
        if days is None:
            self.stdout.write(
                "cdn_purge_source_metadata: SOURCE_METADATA_RETENTION_DAYS is not set; "
                "source metadata is kept while the image exists. Nothing to do."
            )
            return
        dry = options["dry_run"]
        count = purge_expired_source_metadata(dry_run=dry)
        verb = "would clear" if dry else "cleared"
        self.stdout.write(
            f"cdn_purge_source_metadata: {verb} source metadata on {count} image(s) "
            f"older than {days} day(s)"
        )
