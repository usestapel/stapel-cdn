"""Where the files of a video are: in the public tree or in the private one.

The claims of the holders decide (``services.apply_ref_sync``). A row stored by
this release has ``claim_visibility``, what each claim on it means for the place;
a row without one, stored earlier, stays where it is.

* A new video is private, or where ``VIDEO_BEFORE_CLAIM`` says.
* A claim of a service in ``PRIVATE_CLAIM_SERVICES`` keeps it private, one of
  ``NEUTRAL_CLAIM_SERVICES`` says nothing, any other publishes it for as long as
  it lasts. ``private`` in the claim goes before the lists.
* A person's row is published by that person's own claim alone
  (``claims.is_proven``). Any other public claim is shown from the copy
  (:func:`ensure_copy`): a row that this library made and marked
  (``public_copy_since``), whose file is a link of a person's file under a name of
  ours. It is public while a public claim is on it and is deleted with its last claim.
* Any other row without an uploader is a file of the host, or what the deletion of a
  user row left. It is never moved, renamed or deleted here. Where it is public it
  serves the public claims on it, and no copy is made.

:func:`settle` moves the files, in three transactions, so that whatever stops it
the row points at a file and names the other one in ``old_name``: the new name is
recorded, the file is linked there and the row follows, the old name goes. Any
later call goes on from there; :func:`settle_waiting` makes them.

Where this host can clean a file, one stored with its metadata is not brought into the
public tree: it is cleaned first, outside the lock (:func:`_clean`, :func:`_copy_waiting`).
"""
from __future__ import annotations

import logging
import os
from datetime import timedelta

from .conf import cdn_settings

logger = logging.getLogger(__name__)

PUBLIC, PRIVATE, HELD = "public", "private", "held"
FIELDS = ("claim_visibility", "private_claimed_at")
#: How far back :func:`settle_waiting` looks for a row that is in the wrong tree.
WAITING_DAYS = 7


def governed(row) -> bool:
    """Whether the claims decide about ``row``: a video stored by this release."""
    return getattr(row, "claim_visibility", None) is not None


def before_claim() -> str:
    """``"public"`` only when said exactly."""
    said = str(cdn_settings.VIDEO_BEFORE_CLAIM or "").strip().lower()
    return PUBLIC if said == PUBLIC else PRIVATE


def tree_dir(file_hash: str, place: str) -> str:
    """The directory of a video in one tree. The same for both where
    ``PRIVATE_MEDIA_PREFIX`` is empty: such a host has no private tree."""
    from .protected import private_prefix
    from .renditions import video_dir

    return f"{private_prefix() if place == PRIVATE else ''}{video_dir(file_hash)}"


def place_of(row) -> str:
    from .protected import is_private_name

    return PRIVATE if is_private_name(row.original.name or "") else PUBLIC


def urls_expire_at(row):
    """When a signed link made now stops working; None where links last."""
    from django.utils import timezone

    from .protected import private_urls_mode, ttl_seconds

    if place_of(row) == PUBLIC or private_urls_mode() == "public":
        return None
    try:
        return timezone.now() + timedelta(seconds=ttl_seconds(row.original.name))
    except ValueError:  # checks.W032
        return None


def _services(key: str) -> set:
    return {str(name) for name in getattr(cdn_settings, key) or ()}


def _meaning(key: str) -> str:
    """What the service of a claim key means where the claim itself says nothing."""
    service = key.split("/", 1)[0]
    if service in _services("PRIVATE_CLAIM_SERVICES"):
        return PRIVATE
    return HELD if service in _services("NEUTRAL_CLAIM_SERVICES") else PUBLIC


def is_copy(row) -> bool:
    """A row :func:`ensure_copy` made, or an erased account left for its holders. By its
    mark alone: a host has rows without an uploader too, under any name."""
    return getattr(row, "public_copy_since", None) is not None


