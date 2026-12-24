"""Does this process see the storage the media files are served from?

    python manage.py cdn_probe_storage [--json] [--adopt]

Run it in every process that uploads or deletes media: web, workers, event
consumers. For each storage it compares the marker (``stapel_cdn.storage_identity``)
and writes, reads and deletes a file of its own. Exit status 1 when one of them
is not verified or not writable, so it works as a container health check. A
deployment without a single stored file has nothing to compare and passes as
``empty``.

``deletes_deferred`` counts objects whose deletion was asked for or begun and
that are still there; ``erasures_open`` the erasure requests without a receipt.
Neither changes the exit status: they are the state of the database, not of this
process. ``cdn_collect_released`` in a process that passes completes the first.

``--adopt`` records the storage seen here as the served one. Needed only after
files were moved without their marker (``.stapel-cdn-storage`` in MEDIA_ROOT).
Refused where fewer than half of a sample of the stored files are found.
"""
import json
import secrets

from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand, CommandError


def writable(storage) -> bool:
    """Write, read back and delete one file."""
    body = secrets.token_hex(16).encode()
    try:
        name = storage.save(f".stapel-cdn-probe-{secrets.token_hex(8)}", ContentFile(body))
        try:
            with storage.open(name, "rb") as handle:
                same = handle.read() == body
        finally:
            storage.delete(name)
        return same and not storage.exists(name)
    except Exception:  # noqa: BLE001 - whatever a storage backend raises
        return False


class Command(BaseCommand):
    help = (
        "Fail unless this process sees, and can write to, the storage the media files are "
        "served from. Counts the deletions that wait for a process that does."
    )
    #: The check of the same name would report the same thing a second time.
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("--json", action="store_true", dest="as_json")
        parser.add_argument(
            "--adopt", action="store_true",
            help="Record the storage seen here as the one files are served from, after files "
                 "were moved without their marker.",
        )

    def handle(self, *args, **options):
        from stapel_cdn import storage_identity as identity
        from stapel_cdn.collection import deletes_deferred
        from stapel_cdn.models import PendingErasure

        found, passed = {}, True
        for key, storage in identity.storages().items():
            if options["adopt"] and not identity.adopt(storage) and not identity.nothing_stored(storage):
                raise CommandError(
                    f"{key}: not adopted, fewer than half of the sampled files are here"
                )
            state = identity.state(storage)
            if state == identity.UNPINNED and identity.nothing_stored(storage):
                state = "empty"
            usable = writable(storage)
            found[key] = {"state": state, "writable": usable}
            passed = passed and usable and state in (identity.VERIFIED, "empty")
        report = {
            "storages": found, "deletes_deferred": deletes_deferred(),
            "erasures_open": PendingErasure.objects.count(), "ok": passed,
        }
        if options["as_json"]:
            self.stdout.write(json.dumps(report, sort_keys=True))
        else:
            for key, row in found.items():
                self.stdout.write(f"{key}: {row['state']} writable={int(row['writable'])}")
            self.stdout.write(
                f"cdn_probe_storage summary: ok={int(passed)} "
                f"deletes_deferred={report['deletes_deferred']} erasures_open={report['erasures_open']}"
            )
        if not passed:
            raise CommandError(
                "storage_not_verified: this process does not see, or cannot write to, the storage "
                "the media files are served from"
            )
