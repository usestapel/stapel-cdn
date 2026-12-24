"""Remove location metadata from the images already in storage.

    python manage.py cdn_strip_location_metadata [--dry-run] [--all]
        [--limit N] [--time-budget SECONDS] [--only images|files]
        [--fail-on-error] [--apply-stored-size-policy]

Run it in the background or as a one-off after a deploy, never in the step a
web process waits for: the first run after the upgrade judges every stored
image, at seconds per group.

New uploads are re-encoded without metadata before they are written
(``STAPEL_CDN["STRIP_LOCATION_METADATA"]``); this is the sweep for what was
stored before. It covers ``Image`` originals and renditions, and ``File``
originals whose bytes are an image the sanitiser reads. The unit is a group:
the rows over one stored blob (``type`` + ``file_hash``, or ``file_hash``).

A normal run visits groups with an unmarked row (``location_stripped_at`` is
NULL, see ``stapel_cdn.stripping``) and marks what it has judged, so the next
run has nothing to do. ``--all`` visits every group, longest unvisited first.
``--limit`` and ``--time-budget`` stop between groups; the rest stays queued.

One group, step by step. Decoding, re-encoding and rendering happen with no
transaction open and no lock held:

1. claim it: stamp ``location_strip_attempted_at``. Every other run skips a
   claimed group, whenever that run started, until this one is done with it or
   ``CLAIM_SECONDS`` have passed;
2. inspect every stored original, rendition and unreferenced image file of the
   group; re-encode the dirty originals and inspect the result;
3. short transaction under the group lock: copy what a dirty original carries,
   without the location unless ``PRESERVE_SOURCE_LOCATION`` is on, into
   ``Image.source_metadata`` where a row may keep it and has none
   (``PRESERVE_SOURCE_METADATA``), drop the mark, and set ``is_processed`` to
   False when renditions have to be rendered again;
4. short transaction under the group lock: check that the originals are still
   the bytes that were inspected, replace each file atomically, update the rows;
5. delete the previous file of an original whose extension changed and, only
   in the group's own directory (``<type>/<hash>/`` and its protected and
   private forms), temporary files and images with metadata that no media row
   points at. In a directory of any other shape nothing else is deleted;
6. render the renditions when one is dirty, unreadable or missing, over the
   old files, so their URLs keep answering; then drop stale ones and inspect;
7. short transaction under the group lock: mark the rows whose file is still
   the one that was judged.

Stopped anywhere, the group is unmarked and a normal run finishes it once the
claim has expired: nothing is deleted before its replacement is in place, and
every step repeats harmlessly. (Stopped between 4 and 5 in a shared directory,
the previous file of a converted original stays: no row names it any more.) A
group that fails is released when the run ends. The group lock is ``SELECT ...
FOR UPDATE`` on the group's own rows, held for the stamp of step 1 and the file
work of steps 3 to 7. It delays an upload of the same bytes, a reference sync
or a delete of those rows, and nothing else.

A converted original (HEIC to JPEG) is never written over another row's file:
when the new name is taken, the group fails and nothing changes.

Resolution is kept: a privacy sweep does not shrink old photos.
``--apply-stored-size-policy`` applies ``MAX_STORED_PIXELS`` /
``MAX_STORED_IMAGE_SIZE`` to the image originals it rewrites. ``file_hash`` is
not recomputed. ``--dry-run`` inspects and counts; it writes nothing, not even
marks.

The last line on stdout is stable and carries counts only::

    cdn_strip_location_metadata summary: groups=3 stripped=1 clean=1 repaired=0
    failed=1 skipped=0 remaining=1 dry_run=0

(one line). ``repaired``: no metadata found, but renditions were missing or a
row did not describe its file. ``skipped``: no stored original, or the rows
were deleted meanwhile. ``remaining``: groups still unmarked. The exit code is
0 even when groups failed, unless ``--fail-on-error`` is given.
"""
import hashlib
import itertools
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone

logger = logging.getLogger(__name__)

#: How long a started group is left to the run that started it. Above the worst
#: single group: about 40 child processes, each bounded by SANITIZE_QUEUE_WAIT_S
#: + SANITIZE_TIMEOUT_S (30 s by default), plus the render. A run that outlives
#: its claim is still safe: the lock and the digest check decide every write.
CLAIM_SECONDS = 3600

#: Groups fetched per query; none of them is locked by it.
BATCH = 100