def is_movable(row) -> bool:
    """Whether the claims move the files of ``row``: not those of a host."""
    return governed(row) and (row.uploaded_by_id is not None or is_copy(row))


def mark_copy(row) -> list:
    """Make ``row``, which has no uploader any more, the copy (the caller saves); the
    changed fields. None for a row stored earlier: that one stays where it is."""
    from django.utils import timezone

    if not governed(row):
        return []
    row.public_copy_since = timezone.now()
    return ["public_copy_since"]


def shows(row, key: str) -> bool:
    """Whether the public claim ``key`` on ``row`` is shown from ``row`` itself: a
    person's, by their own claim, and a host's file that is public."""
    from .claims import is_proven

    if key not in (row.refs or ()) or is_copy(row):
        return False
    return is_proven(row, key) if row.uploaded_by_id is not None else place_of(row) == PUBLIC


def _means(row, key: str) -> str:
    # Nothing is recorded for a claim a process of the previous release took.
    return (row.claim_visibility or {}).get(key) or _meaning(key)


def wanted(row) -> str:
    """The place the claims on ``row`` ask for."""
    from .claims import is_proven

    if not is_movable(row):
        return place_of(row)
    nobodys = is_copy(row)
    means = {
        _means(row, key) for key in row.refs or ()
        if nobodys or is_proven(row, key) or _means(row, key) != PUBLIC
    }
    if PUBLIC in means:
        return PUBLIC
    if PRIVATE in means or nobodys or row.private_claimed_at is not None:
        return PRIVATE
    return before_claim()


def record(row, keys, like=()) -> list:
    """Say in memory what claims put on ``row`` mean: what a row of ``like`` says of
    them, else what their service means. The changed fields."""
    from django.utils import timezone

    if not governed(row):
        return []
    # Before a claim that kept it private is forgotten with its release. One that
    # is only being recorded waits for decide(): it may say otherwise.
    if PRIVATE in row.claim_visibility.values() and row.private_claimed_at is None:
        row.private_claimed_at = timezone.now()
    said = {k: v for k, v in row.claim_visibility.items() if k in (row.refs or ())}
    for key in keys:
        said.setdefault(key, _said_by(like, key))
    row.claim_visibility = said
    return list(FIELDS)


def _said_by(rows, key: str) -> str:
    return next(
        (r.claim_visibility[key] for r in rows if key in (r.claim_visibility or {})), None,
    ) or _meaning(key)


def decide(group, key: str, private: bool | None) -> bool:
    """Record what the claim ``key``, just put on the locked ``group``, means. False
    when it asked for a public video and there is none to show before the commit."""
    from django.db import transaction
    from django.utils import timezone

    holders = [r for r in group if r.deleting_since is None and key in (r.refs or ())]
    asked = PRIVATE if private else PUBLIC
    if private is None:
        asked = _said_by(holders, key)
        asked = _meaning(key) if asked == HELD else asked
    unproven = asked == PUBLIC and not any(shows(r, key) for r in holders)
    refused = unproven and withheld(group, key)
    for row in filter(governed, holders):
        now = HELD if refused else asked
        stamp = now == PRIVATE and row.private_claimed_at is None
        if stamp or row.claim_visibility.get(key) != now:
            row.claim_visibility = {**row.claim_visibility, key: now}
            if stamp:
                row.private_claimed_at = timezone.now()
            row.save(update_fields=[*FIELDS, "updated_at"])
        settle_later(row)
    if refused or not unproven:
        return not refused and not (asked == PUBLIC and any(map(_waits, holders)))
    if ensure_copy(group, key):
        return True
    pk = holders[0].pk if holders else None
    transaction.on_commit(lambda: _attempt(_copy_waiting, pk))
    # A row stored earlier is public where it is.
    return any(place_of(r) == PUBLIC for r in holders if not governed(r))


