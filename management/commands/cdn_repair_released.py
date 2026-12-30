"""Take the release stamp off files that nothing shows their uploader released.

    python manage.py cdn_repair_released [--forget-names] [--apply] [--json]

Since 0.37.0 a release stamp says whether the claim was the uploader's own, and
``cdn_collect_released`` goes by that. A stamp of an earlier version does not say
it. This command takes every such stamp off, and the clock with it. The files
stay; the erasure of their uploader deletes them, and so does the collector once
their uploader's own claim was made and released again. A file without an uploader
goes only with an erasure of the file itself (``cdn_audit_claims --unowned``). What a
service imported (``cdn.import_from_url``) keeps its stamp and is collected.

``--forget-names`` also gives every file that ``cdn_audit_claims --unowned`` lists a
name of our own: up to 0.36.2 it kept its uploader's when their user row was deleted
directly. It cannot tell these from files the host stored without an uploader, so
look at the list first. A link to the original made earlier then answers 404.

Without ``--apply`` it counts and changes nothing. It deletes nothing in either
case. Files that an erasure is waiting for are left alone. Run it when every
process runs 0.37.0. Idempotent. The last line::

    cdn_repair_released summary: candidates=3 repaired=0 dry_run=1

and with ``--forget-names``: ``candidates=3 repaired=0 names=2 renamed=0 dry_run=1``.
"""
import json

from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = (
        "Keep media whose last claim was released by somebody who is not known to be its "
        "uploader: removes the release stamp. Counts only, without --apply."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply", action="store_true", help="Write. Without it the command only counts."
        )
        parser.add_argument(
            "--forget-names", action="store_true",
            help="Also rename files without an uploader that have the name a client gave them.",
        )
        parser.add_argument(
            "--json", action="store_true", dest="as_json", help="Print one JSON line."
        )

    def handle(self, *args, **options):
        from stapel_cdn.claim_audit import forget_names, repair_released

        dry = not options["apply"]
        report = repair_released(dry_run=dry)
        if options["forget_names"]:
            report |= forget_names(dry_run=dry)
        if options["as_json"]:
            self.stdout.write(json.dumps({**report, "dry_run": dry}, sort_keys=True))
            return
        self.stdout.write(
            "cdn_repair_released summary: "
            + " ".join(f"{k}={v}" for k, v in report.items()) + f" dry_run={int(dry)}"
        )
