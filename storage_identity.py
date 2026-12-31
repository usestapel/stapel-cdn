"""Is the storage this process sees the one the files are served from?

A process can answer "that file is gone" only for the storage it looks at. The
web process, an event consumer and a worker are deployed apart, and each has a
``MEDIA_ROOT`` of its own to get right. So the storage carries a marker, a file
with a random id, and the database holds the same id
(:class:`~stapel_cdn.models.StorageIdentity`). A process whose storage has the
marker sees the served storage. One that does not deletes nothing and confirms
nothing: the object keeps its row, and a process that does see the storage
finishes it (``collection.collect_released``, or the repeated request).

**Per tree.** The protected and the private prefix may be volumes of their own,
so each of them carries the marker beside the public tree (:class:`Tree`): one id,
and the name of the tree it was written for. An object is confirmed against the
trees its files are in: the original, the renditions and the clean copies. A tree
no row has a file in is :data:`EMPTY`: no deletion waits for it, but a video is
not moved into it before it is marked.

The marker needs no operator. Until there is one, the first process that finds
at least half of a sample of the stored files writes it: at an upload, a
deletion, a collection, or the start of a worker. A process that sees none of
them cannot. Before that, a file that was seen and is gone after the delete is
proof enough; one that was missing to begin with is not. Files that no row records
count only when an operator states that all trees are mounted
(:func:`mark_mounted_trees`).

A marker this database did not write is never accepted by itself
(:data:`UNADOPTED`): another database may use the volume. :func:`adopt` accepts it,
for an operator (``manage.py cdn_probe_storage --adopt``).

What it cannot tell: a copy of the whole volume carries the marker too, and a
volume mounted below one of the trees is not looked at.
"""
from __future__ import annotations

import logging
import re
import secrets
import time
from dataclasses import dataclass, field

from .storage import VideoStorage, holder

logger = logging.getLogger(__name__)

#: In the root of every tree. No media path starts with a dot, and the content
#: is a random id that means nothing outside this database, and the tree's label.
MARKER_NAME = ".stapel-cdn-storage"

#: The storage under ``MEDIA_ROOT`` (``storage.cdn_storage``).
MEDIA = "media"
#: Django's default storage when it is another one; only ``Video.original`` uses it.
DEFAULT = "default"

VERIFIED = "verified"
#: No row has a file here and there is no marker: nothing to compare with.
EMPTY = "empty"
#: No marker was ever written: no process has found the stored files yet.
UNPINNED = "unpinned"
#: There is a marker, and this database has not written or adopted it.
UNADOPTED = "unadopted"
#: The marker is missing here, or it is another one.
MISMATCH = "mismatch"
UNREADABLE = "unreadable"

#: States in which nothing is wrong.
GOOD = frozenset({VERIFIED, EMPTY})

#: Newest and oldest rows per model that are looked for before a marker is written.
SAMPLE = 10

#: One held object is reported at most this often per process (seconds).
REPORT_AGAIN_AFTER = 3600
#: And an upload tries at most this often to write a marker that is missing.
TRY_AGAIN_AFTER = 60

_ID = re.compile(r"([0-9a-f]{32}) (\S.*)")
_reported: dict = {}
_settled: set = set()
_tried: dict = {}


class NotAdopted(RuntimeError):
    """:func:`adopt` refused; the message says why."""


class NotMounted(RuntimeError):
    """:func:`mark_mounted_trees` refused; the message names the tree."""


@dataclass(frozen=True)
class Tree:
    """A part of a storage that may be a volume of its own."""

    key: str
    #: ``""`` or ``"x/"``.
    prefix: str
    storage: object = field(compare=False, repr=False)

    @property
    def label(self) -> str:
        return f"{self.key}/{self.prefix.rstrip('/')}" if self.prefix else self.key

    @property
    def marker_name(self) -> str:
        return self.prefix + MARKER_NAME


def key_of(storage) -> str:
    from .storage import cdn_storage

    if storage is cdn_storage:
        return MEDIA
    try:
        return MEDIA if storage.path("x") == cdn_storage.path("x") else DEFAULT
    except NotImplementedError:
        return DEFAULT


