"""Options and output shared by the commands that delete in bounded runs."""
import json

from django.core.management.base import CommandError


def add_bounds(parser) -> None:
    parser.add_argument(
        "--limit", type=int, default=None, metavar="N",
        help="Stop after N objects; the rest is left to the next run.",
    )
    parser.add_argument(
        "--time-budget", type=float, default=None, metavar="SECONDS",
        help="Start no new object after this many seconds.",
    )
    parser.add_argument(
        "--json", action="store_true", dest="as_json", help="Print the report as one JSON line."
    )


def bounds_of(options) -> dict:
    limit, budget = options.get("limit"), options.get("time_budget")
    if limit is not None and limit < 1:
        raise CommandError("--limit must be at least 1")
    if budget is not None and budget <= 0:
        raise CommandError("--time-budget must be positive")
    return {"limit": limit, "time_budget": budget}


def write_report(command, name: str, report: dict, dry: bool, as_json: bool, **extra) -> None:
    if as_json:
        command.stdout.write(json.dumps({**report, **extra, "dry_run": dry}, sort_keys=True))
        return
    if report["stopped"]:
        command.stdout.write(f"{name}: stopped by the {report['stopped']}")
    fields = {
        "candidates": report["candidates"], "removed": report["objects_removed"],
        "blobs": report["blobs_unlinked"], "failed": report["failed"],
        **({"deferred": report["deferred"]} if report.get("deferred") else {}),
        "remaining": report["remaining"], **extra, "dry_run": int(dry),
    }
    command.stdout.write(f"{name} summary: " + " ".join(f"{k}={v}" for k, v in fields.items()))