def is_moving(group, key: str) -> bool:
    """Whether a row of ``group`` that shows the public claim ``key`` is still to be moved."""
    return any(
        governed(r) and key in (r.refs or ()) and _means(r, key) == PUBLIC and not _is_settled(r)
        for r in group
    )


def is_shown(file_hash: str, key: str) -> bool:
    """Whether the public claim ``key`` has its public video now."""
    from .claims import is_proven
    from .models import Video

    return any(
        place_of(r) == PUBLIC and _means(r, key) == PUBLIC
        and (is_proven(r, key) or r.uploaded_by_id is None or not governed(r))
        for r in Video.objects.filter(file_hash=file_hash, deleting_since__isnull=True)
        if key in (r.refs or ())
    )


def strict() -> bool:
    """``VIDEO_PUBLISH_UNPROVEN`` is ``"withhold"``; ``checks.E029`` names a value that
    is neither of the two."""
    return str(cdn_settings.VIDEO_PUBLISH_UNPROVEN or "").strip().lower() != "copy"


def publish_unproven_is_valid() -> bool:
    said = str(cdn_settings.VIDEO_PUBLISH_UNPROVEN or "").strip().lower()
    return said in ("copy", "withhold")


def withheld(group, key: str) -> bool:
    """Whether the claim ``key``, without proof, gets no public copy: in the strict mode, of bytes
    that have had a private claim."""
    return strict() and _was_private(group, key)


def _was_private(group, besides: str) -> bool:
    return any(
        r.private_claimed_at is not None
        or any(_means(r, key) == PRIVATE for key in r.refs or () if key != besides) for r in group
    )


def ensure_copy(group, key: str, clean=None) -> bool:
    """Have the locked ``group`` show the public claim ``key``, which nobody proved,
    from the copy. False when there is none to show after this call.
    ``clean``: the cleaned file of a group in which no stored file is clean."""
    from django.utils import timezone

    from .claims import hold_for, ownerless
    from .erasure import _free_service_slot, forget_name
    from .models import Video

    if withheld(group, key):
        return False
    # Also a claim in the name of an uploader whose user row was deleted before it was shown.
    held = {key: False, **ownerless(group)}
    row = next((r for r in group if is_copy(r) and r.deleting_since is None), None)
    if row is not None:
        hold_for(row, held, group)  # claims.spread passes over an erased one
        settle_later(row)
        return not _waits(row)
    if not _free_service_slot(group):
        return False
    usable = [r for r in group if r.deleting_since is None and r.original]
    source = next((r for r in usable if r.location_stripped_at), None)
    if source is None:
        source = usable[0] if usable and (clean or _as_stored()) else None
    if source is None:
        return False
    technical = {name: getattr(source, name) for name in _TECHNICAL}
    if source.location_stripped_at is None and clean:
        technical.update(original_size=clean.size, location_stripped_at=timezone.now())
    else:
        clean = None
    row = Video(
        **technical, original=clean or source.original.name, refs=list(held), unreferenced_since=None,
        declared_claims={k: said for k, said in held.items() if said is not None} or None,
        claim_visibility={k: _said_by(group, k) for k in held}, public_copy_since=timezone.now(),
    )
    row.save()
    forget_name(row)
    row.save(update_fields=["original_filename", "old_name", "updated_at"])
    group.append(row)
    if _was_private(group, key):
        logger.info("cdn: a public copy of video/%s is made for %s", row.file_hash, key)
    settle_later(row)
    return True


#: What a copy takes from the row it is made from: nothing of its uploader.
_TECHNICAL = (
    "file_hash", "file_extension", "original_size", "original_width", "original_height",
    "duration", "is_processed", "preview_b64", "meta_reason", "has_poster", "location_stripped_at",
)


def _as_stored() -> bool:
    """Whether a file with its metadata may be shown: this host has nothing to clean
    it with, and accepts that."""
    from . import video_clean

    return not video_clean.available() and cdn_settings.VIDEO_REQUIRE_CLEAN is not True