def has_paths(storage) -> bool:
    try:
        storage.path("x")
    except NotImplementedError:
        return False
    return True


def storages() -> dict:
    """The storages originals are in, by key."""
    from .erasure import media_models

    found = {}
    for model in media_models():
        storage = model._meta.get_field("original").storage
        found.setdefault(key_of(storage), storage)
    return found


def _prefixes(key: str) -> list[str]:
    """The prefixes of a storage's trees, the longest first. One that was
    configured before and has a marker still counts."""
    from .models import StorageIdentity
    from .protected import private_prefix, protected_prefix

    if key != MEDIA:
        return [""]
    recorded = StorageIdentity.objects.filter(key=key).values_list("trees", flat=True).first()
    found = {"", protected_prefix(), private_prefix(), *(recorded or ())}
    return sorted(found, key=lambda p: (-len(p), p))


def trees() -> list[Tree]:
    return [
        Tree(key, prefix, storage)
        for key, storage in storages().items() for prefix in reversed(_prefixes(key))
    ]


def tree_of(storage, name: str) -> Tree:
    """The tree the stored ``name`` lives in."""
    storage = holder(storage, name)
    key = key_of(storage)
    return Tree(key, next(p for p in _prefixes(key) if name.startswith(p)), storage)


def tree_state(tree: Tree) -> str:
    """The state of one tree, one of the constants above.

    Writes the marker when there is none yet and this tree holds the files, but
    not inside a transaction: rolled back, it would leave a marker the database
    does not know. Never cached: a volume can be unmounted from a running process.
    """
    try:
        row = _identity(tree.key)
        found = _read(tree)
        if found is not None and (row is None or tree.prefix not in row.trees):
            row = _identity(tree.key)  # another process may have written both meanwhile
        if row is not None and tree.prefix in row.trees:
            return VERIFIED if found == (row.marker, tree.label) else MISMATCH
        if found is None:
            if nothing_stored(tree):
                return EMPTY
            return _pin(tree) if _may_pin() and _holds_the_files(tree) else UNPINNED
        if row is not None and _may_pin():  # another process may be writing it right now
            return _pin(tree)
        return VERIFIED if row is not None and found == (row.marker, tree.label) else UNADOPTED
    except Exception as exc:  # noqa: BLE001 - whatever a storage backend raises
        logger.warning("cdn: the %s storage could not be read: %s", tree.label, type(exc).__name__)
        return UNREADABLE


def state(storage) -> str:
    """The state of a whole storage: the worst of its trees."""
    key = key_of(storage)
    found = {tree_state(tree) for tree in trees() if tree.key == key}
    for bad in (UNREADABLE, MISMATCH, UNADOPTED, UNPINNED):
        if bad in found:
            return bad
    return VERIFIED if VERIFIED in found else EMPTY


def states() -> dict:
    """The state of every tree, by label."""
    return {tree.label: tree_state(tree) for tree in trees()}


def mark_mounted_trees() -> dict:
    """:func:`states` by tree, for an operator who states that all trees are mounted
    in this process (``cdn_probe_storage --all-trees-mounted``). A tree under
    MEDIA_ROOT that is :data:`EMPTY` by its rows and holds files all the same is
    marked: no row says that it is in use where a rendering was interrupted. So is one
    without files that the claims may move a video to.

    Nothing else marks a tree for its files: a directory that is only this
    process's own may hold some too. Not marked while another tree is not the
    served one; :class:`NotMounted` when none of the sampled files of a tree is here.
    """
    found = {tree: tree_state(tree) for tree in trees()}
    for tree, value in found.items():
        if value not in (UNPINNED, UNADOPTED, MISMATCH):
            continue
        present, looked_for = sampled(tree)
        if looked_for and not present:
            raise NotMounted(f"{tree.label}: 0 of {looked_for} sampled files are here ({value})")
    if not _may_pin() or any(found[tree] not in GOOD for tree in found if tree.key == MEDIA):
        return found
    waiting = _video_trees() if _videos_to_move() else []
    for tree in found:
        awaited = tree in waiting
        if found[tree] != EMPTY or (tree.key != MEDIA and not awaited):
            continue
        try:
            if awaited or _has_files(tree):
                found[tree] = _pin(tree)
        except Exception as exc:  # noqa: BLE001 - whatever a storage backend raises
            logger.warning("cdn: the %s storage could not be marked: %s", tree.label, type(exc).__name__)
            found[tree] = UNREADABLE
    return found


