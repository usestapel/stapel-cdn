"""Files in the media storage that no row accounts for.

Everything else in this library starts from a row, so a directory whose rows are
gone is invisible to it. This module starts from the storage: the directories
``<type>/<hash>`` under ``MEDIA_ROOT``, in their public, protected and private
forms. A directory is a leftover when no media row has its kind and hash, no row
is served from a path inside it, and nothing in it changed for a while (an upload
writes its file before its row is visible).

Inside a directory that does have rows, a file is a stray when no row names it and
it is not called like a rendition. A hash directory under a name that is no media
type here is only counted (``foreign``).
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

    def as_dict(self) -> dict:
        return asdict(self)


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
    found["video"] = (Video, None)
    for prefix in {"", private_prefix()}:
        found[f"{prefix}file"] = (File, None)
        found[f"{prefix}audio"] = (Audio, None)
    return found


def scan(*, delete=False, limit=None, time_budget=None, min_age_hours=MIN_AGE_HOURS) -> Rowless:
    """List the leftovers; with ``delete`` remove them.

    ``delete`` needs a verified storage: another database's rows, or another
    storage's files, would make every directory look like one. ``limit`` counts
    leftovers, ``time_budget`` is in seconds.
    """
    from . import storage_identity as identity
    from .gdpr import StorageNotVerified
    from .storage import cdn_storage

    if delete and identity.state(cdn_storage) != identity.VERIFIED:
        raise StorageNotVerified(
            "storage_not_verified: this process does not see the storage the files are served "
            "from; nothing was deleted"
        )
    report, clock, cutoff = Rowless(), time.monotonic(), time.time() - min_age_hours * 3600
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
                if name == digest or delete:
                    _strays(report, tree, digest, (model, type_), cutoff, delete)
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
    from .erasure import media_models

    rows = model.objects.filter(file_hash=digest)
    if type_ is not None:
        rows = rows.filter(type=type_)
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


def _strays(report: Rowless, tree: str, digest: str, kind, cutoff: float, delete: bool) -> None:
    """Count, and with ``delete`` remove, the files of a live directory that no
    row names. The rows are locked for it, as an upload of the same bytes does."""
    from django.db import transaction

    from .ownership import lock_sibling_group

    home = _absolute(f"{tree}/{digest}")
    candidates = _unnamed(tree, digest, home, cutoff)
    if not candidates:
        return
    report.stray_files += len(candidates)
    report.stray_bytes += sum(candidates.values())
    if len(report.shown) < SHOWN:
        report.shown.append(f"{tree}/{digest} ({len(candidates)} file(s) in a directory with a row)")
    if not delete:
        return
    with transaction.atomic():
        lock_sibling_group(kind[0], digest, kind[1])
        for path in _unnamed(tree, digest, home, cutoff):
            try:
                os.unlink(path)
                report.removed += 1
            except OSError:
                report.failed += 1


def _unnamed(tree: str, digest: str, home: str, cutoff: float) -> dict[str, int]:
    """``{path: size}`` of the old files under ``home`` that nothing accounts for."""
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
                found[path] = (f"{tree}/{digest}/{inside}", stat.st_size)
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
        path: size for path, (name, size) in found.items()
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


__all__ = ["MIN_AGE_HOURS", "Rowless", "scan", "trees"]
