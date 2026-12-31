"""Files in the media storage that no row accounts for.

Everything else in this library starts from a row, so a directory whose rows are
gone is invisible to it. This module starts from the storage: the directories
``<type>/<hash>`` under ``MEDIA_ROOT``, in their public, protected and private
forms. A directory is a leftover when no media row has its kind and hash, no row
is served from a path inside it, and nothing in it changed for a while (an upload
writes its file before its row is visible).

Inside a directory that does have rows, a file is a stray when no row names it and
it is not called like a rendition. Strays are listed by name and never deleted: a
host may keep files of its own there. A hash directory under a name that is no
media type here is only counted (``foreign``).

"No row" means no row in this database. Another database's files on the same
volume, and files stored after the backup this database was restored from, look
the same, and the marker does not tell them apart. Hence
:func:`require_sole_database` and :func:`refuse_majority`.
"""
from __future__ import annotations

import os
import re
import shutil
import time
from dataclasses import asdict, dataclass, field

#: Hours nothing in a directory may have changed.
MIN_AGE_HOURS = 24
#: How many directories a report names.
SHOWN = 20

_HASH = re.compile(r"[0-9a-f]{64}")
#: What the pipelines call their output (``stapel_cdn.renditions``), any size.
_RENDITION = re.compile(r"(?:clean/)?(?:\d+[wh]?|poster)\.webp")
#: A directory taken out of the way for its deletion (:func:`_delete`).
_ASIDE = re.compile(r"\.([0-9a-f]{64})\.rowless")


@dataclass
class Rowless:
    directories: int = 0
    with_row: int = 0
    files: int = 0
    bytes: int = 0
    recent: int = 0
    foreign: int = 0
    stray_files: int = 0
    stray_bytes: int = 0
    removed: int = 0
    failed: int = 0
    stopped: str = ""
    shown: list = field(default_factory=list)
    strays: list = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)

    @property
    def mostly_rowless(self) -> bool:
        """More than half of all ``<type>/<hash>`` directories have no row,
        those that changed lately included."""
        rowless = self.directories + self.recent
        return rowless > self.with_row


class NotArmed(RuntimeError):
    """The deletion was refused; the message says what the operator has to state."""


def require_sole_database(stated: bool) -> None:
    """Raise :class:`NotArmed` unless the operator stated that no other database
    uses the volume. Nothing here can tell: the marker is the same for a cloned
    database, and the one that wrote it does not learn who else came."""
    if not stated:
        raise NotArmed(
            "files of another database that uses this volume, a clone of this one included, "
            "have no row here either. If this is the only database that uses the volume, "
            "state it with --sole-database"
        )


def refuse_majority(counted: Rowless, *, allowed: bool) -> None:
    """Raise :class:`NotArmed` when most directories have no row."""
    if counted.mostly_rowless and not allowed:
        raise NotArmed(
            f"{counted.directories + counted.recent} directories have no row and "
            f"{counted.with_row} have one. This database may be older than the volume, or "
            "another database may use it. If neither is so, add --allow-majority"
        )


def trees() -> dict:
    """``{directory of hash directories: (model, type or None)}``, relative to
    MEDIA_ROOT."""
    from .models import Audio, File, Image, Video, get_image_type_choices
    from .protected import private_prefix, protected_prefix

    types = {str(value) for value, _label in get_image_type_choices()}
    types |= set(Image.objects.order_by().values_list("type", flat=True).distinct())
    found: dict = {}
    for name in types:
        found[name] = found[f"{protected_prefix()}{name}"] = (Image, name)
    for prefix in {"", private_prefix()}:
        found[f"{prefix}video"] = (Video, None)
        found[f"{prefix}file"] = (File, None)
        found[f"{prefix}audio"] = (Audio, None)
    return found


def scan(
    *, delete=False, limit=None, time_budget=None, min_age_hours=MIN_AGE_HOURS,
    sole_database=False, allow_majority=False,
) -> Rowless:
    """List the leftovers; with ``delete`` remove the directories without a row.

    ``delete`` needs a verified storage, ``sole_database``, and all directories
    counted first (:func:`refuse_majority`): when ``time_budget`` (seconds) ends
    before that, nothing is deleted. ``limit`` counts leftovers.
    """
    from . import storage_identity as identity
    from .gdpr import StorageNotVerified
    from .storage import cdn_storage

    if delete and identity.state(cdn_storage) != identity.VERIFIED:
        raise StorageNotVerified(
            "storage_not_verified: this process does not see the storage the files are served "
            "from; nothing was deleted"
        )
    clock = time.monotonic()
    if delete:
        require_sole_database(sole_database)
        counted = _pass(clock, False, None, time_budget, min_age_hours)
        if counted.stopped:
            return counted
        refuse_majority(counted, allowed=allow_majority)
    return _pass(clock, delete, limit, time_budget, min_age_hours)


def _pass(clock, delete, limit, time_budget, min_age_hours) -> Rowless:
    report, cutoff = Rowless(), time.time() - min_age_hours * 3600
    known = trees()
    for tree, (model, type_) in sorted(known.items()):
        for name, digest in _hash_directories(_absolute(tree)):
            if limit is not None and report.directories >= limit:
                report.stopped = "limit"
            elif time_budget is not None and time.monotonic() - clock >= time_budget:
                report.stopped = "time budget"
            if report.stopped:
                return report
            path = os.path.join(_absolute(tree), name)
            if _has_row(model, type_, digest, tree):
                if name != digest and delete:
                    _put_back(path, os.path.join(_absolute(tree), digest))
                report.with_row += 1
                if name == digest or delete:
                    _strays(report, tree, digest, cutoff)
                continue
            files, size, newest = _measure(path)
            if newest > cutoff:
                report.recent += 1
                continue
            report.directories += 1
            report.files += files
            report.bytes += size
            if len(report.shown) < SHOWN:
                report.shown.append(f"{tree}/{digest}")
            if delete:
                gone = _delete(path, os.path.join(_absolute(tree), digest),
                               lambda: _has_row(model, type_, digest, tree), cutoff)  # noqa: B023
                report.removed += gone is True
                report.failed += gone is None
    report.foreign = _foreign(set(known))
    return report