def adopt(storage, *, serving_volume: bool = False) -> None:
    """Make this storage the served one, replacing what was recorded.

    For an operator, after files were moved without their marker, or where the
    marker is another database's. Raises :class:`NotAdopted` when a tree does not
    hold the files its rows name, unless the operator states that it is the
    volume the files are served from (``serving_volume``): a file that is missing
    there is then gone. A marker that is in place is kept, so the other databases
    that know it are not affected.
    """
    from django.db import transaction

    from .models import StorageIdentity

    key = key_of(storage)
    mine = [tree for tree in trees() if tree.key == key]
    if all(tree_state(tree) in GOOD for tree in mine):
        return
    found = {tree: _read(tree) for tree in mine}
    for tree, marker in found.items():
        if marker and marker[1] and marker[1] != tree.label:
            raise NotAdopted(
                f"{tree.label}: the marker here was written for {marker[1]}; another volume is mounted"
            )
    ids = {marker[0] for marker in found.values() if marker and marker[0]}
    if len(ids) > 1:
        raise NotAdopted(
            f"{key}: its trees carry the markers of different storages; remove "
            f"{MARKER_NAME} from the tree that does not belong here"
        )
    used = [tree for tree in mine if found[tree] or _recorded(tree) or not nothing_stored(tree)]
    if not serving_volume:
        for tree in used:
            if not nothing_stored(tree) and not _holds_the_files(tree):
                raise NotAdopted(
                    f"{tree.label}: fewer than half of the sampled files are here. If this is "
                    "the volume they are served from and they are lost, state it with "
                    "--assert-serving-volume"
                )
    with transaction.atomic():
        marker = ids.pop() if ids else secrets.token_hex(16)
        StorageIdentity.objects.get_or_create(key=key, defaults={"marker": marker})
        row = StorageIdentity.objects.select_for_update().get(key=key)
        row.marker = marker
        row.trees = [tree.prefix for tree in used]
        row.save()
        for tree in used:
            if found[tree] != (marker, tree.label):
                _write(tree, marker)
    logger.info("cdn: the %s storage was adopted as the one files are served from", key)


def _videos_to_move() -> bool:
    from .models import Video

    return Video.objects.filter(claim_visibility__isnull=False).exists()


def _identity(key: str):
    from .models import StorageIdentity

    return StorageIdentity.objects.filter(key=key).first()


def _may_pin() -> bool:
    from django.db import transaction

    return not transaction.get_connection().in_atomic_block


def _read(tree: Tree):
    """``(id, label)`` of the marker, ``("", "")`` for a file that is none, None
    without one."""
    if not tree.storage.exists(tree.marker_name):
        return None
    with tree.storage.open(tree.marker_name, "rb") as handle:
        match = _ID.fullmatch(handle.read(512).decode("utf-8", "replace").strip())
    return match.groups() if match else ("", "")


def _pin(tree: Tree) -> str:
    """Write the marker of a tree and record it; the state afterwards.

    The id is committed before a file carries it, so an interruption leaves
    nothing this database does not know. Processes wait for each other on the
    row.
    """
    from django.db import transaction

    from .models import StorageIdentity

    if _identity(tree.key) is None:
        marked = any(_read(other) is not None for other in trees() if other.key == tree.key)
        if marked and _identity(tree.key) is None:  # asked again: the id comes before the file
            return UNADOPTED
        StorageIdentity.objects.get_or_create(
            key=tree.key, defaults={"marker": secrets.token_hex(16)}
        )
    with transaction.atomic():
        row = StorageIdentity.objects.select_for_update().get(key=tree.key)
        found = _read(tree)
        if found is None:
            _write(tree, row.marker)
        elif found != (row.marker, tree.label):
            return UNADOPTED
        if tree.prefix not in row.trees:
            row.trees = [*row.trees, tree.prefix]
            row.save(update_fields=["trees"])
    logger.info("cdn: the %s storage is marked as the one files are served from", tree.label)
    return VERIFIED


