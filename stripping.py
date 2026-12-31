"""Which stored originals are known to carry no metadata, and how one is replaced.

``Image`` and ``File`` rows have a mark, ``location_stripped_at``: the moment
the row's stored original was known to be metadata-free. It is written by

* the upload itself, whose bytes go through the sanitiser before storage
  (``Image.save`` / ``File.save``), and
* ``manage.py cdn_strip_location_metadata``, once it has judged the whole
  sibling group (every row over the same bytes and every rendition).

NULL means "not judged": stored before the sanitiser existed, stored with
``STRIP_LOCATION_METADATA`` off, written by an older release, or a group the
command has not finished. The command's normal run visits only NULL rows, and
:func:`needs_strip` makes an upload treat a NULL row as unclean instead of
reusing its file.
"""
from __future__ import annotations

import unicodedata
import logging
import os
import time

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from . import bounds
from .conf import cdn_settings
from .geostrip import OriginalNameTaken, carries_strippable_image

logger = logging.getLogger(__name__)

#: Suffix of the temporary file :func:`write_atomic` renames into place.
TEMP_SUFFIX = ".geostrip"

#: Content type and accepted name extensions per stored extension.
_STORED = {
    ".jpg": ("image/jpeg", (".jpg", ".jpeg", ".jpe", ".jfif")),
    ".png": ("image/png", (".png",)),
    ".webp": ("image/webp", (".webp",)),
    ".gif": ("image/gif", (".gif",)),
}


def stored_mime(extension: str) -> str:
    return _STORED[extension][0]


def stored_filename(client_name: str, extension: str) -> str:
    """``client_name`` with an extension that is true of the stored bytes.

    A generic file is downloaded under ``File.original_filename``, so a HEIC
    kept as JPEG must not come back as ``photo.heic``.
    """
    stem, current = os.path.splitext(client_name)
    if current.lower() in _STORED[extension][1]:
        return client_name
    return stem + extension


def group_filter(model, file_hash: str, type: str | None = None) -> dict:
    """Filter selecting every row over one stored blob."""
    lookup = {"file_hash": file_hash}
    if any(f.name == "type" for f in model._meta.fields):
        lookup["type"] = type
    return lookup


def mark_for(instance, *, clean: bool):
    """The mark a row gets when ``instance``'s original is about to be stored.

    None unless this file is clean AND no row of the group is unmarked: the
    group shares its directory and renditions, so while an unmarked sibling
    exists the command still has to visit the group, whatever happens to the
    sibling's row in the meantime. A file that is not clean may overwrite the
    one a marked sibling is served from, so it takes the siblings' marks away.
    """
    model = type(instance)
    if not clean:
        unmark_group(model, instance.file_hash, getattr(instance, "type", None))
        return None
    siblings = model.objects.filter(
        **group_filter(model, instance.file_hash, getattr(instance, "type", None))
    )
    return None if siblings.filter(location_stripped_at__isnull=True).exists() else timezone.now()


def unmark_group(model, file_hash: str, type: str | None = None) -> None:
    """Queue a group for the command again: call it before writing bytes
    nobody has cleaned to the group's directory. A group the command started on
    within the last hour is taken up again when that hour is over."""
    model.objects.filter(
        location_stripped_at__isnull=False, **group_filter(model, file_hash, type)
    ).update(location_stripped_at=None)


