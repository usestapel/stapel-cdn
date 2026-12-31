"""Does this process see the storage the media files are served from?

    python manage.py cdn_probe_storage [--json]
        [--all-trees-mounted | --adopt [--assert-serving-volume]]

Run it in every process that uploads or deletes media: web, workers, event
consumers. For each storage, and in MEDIA_ROOT for the public, the protected and the
private tree, it compares the marker (``stapel_cdn.storage_identity``) and writes,
reads and deletes a file of its own. Exit status 1 when one of them is not verified
or not writable, so it works as a container health check. Without options it is safe
in every container: it never marks a directory for files that no row records. States:

* ``verified``;
* ``empty``: no row has a file there, nothing to compare with; passes;
* ``mismatch``: the marker recorded for it is not there;
* ``unpinned``: there is no marker yet, and most of the files are not there;
* ``unadopted``: there is a marker that this database did not write;
* ``unreadable``.

``deletes_deferred`` counts objects whose deletion was asked for or begun and
that are still there; ``erasures_open`` the erasure requests without a receipt.
Neither changes the exit status: they are the state of the database, not of this
process. ``cdn_collect_released`` in a process that passes completes the first.

``--all-trees-mounted`` is for the upgrade, before any other process of the new
version starts. The operator states that the public, the protected and the private
tree are all mounted in this process. A tree that holds files no row records is then
marked too, once every other tree is ``verified`` or ``empty``. Refused where none of
the sampled files of a tree is here. A tree without files stays ``empty``, except one
that a stored video would move to: it is marked. Never as a health check: a container may have files of its own in a directory of that name.

``--adopt`` records the storage seen here as the served one. Two uses: files were
moved without their markers (``.stapel-cdn-storage`` in each tree), and
``unadopted``, a volume marked by another database. Refused where fewer than half
of a sample of the stored files are found.

``--adopt --assert-serving-volume`` skips that comparison. The operator states that
this is the volume the files are served from and that the missing ones are lost:
from then on a file that is not here counts as deleted, and an erasure of it is
confirmed. Wrong in a process that has another volume, or lacks one of the trees.
Both forms print how many of the sampled files are here: ``0 of N`` in a deployment
that has files means that this is not the volume.
"""
import json
import secrets

from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand, CommandError


def writable(storage, prefix: str = "") -> bool:
    """Write, read back and delete one file."""
    body = secrets.token_hex(16).encode()
    try:
        name = storage.save(f"{prefix}.stapel-cdn-probe-{secrets.token_hex(8)}", ContentFile(body))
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
            "--all-trees-mounted", action="store_true",
            help="The public, the protected and the private tree are all mounted in this "
                 "process: also mark a tree that holds files no row records, and one that a stored "
                 "video would move to. Not for a health check.",
        )
        parser.add_argument(
            "--adopt", action="store_true",
            help="Record the storage seen here as the one files are served from: after files "
                 "were moved without their marker, or where another database marked it.",
        )
        parser.add_argument(
            "--assert-serving-volume", action="store_true",
            help="With --adopt: this is the volume the files are served from, and those that "
                 "are not here are lost. They count as deleted from then on.",
        )

    def handle(self, *args, **options):
        from stapel_cdn import storage_identity as identity
        from stapel_cdn.collection import deletes_deferred
        from stapel_cdn.models import PendingErasure

        if options["assert_serving_volume"] and not options["adopt"]:
            raise CommandError("--assert-serving-volume belongs to --adopt")
        if options["all_trees_mounted"] and options["adopt"]:
            raise CommandError("--all-trees-mounted is a run of its own, after --adopt")
        looked_for = {}
        if options["adopt"]:
            for tree in identity.trees():
                looked_for[tree.label] = identity.sampled(tree)
            present, total = map(sum, zip(*looked_for.values()))
            if not options["as_json"]:
                for label, (here, of) in looked_for.items():
                    self.stdout.write(f"{label}: {here} of {of} sampled files are here")
                self.stdout.write(f"{present} of {total} sampled files are here")
            for storage in identity.storages().values():
                try:
                    identity.adopt(storage, serving_volume=options["assert_serving_volume"])
                except identity.NotAdopted as exc:
                    raise CommandError(f"not adopted: {exc}") from exc
        if options["all_trees_mounted"]:
            try:
                states = identity.mark_mounted_trees()
            except identity.NotMounted as exc:
                raise CommandError(
                    f"storage_not_verified: not all trees are mounted here: {exc}. If they are and "
                    "the files are lost, see --adopt --assert-serving-volume"
                ) from exc
        else:
            states = {tree: identity.tree_state(tree) for tree in identity.trees()}
        found, passed = {}, True
        for tree, state in states.items():
            # An empty tree may not exist yet; its storage is tried at the root.
            usable = None if tree.prefix and state == identity.EMPTY else writable(tree.storage, tree.prefix)
            found[tree.label] = {"state": state, "writable": usable}
            passed = passed and usable is not False and state in identity.GOOD
        report = {
            "storages": found, "deletes_deferred": deletes_deferred(),
            "erasures_open": PendingErasure.objects.count(), "ok": passed,
        }
        if looked_for:
            report["sampled"] = {"present": present, "of": total}
        if options["as_json"]:
            self.stdout.write(json.dumps(report, sort_keys=True))
        else:
            for key, row in found.items():
                usable = "-" if row["writable"] is None else int(row["writable"])
                self.stdout.write(f"{key}: {row['state']} writable={usable}")
            self.stdout.write(
                f"cdn_probe_storage summary: ok={int(passed)} "
                f"deletes_deferred={report['deletes_deferred']} erasures_open={report['erasures_open']}"
            )
        if not passed:
            raise CommandError(
                "storage_not_verified: this process does not see, or cannot write to, the storage "
                "the media files are served from"
            )