def _write(tree: Tree, marker: str) -> None:
    from django.core.files.base import ContentFile

    if tree.storage.exists(tree.marker_name):
        tree.storage.delete(tree.marker_name)
    tree.storage.save(tree.marker_name, ContentFile(f"{marker} {tree.label}".encode()))
    if _read(tree) != (marker, tree.label):
        raise OSError("the marker was not stored")


def _outside_private(rows):
    """``rows`` whose original is not in the private or protected tree: those
    are in the storage under ``MEDIA_ROOT`` whatever the default storage is."""
    from .protected import private_prefix, protected_prefix

    for prefix in filter(None, (private_prefix(), protected_prefix())):
        rows = rows.exclude(original__startswith=prefix)
    return rows


def _rows_in(tree: Tree):
    """Per model, the rows whose original is in ``tree``."""
    from .erasure import media_models

    nested = [p for p in _prefixes(tree.key) if p != tree.prefix and p.startswith(tree.prefix)]
    for model in media_models():
        storage = model._meta.get_field("original").storage
        if key_of(holder(storage, tree.prefix)) != tree.key:
            continue
        rows = model.objects.exclude(original="").filter(original__startswith=tree.prefix)
        if tree.key != MEDIA and isinstance(storage, VideoStorage):
            rows = _outside_private(rows)
        for prefix in nested:
            rows = rows.exclude(original__startswith=prefix)
        yield rows


def _rendered_in(tree: Tree):
    """Rows with files derived into ``tree`` from an original elsewhere, and
    what names their directory: public renditions, a poster, clean copies. The
    same facts as :func:`_expected` reads off one row."""
    from django.db.models import TextField
    from django.db.models.functions import Cast

    from .models import Image, Video
    from .protected import protected_prefix
    from .renditions import image_public_dir, video_dir

    if tree.key != MEDIA:
        return
    if tree.prefix == protected_prefix():
        # As text: a lookup into a JSON list is not portable.
        marked = Image.objects.annotate(_variants=Cast("variants_meta", TextField()))
        yield marked.filter(_variants__contains='"watermarked"').exclude(
            original__startswith=tree.prefix
        ), clean_dir
    if tree.prefix:
        return
    elsewhere = Image.objects.none()
    for prefix in _prefixes(MEDIA):
        if prefix:
            elsewhere = elsewhere | Image.objects.filter(original__startswith=prefix).exclude(
                is_processed=False, variants_meta=[]
            )
    yield elsewhere, image_public_dir
    videos = Video._meta.get_field("original").storage
    if key_of(videos) != MEDIA and has_paths(videos):
        yield _outside_private(Video.objects.filter(has_poster=True)), lambda row: video_dir(
            row.file_hash
        )


def clean_dir(image) -> str:
    """Where the clean copies of a marked image are, relative to MEDIA_ROOT."""
    from .protected import CLEAN_DIR, protected_rel_dir

    return f"{protected_rel_dir(image)}/{CLEAN_DIR}"


def _sample(tree: Tree) -> list[str]:
    """Paths that are in ``tree`` if it is the served one: originals, and derived
    directories where it has no original. Rows that are being deleted may be
    without files; they count only when there is no other."""
    originals = [(rows, lambda row: row.original.name) for rows in _rows_in(tree)]
    for begun in (True, False):
        for source in (originals, list(_rendered_in(tree))):
            names = [
                path(row) for rows, path in source for order in ("-pk", "pk")
                for row in rows.filter(deleting_since__isnull=begun).order_by(order)[:SAMPLE]
            ]
            if names:
                return list(dict.fromkeys(names))
    return []


def sampled(tree: Tree) -> tuple[int, int]:
    """``(present here, looked for)`` of a sample of what rows have in ``tree``."""
    names = _sample(tree)
    return sum(1 for name in names if tree.storage.exists(name)), len(names)


def _holds_the_files(tree: Tree) -> bool:
    present, looked_for = sampled(tree)
    return present > 0 and present * 2 >= looked_for