def _absolute(rel: str) -> str:
    from .renditions import absolute

    return absolute(rel)


def _subdirectories(path: str) -> list[str]:
    try:
        with os.scandir(path) as entries:
            return sorted(e.name for e in entries if e.is_dir(follow_symlinks=False))
    except (FileNotFoundError, NotADirectoryError):
        return []


def _hash_directories(path: str):
    for name in _subdirectories(path):
        aside = _ASIDE.fullmatch(name)
        if aside:
            yield name, aside.group(1)
        elif _HASH.fullmatch(name):
            yield name, name


def _foreign(known: set) -> int:
    return sum(
        1 for name in _subdirectories(_absolute("")) if name not in known
        for _ in _hash_directories(_absolute(name))
    )


def _has_row(model, type_, digest: str, tree: str) -> bool:
    from django.db.models import Q

    from .erasure import media_models
    from .models import Video
    from .protected import private_prefix

    rows = model.objects.filter(file_hash=digest)
    if type_ is not None:
        rows = rows.filter(type=type_)
    if model is Video and (private := private_prefix()):
        # Rows over the same bytes may be in the other tree. ``old_name`` is
        # where a move that has not ended comes from or goes to.
        here = Q(original__startswith=private) if tree.startswith(private) else (
            ~Q(original__startswith=private)
        )
        rows = rows.filter(here | Q(old_name__startswith=f"{tree}/"))
    return rows.exists() or any(
        m.objects.filter(original__istartswith=f"{tree}/{digest}/").exists() for m in media_models()
    )


def _measure(path: str) -> tuple[int, int, float]:
    """``(files, bytes, latest change)`` of a directory."""
    files, size, newest = 0, 0, 0.0
    for root, _dirs, names in os.walk(path):
        try:
            newest = max(newest, os.stat(root).st_mtime)
            for name in names:
                found = os.lstat(os.path.join(root, name))
                files, size, newest = files + 1, size + found.st_size, max(newest, found.st_mtime)
        except FileNotFoundError:
            newest = time.time()  # changing under our eyes
    return files, size, newest


def _strays(report: Rowless, tree: str, digest: str, cutoff: float) -> None:
    """Count and name the files of a live directory that no row names."""
    found = _unnamed(tree, digest, _absolute(f"{tree}/{digest}"), cutoff)
    report.stray_files += len(found)
    report.stray_bytes += sum(found.values())
    report.strays += sorted(found)


def _unnamed(tree: str, digest: str, home: str, cutoff: float) -> dict[str, int]:
    """``{stored name: size}`` of the old files under ``home`` that nothing accounts for."""
    from django.db.models import FileField

    from .erasure import media_models
    from .storage import cdn_storage
    from .stripping import same_file

    found = {}
    for root, _dirs, names in os.walk(home):
        for name in names:
            path = os.path.join(root, name)
            inside = os.path.relpath(path, home).replace(os.sep, "/")
            try:
                stat = os.lstat(path)
            except FileNotFoundError:
                continue
            if not _RENDITION.fullmatch(inside) and stat.st_mtime <= cutoff:
                found[f"{tree}/{digest}/{inside}"] = stat.st_size
    if not found:
        return {}
    named: set = set()
    for model in media_models():
        for column in model._meta.get_fields():
            if isinstance(column, FileField):
                named.update(
                    model.objects.filter(**{f"{column.name}__istartswith": f"{tree}/{digest}/"})
                    .values_list(column.name, flat=True)
                )
    return {
        name: size for name, size in found.items()
        if not any(same_file(cdn_storage, name, other) for other in named)
    }


def _delete(path: str, home: str, has_row, cutoff: float):
    """True when the directory is gone, False when it is in use after all, None
    when it could not be deleted.

    It is renamed first: an upload of the same bytes then makes a directory of
    its own. One that had begun left a fresh file or a row, which is asked for
    after the rename, and the directory goes back.
    """
    from django.db import transaction

    aside = os.path.join(os.path.dirname(home), f".{os.path.basename(home)}.rowless")
    try:
        if path != aside:
            if os.path.lexists(aside):
                return None  # of an earlier run; this one finishes it first
            os.rename(path, aside)
        with transaction.atomic():
            if has_row() or _measure(aside)[2] > cutoff:
                _put_back(aside, home)
                return False
            shutil.rmtree(aside)
        return True
    except OSError:
        return None


def _put_back(aside: str, home: str) -> None:
    """Return every file to ``home``; one that was stored there since stays."""
    for root, _dirs, names in os.walk(aside):
        target = os.path.normpath(os.path.join(home, os.path.relpath(root, aside)))
        os.makedirs(target, exist_ok=True)
        for name in names:
            if not os.path.lexists(os.path.join(target, name)):
                os.rename(os.path.join(root, name), os.path.join(target, name))
    shutil.rmtree(aside)


__all__ = ["MIN_AGE_HOURS", "NotArmed", "Rowless", "refuse_majority", "require_sole_database", "scan", "trees"]