def _waits(row) -> bool:
    """Whether the claims want ``row`` public and its file has to be cleaned before."""
    return (
        governed(row) and row.location_stripped_at is None and wanted(row) == PUBLIC
        and not _is_settled(row) and not _as_stored()
    )


def _clean(row) -> None:
    """Put the clean twin of the stored file of ``row`` in its place, under the same
    name: whatever stops this, there is a whole file. Raises when it cannot be cleaned."""
    from django.db import transaction
    from django.utils import timezone

    from .models import Video
    from .ownership import lock_sibling_group
    from .storage import store_beside
    from .video_clean import clean_upload

    extension = os.path.splitext(row.original.name)[1] or row.file_extension  # of a replaced one
    with row.original.open("rb") as content, clean_upload(content, extension) as clean:
        with transaction.atomic():
            now = next((r for r in lock_sibling_group(Video, row.file_hash) if r.pk == row.pk), None)
            if clean is None or now is None or now.original.name != row.original.name:
                return
            os.replace(store_beside(now.original.storage, now.original.name, clean), now.original.path)
            Video.objects.filter(pk=row.pk).update(
                original_size=clean.size, location_stripped_at=timezone.now(),
            )


def merge(keeper, other) -> None:
    """``keeper`` stands for both rows of one person from now on (in memory)."""
    if not governed(keeper):
        return  # stored earlier: it stays where it is
    theirs = other.claim_visibility
    if theirs is None:  # public so far, for all who hold it
        theirs = {k: PRIVATE if _meaning(k) == PRIVATE else PUBLIC if _meaning(k) == PUBLIC else HELD
                  for k in other.refs or ()}
    said = dict(keeper.claim_visibility)
    for key, means in theirs.items():
        said[key] = min(means, said.get(key, HELD), key=(PUBLIC, PRIVATE, HELD).index)
    keeper.claim_visibility = said
    keeper.private_claimed_at = keeper.private_claimed_at or other.private_claimed_at


def settle_later(row) -> None:
    """:func:`settle` after the commit. A failure is logged: the row says what is
    left to do."""
    from django.db import transaction

    if not governed(row):
        return
    pk = row.pk
    transaction.on_commit(lambda: _attempt(settle, pk))


def _attempt(step, pk) -> bool:
    """``step(pk)``; what stops it is logged and must not stop the caller."""
    from .gdpr import StorageNotVerified
    from .video_clean import VideoToolBusy, VideoToolMissing, VideoUnreadable

    try:
        return bool(step(pk))
    except StorageNotVerified:
        pass  # reported
    except (VideoToolBusy, VideoToolMissing, VideoUnreadable) as exc:
        logger.warning("cdn: video %s is not shown, it could not be cleaned (%s); retry_unprocessed goes on", pk, exc)
    except Exception:  # noqa: BLE001
        logger.exception("cdn: video %s is not in its place yet; retry_unprocessed goes on", pk)
    return False


def settle(pk) -> bool:
    """Bring the files of one video where its claims want them; True when they
    are there and nothing is left of a move. Not inside a transaction."""
    from django.db import transaction

    from .erasure import make_nameless
    from .gdpr import StorageNotVerified
    from .models import Video
    from .ownership import lock_sibling_group
    from .storage_identity import before_deletion

    row = Video.objects.filter(pk=pk).first()
    if row is None or not row.original:
        return False
    if is_copy(row) and not make_nameless(row):
        return False
    if _is_settled(row) and not Video.objects.filter(pk=pk, old_name__isnull=False).exists():
        return True  # as after most claims
    before_deletion(row)  # a marker that is missing, which no transaction writes
    if not _is_settled(row):
        try:
            _require_storages(row, wanted(row))
        except StorageNotVerified:
            return False  # reported; a process that sees them goes on
    row = Video.objects.filter(pk=pk).first()  # make_nameless renamed the file
    if row is not None and _waits(row):
        _clean(row)
    for step in (_name_target, _move, _drop_old):
        with transaction.atomic():
            row = Video.objects.filter(pk=pk).first()
            if row is None:
                return False
            group = lock_sibling_group(Video, row.file_hash)
            row = next((r for r in group if r.pk == pk), None)
            if row is None or row.deleting_since is not None or not governed(row) or not row.original:
                return False
            if row.old_name and row.old_name == row.original.name:
                return False  # erasure.make_nameless comes first
            try:
                step(row, group)
            except StorageNotVerified:
                return False  # reported; a process that sees the storage goes on
    return _is_settled(row)