def _has_files(tree: Tree) -> bool:
    """Whether there is a file in the directory of ``tree``, up to the first one.
    Not looked at: the trees inside it, what starts with a dot at its root (no
    media path does), and ``lost+found``. A link, and a directory that cannot be
    listed, count as files."""
    import os

    root = tree.storage.path(tree.prefix)
    nested = {
        os.path.normpath(tree.storage.path(p)) for p in _prefixes(tree.key)
        if p != tree.prefix and p.startswith(tree.prefix)
    }
    waiting = [root]
    while waiting:
        directory = waiting.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if directory == root and (entry.name.startswith(".") or entry.name == "lost+found"):
                        continue
                    if os.path.normpath(entry.path) in nested:
                        continue
                    if not entry.is_dir(follow_symlinks=False):
                        return True
                    waiting.append(entry.path)
        except FileNotFoundError:
            continue
        except PermissionError:
            if directory == root:
                raise
            return True
    return False


def nothing_stored(tree: Tree) -> bool:
    """Whether no row has a file in this tree."""
    return not any(rows.exists() for rows in _rows_in(tree)) and not any(
        rows.exists() for rows, _directory in _rendered_in(tree)
    )


# -- before a deletion -----------------------------------------------------


def _expected(row) -> dict:
    """The trees ``row`` has files in as far as it records: its original, its
    renditions, its clean copies. With what finds one of them there."""
    from .models import Image, Video
    from .renditions import absolute, image_public_dir, poster_dir
    from .storage import cdn_storage

    storage, name = row.original.storage, row.original.name
    expected = {}
    if name:
        expected[tree_of(storage, name)] = lambda: storage.exists(name)
    directories = []
    if isinstance(row, Image):
        if row.is_processed or row.variants_meta:
            directories.append(image_public_dir(row))
        if any(entry.get("watermarked") for entry in row.variants_meta or []):
            directories.append(clean_dir(row))
    elif isinstance(row, Video) and row.has_poster and has_paths(holder(storage, name)):
        directories.append(poster_dir(row))
    for rel in directories:
        expected.setdefault(tree_of(cdn_storage, rel), lambda rel=rel: _is_dir(absolute(rel)))
    return expected


def _possible(row, expected) -> list[Tree]:
    """Trees where nothing is recorded for ``row`` and a deletion looks all the
    same, when they are known to be in use: their marker is recorded or there,
    or another original is in them."""
    from .renditions import derived_dirs
    from .storage import cdn_storage

    if not row.original.name or not has_paths(holder(row.original.storage, row.original.name)):
        return []  # without paths no rendition was ever rendered
    found = {tree_of(cdn_storage, rel) for rel in derived_dirs(row)} - set(expected)
    return [
        tree for tree in found
        if _recorded(tree) or _marked(tree) or any(rows.exists() for rows in _rows_in(tree))
    ]


def _recorded(tree: Tree) -> bool:
    row = _identity(tree.key)
    return row is not None and tree.prefix in row.trees


def _marked(tree: Tree) -> bool:
    try:
        return _read(tree) is not None
    except Exception:  # noqa: BLE001 - whatever a storage backend raises
        return True  # tree_state says what is wrong


def unverified(row) -> str:
    """Why the files of ``row`` cannot be confirmed gone from here; ``""`` when
    they can. Ask before anything is deleted.

    A tree the row has files in must be verified, or hold one of them while no
    marker was written. :data:`EMPTY` passes only where the row has none. Between two
    directories (a video that is moved) both trees must be verified.
    """
    expected, moved = _expected(row), _moved_between(row)
    for tree in dict.fromkeys((*expected, *_possible(row, expected), *moved)):
        found = tree_state(tree)
        if found == VERIFIED or (found == EMPTY and tree not in expected and tree not in moved):
            continue
        if tree in moved:
            return f"{tree.label} storage: {found}"
        try:
            if found in (UNPINNED, EMPTY) and tree in expected and expected[tree]():
                continue
        except Exception:  # noqa: BLE001 - whatever a storage backend raises
            found = UNREADABLE
        return f"{tree.label} storage: {found}"
    return ""


