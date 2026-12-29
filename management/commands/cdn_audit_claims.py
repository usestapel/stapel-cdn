"""Count the claims by owner, and what is kept for want of one. Reads only.

    python manage.py cdn_audit_claims [--owner KIND=WHERE ...] [--json]

One line per holder kind (``<service>/<entity_type>``) with its live claims:

* ``own``: the claim's owner uploaded the file. Only such a claim lets the file
  be deleted after its release;
* ``other``: the owner it declared did not. Nothing is wrong with it as such, an
  operator may have added a photo to a customer's entity; it holds the file;
* ``shared``: the file has no uploader (imported by a service, or kept for its
  holders after its account was erased);
* ``unknown``: the claim declared no owner, and holds the file. All claims made
  before 0.37.0 did not.

For ``unknown`` ones say where the owner of the entity is written, in a process
that has the holder's models::

    --owner listings/listing=listings.Listing.owner --owner profiles/profile=id

``app_label.Model.field`` is a field that holds the account; ``id`` means that the
entity id is the account id.

Then the last line. ``released_by_owner``: unreferenced files that
``cdn_collect_released`` deletes when their time has come. ``released_by_others``:
those with an earlier stamp that says nothing about an owner; no job deletes them
and ``cdn_repair_released`` unstamps them. And what no job deletes for want of a
declared owner, as uploads and as the size of the stored originals:

* ``held_files``, ``held_bytes``: under a claim of the kinds ``other``, ``shared``
  or ``unknown`` now;
* ``kept_files``, ``kept_bytes``: nothing references them any more, and nothing
  shows that their uploader let go of them. ``released_by_others`` is among them.

An erasure of their uploader's account deletes both, except what a claim still
holds and nobody else uploaded::

    cdn_audit_claims summary: own=0 other=0 shared=0 unknown=12
    released_by_owner=0 released_by_others=3 held_files=12 held_bytes=48211
    kept_files=5 kept_bytes=10240

(one line). No file, ref or account is named.
"""
import json
from collections import Counter

from django.core.management.base import BaseCommand, CommandError

from stapel_cdn import claim_audit


class Command(BaseCommand):
    help = "Count media claims by owner, and files kept for want of one. Changes nothing."

    def add_arguments(self, parser):
        parser.add_argument(
            "--owner", action="append", default=[], metavar="KIND=WHERE",
            help="Where the owner of an entity is written: "
                 "<service>/<entity_type>=<app_label>.<Model>.<field>, or =id. Repeatable.",
        )
        parser.add_argument(
            "--json", action="store_true", dest="as_json", help="Print one JSON line."
        )

    def handle(self, *args, **options):
        claims = claim_audit.count_claims(self._owners(options["owner"]))
        released = claim_audit.released_counts()
        columns = (claim_audit.OWN, claim_audit.OTHER, claim_audit.SHARED, claim_audit.UNKNOWN)
        totals = sum(claims.values(), Counter())
        summary = {
            **{c: totals[c] for c in columns},
            "released_by_owner": released["by_owner"],
            "released_by_others": released["by_others"],
            **claim_audit.kept_for_want_of_an_owner(),
        }
        if options["as_json"]:
            holders = {kind: {c: claims[kind][c] for c in columns} for kind in sorted(claims)}
            self.stdout.write(json.dumps({**summary, "holders": holders}, sort_keys=True))
            return
        for kind in sorted(claims):
            self.stdout.write(f"{kind}: " + " ".join(f"{c}={claims[kind][c]}" for c in columns))
        self.stdout.write(
            "cdn_audit_claims summary: " + " ".join(f"{k}={v}" for k, v in summary.items())
        )

    @staticmethod
    def _owners(given) -> dict:
        from stapel_cdn.marks import is_holder_kind

        out = {}
        for entry in given:
            kind, _, where = entry.partition("=")
            if not is_holder_kind(kind) or not where:
                raise CommandError(f"--owner {entry!r} is not <service>/<entity_type>=<where>")
            try:
                out[kind] = claim_audit.owner_lookup(where)
            except (LookupError, ValueError) as exc:
                raise CommandError(f"--owner {entry!r}: {exc}") from exc
        return out