def _require_storages(row, place=None) -> None:
    """Raise unless this process sees the storages the files of ``row`` are in and, for a
    move to ``place``, the ones they go to: by their markers. None is written for it."""
    from .gdpr import StorageNotVerified
    from .storage import cdn_storage, video_storage
    from .storage_identity import report_not_moved, unproven, unverified

    why = unverified(row)
    if not why and place is not None:
        name = f"{tree_dir(row.file_hash, place)}/{os.path.basename(row.original.name)}"
        why = unproven([(video_storage, name), *([(cdn_storage, name)] if row.has_poster else [])])
    if why:
        report_not_moved(row, why)
        raise StorageNotVerified(f"video {row.pk} was not moved: storage_not_verified ({why})")


def require_whole(row, going: int) -> None:
    """Raise unless the file ``row`` names is there, read back from the storage that serves
    it, with the size of the row; or, where a host replaced it, no smaller than ``going``,
    the size of the file that is about to be deleted. Ask right before the deletion."""
    from .gdpr import StorageNotVerified
    from .storage import is_there
    from .storage_identity import report_not_moved

    storage, name = row.original.storage, row.original.name
    try:
        size = storage.size(name) if name and is_there(storage, name) else 0
    except Exception as exc:  # noqa: BLE001 - whatever a storage backend raises
        size, why = 0, f"its file could not be read: {type(exc).__name__}"
    else:
        why = "its file is not whole under its name"
    if not size or (size != row.original_size and size < going):
        report_not_moved(row, why)
        raise StorageNotVerified(f"nothing of video {row.pk} was deleted: {why}")


def require_proven_whole(rows, going: int) -> None:
    """:func:`require_whole` for each of the ``rows`` that stay, in a storage this process
    can prove."""
    from .gdpr import StorageNotVerified
    from .storage_identity import report_not_moved, unproven

    for row in rows:
        if row.deleting_since is not None or not row.original:
            continue
        why = unproven([(row.original.storage, row.original.name)])
        if why:
            report_not_moved(row, why)
            raise StorageNotVerified(f"nothing of video {row.pk} was deleted: {why}")
        require_whole(row, going)


def _is_settled(row) -> bool:
    from .protected import private_prefix

    return not private_prefix() or place_of(row) == wanted(row)


def _name_target(row, group) -> None:
    """Record where the file is about to go, before anything is there."""
    from .erasure import _unlink_old_name
    from .stripping import names_in_use

    if _is_settled(row) or _waits(row):
        return
    _require_storages(row, wanted(row))
    _unlink_old_name(row)
    from . import bounds
    from .models import Video

    directory = tree_dir(row.file_hash, wanted(row))
    base = os.path.basename(row.original.name)
    target = bounds.fit_stored_name(f"{directory}/", base, Video, "original")
    if names_in_use(row.original.storage, [target], besides=[row]):
        # Another upload of these bytes, not always cleaned like this one.
        target = bounds.fit_stored_name(f"{directory}/", f"{row.pk}-{base}", Video, "original")
    Video.objects.filter(pk=row.pk).update(old_name=target)