def _moved_between(row) -> set:
    """The trees of both files of a video whose move is not finished."""
    import os

    from .models import Video

    name, old = row.original.name or "", row.old_name or ""
    if not isinstance(row, Video) or not old or not name or os.path.dirname(old) == os.path.dirname(name):
        return set()
    return {tree_of(row.original.storage, path) for path in (old, name)}


def unproven(places) -> str:
    """The first tree of ``places``, pairs of a storage and a name in it, that is not
    :data:`VERIFIED` here, with its state; ``""`` when all are. Stricter than
    :func:`unverified`: that no row has a file there proves nothing about this process."""
    for tree in dict.fromkeys(tree_of(storage, name) for storage, name in places):
        found = tree_state(tree)
        if found != VERIFIED:
            return f"{tree.label} storage: {found}"
    return ""


def only_record_of_files(row, siblings) -> bool:
    """Whether ``row`` has files in a tree where none of ``siblings``, rows over
    the same bytes, records any: with it goes the only sign of them."""
    left = set(_expected(row))
    for other in siblings:
        left -= set(_expected(other))
    return bool(left)


def before_deletion(row) -> None:
    """Write a marker that is missing. The deletion asks inside a transaction,
    where none is written."""
    if not _may_pin():
        return
    expected = _expected(row)
    for tree in (*expected, *_possible(row, expected)):
        if not _recorded(tree):
            tree_state(tree)


def before_deriving(*directories: str, storage=None) -> None:
    """Mark the trees of these directories (of ``storage``, else relative to MEDIA_ROOT)
    before files are written there. The row records them only afterwards, so an interruption
    would leave files in a tree that nothing says is in use. Never raises."""
    from .storage import cdn_storage

    if not _may_pin():
        return
    try:
        for tree in {tree_of(storage or cdn_storage, rel) for rel in directories}:
            if not _recorded(tree) and tree_state(tree) == EMPTY:
                _pin(tree)
    except Exception as exc:  # noqa: BLE001 - whatever a storage backend raises
        logger.warning("cdn: a storage tree could not be marked: %s", type(exc).__name__)


def _video_trees() -> list[Tree]:
    """The trees the claims move videos between, and the one of their posters."""
    from .storage import cdn_storage, video_storage
    from .video_place import PRIVATE, PUBLIC, tree_dir

    public, private = tree_dir("x", PUBLIC), tree_dir("x", PRIVATE)
    return list(dict.fromkeys([
        tree_of(cdn_storage, public), tree_of(cdn_storage, private), tree_of(video_storage, public),
    ]))


def mark_video_trees() -> None:
    """Mark, after a video was uploaded over HTTP, the trees it may be moved to later: the
    process that takes the uploads says which storage is the served one. Never raises."""
    from django.db import transaction

    def mark() -> None:
        try:
            wanted = _video_trees()
            key = ("videos", *((tree.label, str(getattr(tree.storage, "location", ""))) for tree in wanted))
            now = time.monotonic()
            if key in _settled or now - _tried.get(key, -TRY_AGAIN_AFTER) < TRY_AGAIN_AFTER:
                return
            _tried[key] = now
            for tree in wanted:
                if not _recorded(tree) and tree_state(tree) == EMPTY:
                    _pin(tree)
            if all(map(_recorded, wanted)):
                _settled.add(key)
        except Exception as exc:  # noqa: BLE001 - an upload does not fail over this
            logger.warning("cdn: a storage tree could not be marked: %s", type(exc).__name__)

    transaction.on_commit(mark, robust=True)


def _is_dir(path: str) -> bool:
    import os

    return os.path.isdir(path)


def report_held(row, why: str) -> None:
    """One ERROR per held object. It names the row and no path."""
    key, now = (type(row).__name__, row.pk), time.monotonic()
    last = _reported.get(key)
    if last is not None and now - last < REPORT_AGAIN_AFTER:
        return
    if len(_reported) > 10_000:
        _reported.clear()
    _reported[key] = now
    logger.error(
        "cdn: %s %s is not deleted, reason=storage_not_verified (%s): this process does not "
        "see the storage the files are served from. The row is kept; cdn_collect_released "
        "finishes it in a process that does. See manage.py cdn_probe_storage.",
        *key, why,
    )