def _spelled(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def same_file(storage, one: str, other: str) -> bool:
    """Whether two stored names are one file. On a case-insensitive volume
    ``IMG.JPG`` and ``IMG.jpg`` are, so names are not compared as strings
    before a delete. A storage without local paths cannot be asked: there two
    names that differ only in case count as one file, which at worst keeps a
    file that could go."""
    if one == other:
        return True
    if _spelled(one) != _spelled(other):
        return False  # two links of one file are two files to delete
    try:
        return os.path.samefile(storage.path(one), storage.path(other))
    except FileNotFoundError:
        return False
    except (NotImplementedError, OSError):
        return one.casefold() == other.casefold()


def names_in_use(storage, names, *, besides=()) -> set:
    """Those of ``names`` whose file any media row points at, whatever its
    model or group; ``besides`` are rows (of one model) not to count.

    A stored name is usually ``<type>/<hash>/<file>``, but a host may have rows
    over paths of its own, several groups to a directory. ``original`` has no
    index, so this scans; ask only before an unlink or a rename.
    """
    from .models import Audio, File, Image, Video

    names, used = list(names), set()
    if not names:
        return used
    spelled = Q()
    for name in names:
        spelled |= Q(original=name) | Q(original__iexact=name)
    for model in (Image, File, Video, Audio):
        skip = [r.pk for r in besides if type(r) is model]
        for stored in model.objects.filter(spelled).exclude(pk__in=skip).values_list("original", flat=True):
            used.update(
                n for n in names
                if n.casefold() == stored.casefold() and same_file(storage, n, stored)
            )
    return used


class StrayNames:
    """Rows whose stored name is not under their own content hash, for a run
    that deletes many rows.

    Finding them scans the four media tables, once here instead of once per
    deletion. Read again after ``REFRESH`` seconds. Usually none: the library
    stores every upload under its hash, only a host's own rows differ.
    """

    REFRESH = 60

    def __init__(self):
        self._rows, self._read = [], None

    def rows(self) -> list:
        """``(model, pk, name)`` of each."""
        if self._read is None or time.monotonic() - self._read > self.REFRESH:
            self._rows = [
                (model, pk, name)
                for model in _media_models()
                for pk, name in model.objects.exclude(original="")
                .exclude(original__contains=F("file_hash")).values_list("pk", "original")
            ]
            self._read = time.monotonic()
        return self._rows


def _media_models():
    from .models import Audio, File, Image, Video

    return (Image, File, Video, Audio)


def names_around(row, directories, strays: StrayNames | None = None) -> set:
    """Stored names, of any media row but ``row``, that are ``row``'s own file
    or lie under ``directories`` (relative to the storage), in any spelling.

    What deleting ``row``'s files could take away from somebody else. Without
    ``strays`` this scans, like :func:`names_in_use`. With it only rows over
    the same hash are asked for: a file under ``row``'s hash is named by those
    and by strays, by nobody else.
    """
    name = row.original.name or ""
    own = (type(row), row.pk)
    if strays is not None and row.file_hash and row.file_hash in name:
        found = [
            (model, pk, other)
            for model in _media_models()
            for pk, other in model.objects.filter(file_hash=row.file_hash)
            .values_list("pk", "original")
        ] + strays.rows()
        folded = name.casefold()
        prefixes = tuple(d.rstrip("/").casefold() + "/" for d in directories)
        return {
            other for model, pk, other in found
            if other and (model, pk) != own
            and (other.casefold() == folded or other.casefold().startswith(prefixes))
        }
    around = Q(original=name) | Q(original__iexact=name)
    for directory in directories:
        around |= Q(original__istartswith=directory.rstrip("/") + "/")
    names = set()
    for model in _media_models():
        rows = model.objects.filter(around)
        if type(row) is model:
            rows = rows.exclude(pk=row.pk)
        names.update(n for n in rows.values_list("original", flat=True) if n)
    return names


def is_group_directory(directory: str, file_hash: str) -> bool:
    """Whether ``directory`` belongs to one group alone: ``<type>/<hash>`` and
    its protected and private forms. Any other directory is shared."""
    return os.path.basename(os.path.normpath(directory)) == file_hash


def unlink_unused(model, key: dict, storage, paths) -> None:
    """Delete those of ``paths`` that no media row points at under any
    spelling (:func:`same_file`), deciding under the lock of the group ``key``."""
    from .ownership import lock_sibling_group

    named = {os.path.relpath(p, storage.location).replace(os.sep, "/"): p for p in paths}
    if not named:
        return
    with transaction.atomic():
        rows = lock_sibling_group(model, key["file_hash"], key.get("type"))
        own = {r.original.name for r in rows if r.original.name}
        used = names_in_use(storage, named)
        for name, path in named.items():
            if name in used or any(same_file(storage, name, n) for n in own):
                continue
            if os.path.exists(path):
                os.unlink(path)


def needs_strip(row, upload) -> bool:
    """Whether reusing ``row`` for ``upload`` (the same bytes) could serve an
    original nobody has judged."""
    from .models import Image

    if not cdn_settings.STRIP_LOCATION_METADATA or row.location_stripped_at is not None:
        return False
    return isinstance(row, Image) or carries_strippable_image(upload)


def write_atomic(storage, name: str, data: bytes) -> None:
    """Replace a stored file in one step: readers see the old or the new one."""
    path = storage.path(name)
    tmp = path + TEMP_SUFFIX
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(tmp, "wb") as out:
        out.write(data)
    os.replace(tmp, path)


def replace_original(group: list, name: str, clean) -> tuple[str, bool]:
    """Write ``clean`` (``geostrip.Sanitized``) over the stored file ``name``
    and make every row of ``group`` on that file describe it.

    Must run inside a transaction that holds the group lock. Returns the new
    stored name and whether this call created that file; when the name changed
    the old file is still there (unless both names are one file, see
    :func:`same_file`), and removing it with :func:`unlink_unused` is up to the
    caller, after the commit. Raises ``OriginalNameTaken``, with nothing written, when the
    new name is another group's file or, in a shared directory, any other file.
    """
    from .models import Image

    model = type(group[0])
    storage = group[0].original.storage
    new_name = os.path.splitext(name)[0] + clean.extension
    rows = [r for r in group if r.original.name in (name, new_name)]
    if new_name != name and _is_taken(group, storage, new_name, name, clean.data):
        raise OriginalNameTaken()
    created = new_name != name and not storage.exists(new_name)
    try:
        write_atomic(storage, new_name, clean.data)
        values = {
            "original": new_name,
            "file_extension": clean.extension,
            "original_size": len(clean.data),
        }
        if model is Image:
            model.objects.filter(pk__in=[r.pk for r in rows]).update(
                original_width=clean.width,
                original_height=clean.height,
                reencode_report=clean.report,
                **values,
            )
        else:
            for row in rows:
                model.objects.filter(pk=row.pk).update(
                    mime_type=stored_mime(clean.extension),
                    original_filename=bounds.fit_filename(
                        model, "original_filename",
                        stored_filename(row.original_filename, clean.extension),
                    ),
                    **values,
                )
    except Exception:
        # Only the file written a moment ago, at a name that was free.
        if created and storage.exists(new_name):
            storage.delete(new_name)
        raise
    return new_name, created


def _is_taken(group: list, storage, name: str, replaced: str, data: bytes) -> bool:
    if same_file(storage, name, replaced):
        return False  # the original itself, spelled differently
    if names_in_use(storage, [name], besides=group):
        return True
    if (
        not storage.exists(name)
        or any(same_file(storage, name, r.original.name) for r in group if r.original.name)
        or is_group_directory(os.path.dirname(name), group[0].file_hash)
    ):
        return False
    with storage.open(name, "rb") as handle:  # an interrupted run's own output?
        return handle.read() != data


def capture_source_metadata(rows, meta: dict | None) -> int:
    """Store ``meta`` on the ``rows`` that may keep it and hold none yet.

    Same rules as an upload: only rows with an owner, nothing past
    ``SOURCE_METADATA_RETENTION_DAYS``, never over a value already there.
    """
    from .models import Image

    targets = [r.pk for r in capturable(rows)]
    if meta is None or not targets:
        return 0
    return Image.objects.filter(pk__in=targets, source_metadata__isnull=True).update(
        source_metadata=meta
    )


def capturable(rows) -> list:
    from .geostrip import preserve_source_metadata
    from .source_metadata import retention_cutoff

    if not preserve_source_metadata():
        return []
    cutoff = retention_cutoff()
    return [
        r for r in rows
        if r.source_metadata is None
        and r.uploaded_by_id is not None
        and (cutoff is None or r.created_at >= cutoff)
    ]


def bind_upload(existing, upload):
    """Reuse ``existing`` for ``upload``, the sanitised twin of the same bytes.

    ``existing`` is unmarked (:func:`needs_strip`): its stored original is
    replaced by the clean one under the group lock, and an image's renditions
    are rendered again in the background, overwritten in place. The row stays
    unmarked, because only the command judges the whole group. Returns the
    refreshed row, or None when it was deleted, or its deletion started,
    meanwhile (store a new one).
    Raises ``OriginalNameTaken`` (a refusal) like :func:`replace_original`.
    """
    from .models import Image, enqueue_image_processing
    from .ownership import lock_sibling_group

    model = type(existing)
    with transaction.atomic():
        rows = lock_sibling_group(model, existing.file_hash, getattr(existing, "type", None))
        row = next((r for r in rows if r.pk == existing.pk), None)
        if row is None or row.deleting_since:
            return None
        if row.location_stripped_at is None:
            name = row.original.name
            shared = [r for r in rows if r.original.name == name]
            if model is Image:
                capture_source_metadata(shared, upload.sanitized.source_metadata)
            new_name, _created = replace_original(rows, name, upload.sanitized)
            if model is Image:
                Image.objects.filter(pk=row.pk).update(
                    is_processed=False,
                    variants_meta=[
                        e for e in row.variants_meta or [] if e.get("branch") is not None
                    ],
                )
                transaction.on_commit(lambda: enqueue_image_processing(row.pk))
            if new_name != name:
                key = group_filter(model, row.file_hash, getattr(row, "type", None))
                storage = row.original.storage
                transaction.on_commit(
                    lambda: unlink_unused(model, key, storage, [storage.path(name)])
                )
        row.refresh_from_db()
        return row


__all__ = [
    "TEMP_SUFFIX",
    "bind_upload",
    "capturable",
    "capture_source_metadata",
    "group_filter",
    "is_group_directory",
    "mark_for",
    "StrayNames",
    "names_around",
    "names_in_use",
    "needs_strip",
    "replace_original",
    "same_file",
    "stored_filename",
    "stored_mime",
    "unlink_unused",
    "unmark_group",
    "write_atomic",
]