def _move(row, group) -> None:
    from django.utils import timezone

    from .erasure import _copy
    from .models import Video
    from .renditions import POSTER_FILENAME, absolute, poster_dir
    from .storage import is_there, path_is_there

    target, old = row.old_name, row.original.name
    if _is_settled(row) or _waits(row) or not target:
        return
    home, directory = poster_dir(row), os.path.dirname(target)
    if directory != tree_dir(row.file_hash, wanted(row)):
        return  # the claims changed meanwhile: _drop_old, and the next call
    storage = row.original.storage
    # An error here ends the step: what is not copied would be deleted by the next one.
    if not is_there(storage, old):
        logger.error("cdn: video %s has no original at its stored name; it was not moved", row.pk)
        return
    _copy(storage, old, target)
    changed = {"original": target, "old_name": old, "updated_at": timezone.now()}
    for field in variant_fields():
        name = getattr(row, field).name
        if name and name.startswith(f"{home}/") and is_there(storage, name):
            changed[field] = f"{directory}/{os.path.basename(name)}"
            _copy(storage, name, changed[field])
    poster = os.path.join(absolute(home), POSTER_FILENAME)
    if row.has_poster and path_is_there(poster):
        if not os.path.exists(os.path.join(absolute(directory), POSTER_FILENAME)):
            from .storage import cdn_storage

            _copy(cdn_storage, f"{home}/{POSTER_FILENAME}", f"{directory}/{POSTER_FILENAME}")
    Video.objects.filter(pk=row.pk).update(**changed)


def _drop_old(row, group) -> None:
    from .erasure import _unlink_old_name
    from .models import Video

    if row.old_name:
        _require_storages(row)
        _unlink_old_name(row)
        remove_rowless_trees(row.file_hash, [r for r in group if r.pk != row.pk] + [row], done=row.pk)
        Video.objects.filter(pk=row.pk).update(old_name=None)


def remove_rowless_trees(file_hash: str, rows, *, done=None, goes: bool = False) -> int:
    """Delete what is left in a tree none of ``rows``, the locked rows over the
    bytes, is in, once their files are read back (not for a row that ``goes``).
    ``done``: the row whose ``old_name`` is deleted already."""
    from .renditions import RenditionRemovalFailed, poster_dir
    from .stripping import names_in_use

    used = {poster_dir(r) for r in rows}
    used |= {os.path.dirname(r.old_name) for r in rows if r.old_name and r.pk != done}
    removed = 0
    for directory in {tree_dir(file_hash, PUBLIC), tree_dir(file_hash, PRIVATE)} - used:
        for home, storage in _homes(directory).items():
            names = {
                f"{directory}/{os.path.relpath(os.path.join(root, name), home)}".replace(os.sep, "/")
                for root, _dirs, files in os.walk(home) for name in files
            }
            names -= names_in_use(storage, names)
            if names and not goes:
                require_proven_whole(rows, max(
                    os.lstat(os.path.join(home, name[len(directory) + 1:])).st_size for name in names
                ))
            for name in names:
                try:
                    os.unlink(os.path.join(home, name[len(directory) + 1:]))
                except OSError as exc:
                    raise RenditionRemovalFailed(f"could not remove {name}") from exc
                removed += 1
            for root, _dirs, _files in os.walk(home, topdown=False):
                try:
                    os.rmdir(root)
                except OSError:
                    pass  # a file of a host's own row is in it
    return removed


def _homes(directory: str) -> dict:
    """``{path: storage}`` of a tree of a video on this host's file systems: the poster
    is under ``MEDIA_ROOT``, a public original where the default storage has it."""
    from .renditions import absolute
    from .storage import cdn_storage, video_storage

    homes = {os.path.abspath(absolute(directory)): cdn_storage}
    try:
        homes.setdefault(os.path.abspath(video_storage.path(directory)), video_storage)
    except NotImplementedError:
        pass
    return homes


def variant_fields() -> list:
    from django.db.models import FileField

    from .models import Video

    return [
        f.name for f in Video._meta.get_fields()
        if isinstance(f, FileField) and f.name != "original"
    ]