class StripError(RuntimeError):
    """A group that could not be finished. The message names no file or owner."""


@dataclass
class _Plan:
    """What the inspection of one group found."""

    #: stored name -> sha256 of the bytes judged clean.
    judged: dict = field(default_factory=dict)
    #: stored name -> sha256 of the dirty bytes.
    dirty: dict = field(default_factory=dict)
    #: stored name -> geostrip.Sanitized, for the dirty ones.
    clean: dict = field(default_factory=dict)
    #: clean files whose rows state another size (an interrupted rewrite).
    stale_facts: list = field(default_factory=list)
    #: absolute paths of unreferenced files to delete.
    leftovers: list = field(default_factory=list)
    leftover_metadata: bool = False
    dirty_renditions: bool = False
    render: bool = False

    @property
    def outcome(self):
        if self.dirty or self.dirty_renditions or self.leftover_metadata:
            return "stripped"
        if self.stale_facts or self.leftovers or self.render:
            return "repaired"
        return "clean"


class Command(BaseCommand):
    help = (
        "Strip EXIF/XMP/IPTC metadata (incl. GPS) from stored image originals and "
        "renditions. Visits only groups not judged yet; idempotent and resumable. "
        "A background or one-off command, not a bootstrap step."
    )
    #: ``--apply-stored-size-policy``: downscale / quality-step old originals.
    _policy = False
    _all = False

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Inspect and count; re-encode, write and mark nothing.",
        )
        parser.add_argument(
            "--all",
            action="store_true",
            help="Visit every group, not only those without a mark.",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=None,
            metavar="N",
            help="Stop after N groups; the rest stays queued for the next run.",
        )
        parser.add_argument(
            "--time-budget",
            type=float,
            default=None,
            metavar="SECONDS",
            help="Start no new group after this many seconds (the current one is finished).",
        )
        parser.add_argument(
            "--only",
            choices=("images", "files"),
            default=None,
            help="Sweep only Image rows or only File rows. Default: both.",
        )
        parser.add_argument(
            "--fail-on-error",
            action="store_true",
            help="Exit non-zero when any group failed. Default: report it and exit 0.",
        )
        parser.add_argument(
            "--apply-stored-size-policy",
            action="store_true",
            help=(
                "Also apply MAX_STORED_PIXELS / MAX_STORED_IMAGE_SIZE to the rewritten "
                "image originals (downscale, quality steps). Default: keep their resolution."
            ),
        )

    def handle(self, *args, **options):
        from stapel_cdn.models import File, Image

        dry = options["dry_run"]
        limit, budget = options.get("limit"), options.get("time_budget")
        if limit is not None and limit < 1:
            raise CommandError("--limit must be at least 1")
        if budget is not None and budget <= 0:
            raise CommandError("--time-budget must be positive")
        self._policy = bool(options.get("apply_stored_size_policy"))
        self._all = bool(options.get("all"))
        models = {"images": (Image,), "files": (File,)}.get(options.get("only"), (Image, File))
        report = dict.fromkeys(
            ("groups", "stripped", "clean", "repaired", "missing", "gone", "failed",
             "rows_updated", "captured"), 0,
        )
        self._unfinished = []
        started = timezone.now()
        try:
            stopped = self._sweep(models, started, dry, limit, budget, report)
        finally:
            self._release()
        self._summary(report, models, dry, stopped)
        if report["failed"] and options.get("fail_on_error"):
            raise CommandError(f"{report['failed']} group(s) failed")

    def _sweep(self, models, started, dry, limit, budget, report) -> str:
        """Visit the queue; returns why it stopped early, or ``""``."""
        from stapel_cdn.geostrip import LocationStripNoImageStack

        clock = time.monotonic()
        for model, key in self._queue(models, started, dry):
            if limit is not None and report["groups"] >= limit:
                return "limit"
            if budget is not None and time.monotonic() - clock >= budget:
                return "time budget"
            if not dry:
                stamp = self._claim(model, key, started)
                if stamp is None:
                    continue  # another run has it
                self._claimed = (model, key, stamp)
            report["groups"] += 1
            label = self._label(model, key)
            try:
                outcome = self._group(model, key, dry, report)
            except Exception as exc:  # one bad group must not stop the sweep
                report["failed"] += 1
                if not dry:
                    self._unfinished.append(self._claimed)
                self.stderr.write(f"  FAILED {label}: {self._describe(exc)}")
                logger.debug("cdn_strip_location_metadata: %s failed", label, exc_info=True)
                if isinstance(exc, LocationStripNoImageStack):
                    return "no image stack"
                continue
            report[outcome] += 1
            if outcome == "missing":
                if not dry:
                    self._unfinished.append(self._claimed)
                self.stderr.write(f"  missing {label}: no stored original")
            elif outcome in ("stripped", "repaired"):
                self.stdout.write(f"  {'would be ' if dry else ''}{outcome} {label}")
        return ""

    def _summary(self, report, models, dry, stopped):
        remaining = sum(
            model.objects.filter(location_stripped_at__isnull=True)
            .order_by().values(*self._key_fields(model)).distinct().count()
            for model in models
        )
        self.stdout.write(
            f"cdn_strip_location_metadata: {'would strip' if dry else 'stripped'} "
            f"{report['stripped']} group(s) "
            f"of {report['groups']}; {report['clean']} already clean, "
            f"{report['repaired']} {'to repair' if dry else 'repaired'}, "
            f"{report['missing']} missing, {report['failed']} failed, "
            f"{report['rows_updated']} row(s) updated; "
            f"{'would capture' if dry else 'captured'} source metadata for "
            f"{report['captured']} row(s)"
            + (f"; stopped: {stopped}" if stopped else "")
        )
        self.stdout.write(
            "cdn_strip_location_metadata summary: "
            f"groups={report['groups']} stripped={report['stripped']} clean={report['clean']} "
            f"repaired={report['repaired']} failed={report['failed']} "
            f"skipped={report['missing'] + report['gone']} remaining={remaining} "
            f"dry_run={int(dry)}"
        )

    @staticmethod
    def _describe(exc) -> str:
        """The failure without file names (an upload's name is its owner's)."""
        from stapel_cdn.geostrip import LocationStripRefused

        name = type(exc).__name__
        if isinstance(exc, LocationStripRefused):
            return f"{name}: {exc.reason}"
        if isinstance(exc, StripError):
            return f"{name}: {exc}"
        if isinstance(exc, OSError):
            return f"{name}: {exc.strerror}"
        return name

    # -- the queue ---------------------------------------------------------

    @staticmethod
    def _key_fields(model):
        from stapel_cdn.models import Image

        return ("type", "file_hash") if model is Image else ("file_hash",)

    def _label(self, model, key) -> str:
        return f"{key.get('type', 'file')}/{key['file_hash'][:12]}"

    def _candidates(self, model):
        rows = model.objects.all()
        return rows if self._all else rows.filter(location_stripped_at__isnull=True)

    def _queue(self, models, started, dry):
        """``(model, group key)`` pairs, alternating between the models so a
        bounded run reaches both."""
        walk = self._walk if dry else self._claimable
        queues = [zip(itertools.repeat(model), walk(model, started)) for model in models]
        done = object()
        for turn in itertools.zip_longest(*queues, fillvalue=done):
            yield from (item for item in turn if item is not done)

    def _claimable(self, model, started):
        """Groups this run has not started: never attempted first, then the
        longest ago. The caller claims each one, which takes it off the queue."""
        fields = self._key_fields(model)
        while True:
            batch = list(
                self._candidates(model)
                .filter(self._unclaimed(started))
                .exclude(Exists(self._held_rows(model, fields)))
                .order_by(F("location_strip_attempted_at").asc(nulls_first=True), "pk")
                .values(*fields)[:BATCH]
            )
            if not batch:
                return
            seen = set()
            for key in batch:
                if tuple(key.values()) not in seen:
                    seen.add(tuple(key.values()))
                    yield key

    def _walk(self, model, started):
        """Every candidate group once, read-only: each group at its lowest pk."""
        fields = self._key_fields(model)
        rows = self._candidates(model)
        lower = rows.filter(pk__lt=OuterRef("pk"), **{f: OuterRef(f) for f in fields})
        last = 0
        while True:
            batch = list(
                rows.filter(~Exists(lower), pk__gt=last).order_by("pk")
                .values("pk", *fields)[:BATCH]
            )
            if not batch:
                return
            for key in batch:
                last = key.pop("pk")
                yield key

    @staticmethod
    def _unclaimed(started):
        return Q(location_strip_attempted_at__isnull=True) | Q(location_strip_attempted_at__lt=started)

    @staticmethod
    def _held():
        """Rows a run started on less than ``CLAIM_SECONDS`` ago and has not finished."""
        return Q(location_strip_attempted_at__gt=timezone.now() - timedelta(seconds=CLAIM_SECONDS)) & (
            Q(location_stripped_at__isnull=True)
            | Q(location_stripped_at__lt=F("location_strip_attempted_at"))
        )

    def _held_rows(self, model, fields):
        return model.objects.filter(self._held(), **{f: OuterRef(f) for f in fields})

    def _claim(self, model, key, started):
        """Take the group for this run; the stamp written, or None when another
        run has it. Decided under the group lock, so two runs cannot both."""
        from stapel_cdn.ownership import lock_sibling_group

        with transaction.atomic():
            lock_sibling_group(model, key["file_hash"], key.get("type"))
            rows = model.objects.filter(**key)
            if (
                rows.filter(self._held()).exists()
                or not self._candidates(model).filter(self._unclaimed(started), **key).exists()
            ):
                return None
            stamp = max(timezone.now(), started)
            rows.update(location_strip_attempted_at=stamp)
        return stamp

    def _release(self):
        """Give up the claims on groups that still have an unmarked row, so
        the next run need not wait for them to expire. At the end of the run:
        until then the stamp keeps this run from taking them twice."""
        for model, key, stamp in self._unfinished:
            model.objects.filter(location_strip_attempted_at=stamp, **key).update(
                location_strip_attempted_at=stamp - timedelta(seconds=CLAIM_SECONDS)
            )

    # -- one group ---------------------------------------------------------

    def _group(self, model, key, dry, report) -> str:
        from stapel_cdn.models import Image
        from stapel_cdn.services import ImageProcessingService
        from stapel_cdn.stripping import capturable, capture_source_metadata

        rows = list(model.objects.filter(**key).order_by("pk"))
        if not rows:
            return "gone"
        storage = rows[0].original.storage
        present = {n for n in {r.original.name for r in rows if r.original.name} if storage.exists(n)}
        if not any(
            r.original.name in present and (self._all or r.location_stripped_at is None)
            for r in rows
        ):
            return "missing"

        plan = self._inspect(model, rows, sorted(present), dry)
        if dry:
            if model is Image:
                report["captured"] += len(capturable([r for r in rows if r.original.name in plan.dirty]))
            return plan.outcome
        if plan.outcome != "clean":
            with transaction.atomic():
                locked = self._lock(model, key)
                for name, clean in plan.clean.items():
                    if model is Image:
                        report["captured"] += capture_source_metadata(
                            [r for r in locked if r.original.name == name], clean.source_metadata
                        )
                values = {"location_stripped_at": None}
                if plan.render:
                    values["is_processed"] = False
                model.objects.filter(pk__in=[r.pk for r in locked]).update(**values)
            self._replace(model, key, plan, report)
            self._drop_leftovers(model, key, plan)
            if plan.render:
                lead = model.objects.filter(**key).order_by("pk").first()
                if lead is None:
                    return "gone"
                try:
                    self._rerender(lead, ImageProcessingService)
                    self._share_renditions(lead, key)
                    self._check_renditions(lead)
                except Exception:
                    if self._forget_deleted(model, key, lead):
                        return "gone"
                    raise
                if self._forget_deleted(model, key, lead):
                    return "gone"
        return plan.outcome if self._mark(model, key, plan) else "gone"

    @staticmethod
    def _lock(model, key):
        from stapel_cdn.ownership import lock_sibling_group

        return lock_sibling_group(model, key["file_hash"], key.get("type"))

    def _inspect(self, model, rows, present, dry) -> _Plan:
        """Judge every file of the group; re-encode dirty originals in memory."""
        from stapel_cdn.geostrip import metadata_fields, sanitize_image
        from stapel_cdn.models import Image

        plan = _Plan()
        storage = rows[0].original.storage
        is_image = model is Image
        for name in present:
            path = storage.path(name)
            if not is_image and not self._is_strippable(path):
                plan.judged[name] = self._digest(path)
                continue
            raw = self._read(path)
            digest = hashlib.sha256(raw).hexdigest()
            if not metadata_fields(raw):
                plan.judged[name] = digest
                if any(r.original.name == name and r.original_size != len(raw) for r in rows):
                    plan.stale_facts.append(name)
                continue
            plan.dirty[name] = digest
            if dry:
                continue
            clean = sanitize_image(
                raw,
                stored_size_policy=is_image and self._policy,
                want_metadata=None if is_image else False,
            )
            fields = metadata_fields(clean.data)
            if fields:
                raise StripError(f"metadata still present after the re-encode ({len(fields)} field(s))")
            plan.clean[name] = clean
        self._inspect_leftovers(rows, plan)
        if is_image:
            self._inspect_renditions(rows, plan)
        return plan

    def _inspect_leftovers(self, rows, plan):
        """Files in the group's own directories that no row and no rendition
        accounts for. A directory other groups may share is not looked at."""
        from stapel_cdn.geostrip import LocationStripRefused, LocationStripUnavailable, metadata_fields
        from stapel_cdn.stripping import TEMP_SUFFIX, is_group_directory, names_in_use, same_file

        storage = rows[0].original.storage
        originals = {r.original.name for r in rows if r.original.name}
        renditions = set(self._variant_paths(rows[0]))
        for directory in sorted({os.path.dirname(storage.path(r.original.name)) for r in rows if r.original.name}):
            if not is_group_directory(directory, rows[0].file_hash) or not os.path.isdir(directory):
                continue
            for entry in sorted(os.listdir(directory)):
                path = os.path.join(directory, entry)
                name = os.path.relpath(path, storage.location).replace(os.sep, "/")
                if (
                    path in renditions
                    or not os.path.isfile(path)
                    or any(same_file(storage, name, original) for original in originals)
                ):
                    continue
                if entry.endswith(TEMP_SUFFIX):
                    plan.leftovers.append(path)
                elif self._is_strippable(path):
                    try:
                        dirty = metadata_fields(self._read(path))
                    except LocationStripUnavailable:
                        raise
                    except LocationStripRefused:
                        self.stderr.write(
                            f"  unreferenced file next to {rows[0].file_hash[:12]} cannot be decoded; left alone"
                        )
                        continue
                    if dirty and not names_in_use(storage, [name]):
                        plan.leftovers.append(path)
                        plan.leftover_metadata = True

    def _inspect_renditions(self, rows, plan):
        from stapel_cdn.geostrip import LocationStripRefused, LocationStripUnavailable, metadata_fields

        paths = self._renditions(rows)
        for path in paths:
            try:
                if metadata_fields(self._read(path)):
                    plan.dirty_renditions = plan.render = True
            except LocationStripUnavailable:
                raise
            except LocationStripRefused:  # half-written
                plan.render = True
        on_disk = {os.path.basename(p) for p in paths}
        for row in rows:
            listed = {str(e.get("url", "")).rsplit("/", 1)[-1] for e in row.variants_meta or []}
            # A row still waiting for its first pass gets it here: the pass may
            # equally be one that an earlier run of this command did not finish.
            if not row.is_processed or not on_disk or not listed <= on_disk:
                plan.render = True

    def _replace(self, model, key, plan, report):
        from stapel_cdn.decoders import decode_dimensions
        from stapel_cdn.models import Image
        from stapel_cdn.stripping import replace_original, unlink_unused

        if not plan.dirty and not plan.stale_facts:
            return
        created = []
        try:
            with transaction.atomic():
                rows = self._lock(model, key)
                if not rows:
                    return
                storage = rows[0].original.storage
                in_use = {r.original.name for r in rows}
                for name, digest in plan.dirty.items():
                    if name in in_use and self._digest(storage.path(name)) != digest:
                        raise StripError("an original changed while it was inspected; run again")
                for name in plan.dirty:
                    if name not in in_use:
                        continue
                    clean = plan.clean[name]
                    new_name, is_new = replace_original(rows, name, clean)
                    if is_new:
                        created.append(new_name)  # only files THIS attempt created
                    plan.judged[new_name] = hashlib.sha256(clean.data).hexdigest()
                    report["rows_updated"] += sum(r.original.name == name for r in rows)
                    if new_name != name:
                        plan.leftovers.append(storage.path(name))
                for name in plan.stale_facts:
                    stale = [r.pk for r in rows if r.original.name == name]
                    with storage.open(name, "rb") as handle:
                        values = {"original_size": handle.size}
                        if model is Image:
                            size = decode_dimensions(handle, os.path.splitext(name)[1].lower())
                            if size:
                                values["original_width"], values["original_height"] = size
                    report["rows_updated"] += model.objects.filter(pk__in=stale).update(**values)
        except Exception:
            # The rows roll back to the old names: keep their files, drop the
            # new ones this attempt created.
            unlink_unused(model, key, storage, [storage.path(name) for name in created])
            raise

    def _drop_leftovers(self, model, key, plan):
        """Delete the files no row points at, once the new state is committed."""
        from stapel_cdn.stripping import unlink_unused

        if not plan.leftovers:
            return
        with transaction.atomic():
            rows = self._lock(model, key)
            if not rows:
                return
            unlink_unused(model, key, rows[0].original.storage, plan.leftovers)

    @staticmethod
    def _rerender(image, service):
        """Render over the old files, then drop the ones this pass did not write."""
        from stapel_cdn.stripping import unlink_unused

        service.process_image(image)
        image.refresh_from_db()
        written = {str(e.get("url", "")).rsplit("/", 1)[-1] for e in image.variants_meta or []}
        unlink_unused(
            type(image), {"type": image.type, "file_hash": image.file_hash}, image.original.storage,
            [p for p in Command._renditions([image]) if os.path.basename(p) not in written],
        )

    @staticmethod
    def _share_renditions(lead, key):
        """The files are the group's: every row describes the ones just written."""
        model = type(lead)
        model.objects.filter(**key).exclude(pk=lead.pk).update(
            variants_meta=lead.variants_meta, preview_b64=lead.preview_b64,
            meta_reason=lead.meta_reason, is_processed=True,
        )
        model.objects.filter(variants_ready_at__isnull=True, **key).update(
            variants_ready_at=timezone.now()
        )

    def _check_renditions(self, lead):
        from stapel_cdn.geostrip import metadata_fields

        for path in self._renditions([lead]):
            if metadata_fields(self._read(path)):
                raise StripError("metadata still present in a rendition after rendering")

    def _forget_deleted(self, model, key, lead) -> bool:
        """An image erased while it was rendered must not get its files back."""
        from stapel_cdn.stripping import unlink_unused

        with transaction.atomic():
            if self._lock(model, key):
                return False
            unlink_unused(model, key, lead.original.storage, self._variant_paths(lead))
        return True

    def _mark(self, model, key, plan) -> bool:
        """Mark the rows whose stored file is the one that was judged."""
        with transaction.atomic():
            rows = self._lock(model, key)
            if not rows:
                return False
            storage = rows[0].original.storage
            clean = {
                name for name in {r.original.name for r in rows}
                if name in plan.judged and storage.exists(name)
                and self._digest(storage.path(name)) == plan.judged[name]
            }
            judged = [r.pk for r in rows if r.original.name in clean]
            model.objects.filter(pk__in=judged).update(location_stripped_at=timezone.now())
            if len(judged) < len(rows):
                self._unfinished.append(self._claimed)
        return True

    # -- files -------------------------------------------------------------

    @staticmethod
    def _read(path):
        with open(path, "rb") as handle:
            return handle.read()

    @staticmethod
    def _digest(path):
        with open(path, "rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()

    @staticmethod
    def _is_strippable(path):
        from stapel_cdn.geostrip import carries_strippable_image

        with open(path, "rb") as handle:
            return carries_strippable_image(handle)

    @staticmethod
    def _renditions(rows):
        """The group's rendition files; never a stored original, whatever its name."""
        originals = {r.original.path for r in rows if r.original.name}
        originals = [p for p in originals if os.path.exists(p)]
        return [
            p for p in Command._variant_paths(rows[0])
            if not any(p == o or os.path.samefile(p, o) for o in originals)
        ]

    @staticmethod
    def _variant_paths(image):
        from django.conf import settings

        from stapel_cdn.management.commands.regenerate_media import _VARIANT_FILE_RE
        from stapel_cdn.models import Image
        from stapel_cdn.protected import CLEAN_DIR, protected_rel_dir
        from stapel_cdn.renditions import image_public_dir

        if not isinstance(image, Image):
            return []
        root = os.path.abspath(settings.MEDIA_ROOT)  # as FileSystemStorage resolves it
        paths = []
        for rel in (image_public_dir(image), os.path.join(protected_rel_dir(image), CLEAN_DIR)):
            directory = os.path.join(root, rel)
            if os.path.isdir(directory):
                paths += [
                    os.path.join(directory, n)
                    for n in sorted(os.listdir(directory))
                    if _VARIANT_FILE_RE.match(n)
                ]
        return paths
