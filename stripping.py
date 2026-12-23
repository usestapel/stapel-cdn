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

import logging
import os

from django.db import transaction
from django.utils import timezone

from . import bounds
from .conf import cdn_settings
from .geostrip import carries_strippable_image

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
    sibling's row in the meantime.
    """
    if not clean:
        return None
    model = type(instance)
    siblings = model.objects.filter(
        **group_filter(model, instance.file_hash, getattr(instance, "type", None))
    )
    return None if siblings.filter(location_stripped_at__isnull=True).exists() else timezone.now()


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
    the old file is still there, and removing it is up to the caller, after
    the commit.
    """
    from .models import Image

    model = type(group[0])
    storage = group[0].original.storage
    new_name = os.path.splitext(name)[0] + clean.extension
    rows = [r for r in group if r.original.name in (name, new_name)]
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
        if created and storage.exists(new_name):
            storage.delete(new_name)
        raise
    return new_name, created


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
    refreshed row, or None when it was deleted meanwhile (store a new one).
    """
    from .models import Image, enqueue_image_processing
    from .ownership import lock_sibling_group

    model = type(existing)
    with transaction.atomic():
        rows = lock_sibling_group(model, existing.file_hash, getattr(existing, "type", None))
        row = next((r for r in rows if r.pk == existing.pk), None)
        if row is None:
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
                transaction.on_commit(lambda: remove_unreferenced(model, name))
        row.refresh_from_db()
        return row


def remove_unreferenced(model, name: str) -> bool:
    """Delete a stored file no row points at."""
    storage = model._meta.get_field("original").storage
    if model.objects.filter(original=name).exists() or not storage.exists(name):
        return False
    storage.delete(name)
    return True


__all__ = [
    "TEMP_SUFFIX",
    "bind_upload",
    "capturable",
    "capture_source_metadata",
    "group_filter",
    "mark_for",
    "needs_strip",
    "remove_unreferenced",
    "replace_original",
    "stored_filename",
    "stored_mime",
    "write_atomic",
]