def forget_failed_upload(file_hash: str) -> None:
    """Delete the files of an upload whose row was not stored."""
    from django.db import transaction

    from .erasure import _unlink
    from .gdpr import StorageNotVerified
    from .models import Video
    from .ownership import lock_sibling_group
    from .storage import video_storage
    from .stripping import names_in_use

    with transaction.atomic():
        rows = lock_sibling_group(Video, file_hash)
        try:
            remove_rowless_trees(file_hash, rows)
        except StorageNotVerified:
            return  # reported; the next move or deletion over these bytes removes them
        # Beside another person's upload: what no row names, but for the poster.
        from .renditions import POSTER_FILENAME

        directory = tree_dir(file_hash, before_claim())
        try:
            names = {f"{directory}/{name}" for name in video_storage.listdir(directory)[1]}
        except Exception:  # noqa: BLE001 - no such directory, or a storage that cannot list
            return
        names.discard(f"{directory}/{POSTER_FILENAME}")
        for name in names - names_in_use(video_storage, names):
            try:
                require_proven_whole(rows, video_storage.size(name))
            except StorageNotVerified:
                return
            _unlink(None, video_storage, name)


def settle_waiting(limit: int = 500) -> int:
    """Finish the moves something stopped, and move what a process of the previous
    release took a claim for; how many rows were brought to their place."""
    from django.db.models import Q
    from django.utils import timezone

    from .marks import delete_if_unreferenced
    from .models import Video

    since = timezone.now() - timedelta(days=WAITING_DAYS)
    rows = Video.objects.filter(
        Q(old_name__isnull=False) | Q(updated_at__gte=since),
        claim_visibility__isnull=False, deleting_since__isnull=True,
    ).order_by("pk")
    moved = 0
    for row in rows.iterator():
        if moved >= limit:
            break
        if is_copy(row) and not row.refs:
            moved += delete_if_unreferenced(Video, row.pk)
            continue
        if not is_copy(row) and _unproven(row):
            _attempt(_copy_waiting, row.pk)
        if row.old_name or not _is_settled(row):
            moved += _attempt(settle, row.pk)
    return moved


def _copy_waiting(pk) -> None:
    """Make the copy an unproven public claim on the row ``pk`` still has to be shown
    from, of a file cleaned here when no row over the bytes has a clean one."""
    from contextlib import nullcontext

    from django.db import transaction

    from .erasure import _unlink
    from .models import Video
    from .ownership import lock_sibling_group
    from .storage import video_storage
    from .stripping import names_in_use
    from .video_clean import clean_upload

    def look(rows):
        row = next((r for r in rows if r.pk == pk), None)
        keys = _unproven(row) if row is not None else []
        for r in rows:
            if r.deleting_since is None:
                keys = [k for k in keys if not shows(r, k) and not (is_copy(r) and k in (r.refs or ()))]
        return row, keys[0] if keys and not withheld(rows, keys[0]) else None

    row = Video.objects.filter(pk=pk).first()
    rows = list(Video.objects.filter(file_hash=row.file_hash, deleting_since__isnull=True)) if row else []
    row, key = look(rows)
    if key is None:
        return
    _require_storages(row, PUBLIC)
    clean = any(r.location_stripped_at for r in rows)
    with nullcontext() if clean else clean_upload(row.original, row.file_extension) as made:
        with transaction.atomic():
            group = lock_sibling_group(Video, row.file_hash)
            row, key = look(group)
            if key is not None:
                if made is not None:
                    made.name = f"media{row.file_extension}"
                    left = f"{tree_dir(row.file_hash, before_claim())}/{made.name}"
                    if not names_in_use(video_storage, [left]):  # a process stopped here
                        _unlink(None, video_storage, left)
                ensure_copy(group, key, made)


def _unproven(row) -> list:
    return [k for k in row.refs or () if _means(row, k) == PUBLIC and not shows(row, k)]