def report_not_moved(row, why: str) -> None:
    """One ERROR per video whose move is held, as :func:`report_held`."""
    key, now = ("move", row.pk), time.monotonic()
    last = _reported.get(key)
    if last is not None and now - last < REPORT_AGAIN_AFTER:
        return
    if len(_reported) > 10_000:
        _reported.clear()
    _reported[key] = now
    state = why.rpartition(": ")[2]
    remedy = {EMPTY: _FIRST, **REMEDY}.get(state, "look at the file under its stored name.")
    logger.error(
        "cdn: the move of video %s is held (%s). Its file stays where it is and nothing was "
        "deleted. What to do: %s See manage.py cdn_probe_storage; retry_unprocessed finishes "
        "the move in a process that sees every storage of the videos, for seven days after the "
        "claim; then a new claim is needed.",
        row.pk, why, remedy,
    )


#: What to do about a bad state.
_FIRST = ("no process has marked this storage yet: upload a video over HTTP, or run "
          "cdn_probe_storage --all-trees-mounted where all of them are mounted.")
_MOUNT = "give it the volume of the process that stores uploads."
REMEDY = {
    MISMATCH: _MOUNT,
    UNREADABLE: _MOUNT,
    UNPINNED: "give it the volume of the process that stores uploads; if this is it and "
              "most files are lost, see cdn_probe_storage --assert-serving-volume.",
    UNADOPTED: "the volume carries the marker of another database; if it is the right "
               "one, accept it with cdn_probe_storage --adopt.",
}


# -- when a process starts, and after an upload ------------------------------


def report_states(where: str) -> dict:
    """:func:`states`, and an ERROR for each tree that cannot be trusted.
    Never raises: a process that cannot delete can still do its other work."""
    found = {}
    try:
        found = states()
        for label, value in found.items():
            if value in GOOD:
                continue
            logger.error(
                "cdn: %s does not see the %s storage the files are served from (%s, "
                "reason=storage_not_verified). It goes on without deleting files; %s",
                where, label, value, REMEDY[value],
            )
    except Exception as exc:  # noqa: BLE001 - no table yet, no database
        logger.warning("cdn: the media storage was not checked: %s", type(exc).__name__)
    return found


def on_worker_ready(sender=None, **kwargs) -> None:
    """Celery's ``worker_ready``."""
    report_states("a celery worker")


def after_upload(sender, instance, created, **kwargs) -> None:
    """``post_save`` of the media models: the marker appears with the uploads."""
    from django.db import transaction

    if not created or not instance.original or not instance.original.name:
        return
    storage = instance.original.storage
    try:
        tree = tree_of(storage, instance.original.name)
        key = (tree.label, str(getattr(storage, "location", "")))
    except Exception:  # noqa: BLE001 - an upload does not fail over this
        return
    now = time.monotonic()
    if key in _settled or now - _tried.get(key, -TRY_AGAIN_AFTER) < TRY_AGAIN_AFTER:
        return

    def settle() -> None:
        _tried[key] = time.monotonic()
        found = report_states("a process that stores uploads")
        if found.get(tree.label) in (VERIFIED, MISMATCH, UNADOPTED):
            _settled.add(key)

    transaction.on_commit(settle, robust=True)


__all__ = [
    "DEFAULT",
    "EMPTY",
    "GOOD",
    "MARKER_NAME",
    "MEDIA",
    "MISMATCH",
    "NotAdopted",
    "NotMounted",
    "REMEDY",
    "Tree",
    "UNADOPTED",
    "UNPINNED",
    "UNREADABLE",
    "VERIFIED",
    "adopt",
    "after_upload",
    "before_deletion",
    "before_deriving",
    "mark_mounted_trees",
    "mark_video_trees",
    "nothing_stored",
    "only_record_of_files",
    "report_held",
    "report_not_moved",
    "report_states",
    "sampled",
    "state",
    "states",
    "storages",
    "tree_of",
    "tree_state",
    "trees",
    "unproven",
    "unverified",
]
