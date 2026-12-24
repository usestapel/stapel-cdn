"""Subject-scoped erasure (GDPR Art. 17) — the slice stapel-cdn owns.

stapel-gdpr 0.5.0 keys an erasure by a *subject* (``{subject_type,
subject_key}``) instead of by an account. This module is the whole answer
for the media owner (``section = "media"``); ``actions.py`` is only the
transport (``gdpr.erasure.requested`` / ``gdpr.owner.probe``).

**How a subject is found here.** Storage is content-addressed and this
module holds no foreign keys: a stored object is named by its *media ref*
``<prefix>/<hash>`` (``avatar/ab12…``, ``video/…``, ``file/…``,
``audio/…``), and the entities that use it are recorded on the row's
``refs`` list as ``<service>/<entity_type>/<entity_id>`` (the format
``services.apply_ref_sync`` writes — the same strings hosts send through
``cdn.refs_sync``). That list IS the reverse index, so a `recording` or a
`workspace` erasure needs nothing extra in the request: the entity type and
id in ``subject_key`` are exactly what the ref keys are built from. Nobody
has to ship a list of refs in metadata.

Two erasure disciplines, matching what the row means:

- **A `file` subject names the bytes** (its ref is the object's identity),
  so every row over those bytes goes and the blob with them. A host that
  asks for this has already dropped its own reference; any reference still
  attached is counted and logged, never silently kept as a reason to
  refuse — the request is about content, and content is what is destroyed.
- **A `recording` / `workspace` subject names an entity**, so the entity's
  reference is dropped from every object that carries it, and an object
  left with no references at all is destroyed. An object another entity is
  still using keeps serving — that is the same refcount discipline account
  erasure has always followed (``purge_unreferenced``), and unlinking a
  content-addressed blob out from under a second holder is the failure it
  exists to prevent.

Every entry point returns a counts mapping and is idempotent: a redelivered
request finds nothing left to remove and receipts zeros.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

#: This module's name in ``STAPEL_GDPR["DATA_OWNERS"]`` — the same string as
#: ``CDNGDPRProvider.section``, so one owner has one name whichever protocol
#: reaches it.
OWNER = "media"

#: Subject types this owner claims; ``gdpr.owner.alive`` reports this list
#: and gdpr opens a part for this owner only for these.
SUBJECT_TYPES = ("account", "workspace", "file", "recording")

#: entity_type segment of a ref key, per entity subject.
_ENTITY_TYPES = {"recording": "recording", "workspace": "workspace"}


def erase(subject_type: str, subject_key, workspace_id=None) -> dict | None:
    """Erase everything this module owns about one subject; return the counts.

    The shape :func:`stapel_core.gdpr.register_gdpr_owner` calls, which is
    what reaches this module over comm. ``workspace_id`` is a partition hint
    for owners that need one; a workspace subject is named by its key here,
    so it is accepted and ignored. ``None`` (an account whose media is still
    referenced) means "not erased yet" and is not receipted.

    An unclaimed subject type raises :class:`ValueError` — a typo must not
    receipt as an empty success, which would certify an erasure nobody
    performed. The protocol never reaches that branch: the registration
    filters on :data:`SUBJECT_TYPES` before calling.
    """
    if subject_type == "account":
        return erase_account(subject_key)
    if subject_type == "file":
        return erase_file(str(subject_key))
    if subject_type in _ENTITY_TYPES:
        return erase_entity(_ENTITY_TYPES[subject_type], str(subject_key))
    raise ValueError(f"stapel-cdn does not own subject type {subject_type!r}")


def erase_account(user_id) -> dict | None:
    """Destroy the user's media, or return ``None`` while some of it remains.

    Delegates to the GDPR provider, which is the account policy of record:
    unreferenced objects are destroyed (rows + bytes), referenced ones lose
    their uploader and are destroyed when the last reference is released. As
    long as one is left this returns ``None``, which core's protocol answers
    with no receipt, so the part stays open; ``marks.settle`` sends the receipt
    when the last one goes. Raising instead would roll back the marks that make
    that happen. A blob that could not be unlinked still raises
    ``MediaErasureIncomplete``, and the delivery is retried.
    """
    from .gdpr import CDNGDPRProvider, MediaStillReferenced

    try:
        counts = CDNGDPRProvider().delete(user_id)
    except MediaStillReferenced as exc:
        logger.warning("cdn: media erasure of account %s stays open: %s", user_id, exc)
        return None
    logger.info("cdn: media erased for account %s (%s)", user_id, counts)
    return counts


def disown(row, subject: str, counts: dict, strays=None) -> None:
    """Take an erased account off one of its uploads that is still referenced.

    When somebody else holds the same bytes as an upload of their own, the
    references move to that row and this one is destroyed: the oldest row of a
    group carries every claim, so without this another person's message would
    keep the erased account's row. Otherwise the row stays, ownerless and
    marked (``stapel_cdn.marks``), until its last reference goes.
    """
    from django.db import transaction

    from . import marks
    from .ownership import lock_sibling_group

    model = type(row)
    with transaction.atomic():
        group = lock_sibling_group(model, row.file_hash, getattr(row, "type", None))
        row = next((r for r in group if r.pk == row.pk), None)
        if row is None:
            return
        others = [r for r in group if r.pk != row.pk]
        if row.refs and not others:
            marks.mark(row, subject)
            row.uploaded_by = None
            fields = ["uploaded_by", *getattr(model, "PRIVATE_FIELDS", ())]
            for field in fields[1:]:
                setattr(row, field, None)
            row.save(update_fields=fields)
            counts["objects_anonymized"] += 1
            return
        if row.refs:
            keeper = min(others, key=lambda r: (r.created_at, r.pk))
            keeper.refs = list(dict.fromkeys([*(keeper.refs or []), *row.refs]))
            keeper.unreferenced_since = keeper.released_at = None
            keeper.save(update_fields=["refs", "unreferenced_since", "released_at", "updated_at"])
            if marks.subjects_of(keeper):
                # Not somebody's own copy: another erased account left it.
                marks.mark(keeper, subject)
        _destroy(row, counts, strays=strays)


def erase_file(ref: str) -> dict:
    """Destroy the object a media ref names: every row over those bytes, and
    the bytes themselves.

    ``ref`` is the string this module hands out (``<prefix>/<hash>``) — the
    same value ``cdn.import_from_url`` returns and hosts store. An
    unparseable or unknown prefix raises: erasing nothing while receipting
    success is how a request completes over data that is still there.
    """
    model, lookup = _resolve_ref(ref)
    counts = _zero_counts()
    rows = list(model.objects.filter(**lookup))
    if not rows:
        logger.info("cdn: media ref %s already absent — erasure is a no-op", ref)
        return counts

    for row in rows:
        stranded = len(row.refs if isinstance(row.refs, list) else [])
        if stranded:
            # Not a refusal: the request names this content, and the host is
            # responsible for having released its own references first. Say
            # loudly which ones are now dangling instead of leaving the bytes.
            logger.warning(
                "cdn: erasing %s with %d live reference(s) still attached: %s",
                ref, stranded, row.refs,
            )
            counts["refs_stranded"] += stranded
        _destroy(row, counts)
    logger.info("cdn: media ref %s erased (%s)", ref, counts)
    return counts


def erase_entity(entity_type: str, entity_id: str) -> dict:
    """Drop an entity's references everywhere, and destroy what it was the
    last holder of.

    The reverse lookup is the ``refs`` list itself: a key is
    ``<service>/<entity_type>/<entity_id>``, so every service's reference to
    this entity matches, whichever module wrote it.
    """
    from django.db import transaction

    counts = _zero_counts()
    for model in media_models():
        # An erasure is rare and correctness beats a scan: rows carrying no
        # reference at all cannot match, so they are excluded in the database
        # and the remainder is matched in Python (JSON containment is not
        # portable across the backends this module supports).
        for row in model.objects.exclude(refs=[]).iterator():
            matching = [r for r in row.refs if _matches(r, entity_type, entity_id)]
            if not matching:
                continue
            remaining = [r for r in row.refs if r not in matching]
            counts["refs_removed"] += len(matching)
            with transaction.atomic():
                if remaining:
                    row.refs = remaining
                    row.save(update_fields=["refs", "updated_at"])
                    counts["objects_kept_referenced"] += 1
                else:
                    _destroy(row, counts)
    logger.info("cdn: %s %s erased (%s)", entity_type, entity_id, counts)
    return counts


# ── internals ────────────────────────────────────────────────────────


def _zero_counts() -> dict:
    return {
        "objects_removed": 0,
        "blobs_unlinked": 0,
        "refs_removed": 0,
        "refs_stranded": 0,
        "objects_kept_referenced": 0,
        "renditions_removed": 0,
    }


def media_models() -> tuple:
    from .models import Audio, File, Image, Video

    return (Image, Video, File, Audio)


def clear_private_fields_of_owner(user_id) -> int:
    """Clear every ``PRIVATE_FIELDS`` column on the media ``user_id`` uploaded.

    Rows that keep a file after their owner is gone (``uploaded_by`` is
    ``SET_NULL``) must not keep what the file carried about that owner: once
    the link is cut no later erasure can find them. One ``UPDATE`` per field
    and model, no ``save()``; returns the number of rows changed.
    """
    cleared = 0
    for model in media_models():
        for field in getattr(model, "PRIVATE_FIELDS", ()):
            cleared += model.objects.filter(
                uploaded_by_id=user_id, **{f"{field}__isnull": False}
            ).update(**{field: None})
    return cleared


def clear_private_fields_on_user_delete(sender, instance, **kwargs) -> None:
    """``pre_delete`` receiver for the user model (connected in ``apps.ready``).

    Deleting a user directly (admin "delete user", ``user.delete()``, a
    queryset ``delete()``) bypasses the GDPR providers; ``SET_NULL`` then
    leaves the rows ownerless with their private fields intact. Runs inside
    the delete's transaction, before Django nulls ``uploaded_by``. A raw SQL
    delete or ``QuerySet._raw_delete`` sends no signal and is not covered.
    """
    from django.contrib.auth import get_user_model

    if not isinstance(instance, get_user_model()._meta.concrete_model) or instance.pk is None:
        return
    cleared = clear_private_fields_of_owner(instance.pk)
    if cleared:
        logger.info(
            "user %s deleted directly: cleared private fields on %d media row(s)",
            instance.pk, cleared,
        )


def _matches(ref_key: str, entity_type: str, entity_id: str) -> bool:
    """Whether a ``<service>/<entity_type>/<entity_id>`` key names this
    entity. The service segment is deliberately not constrained: two modules
    may both reference the same recording, and both references have to go."""
    parts = str(ref_key).split("/")
    return len(parts) == 3 and parts[1] == entity_type and parts[2] == str(entity_id)


def _resolve_ref(ref: str):
    """``(model, filter kwargs)`` for a ``<prefix>/<hash>`` media ref.

    Every row over those bytes matches, not just one: identical bytes held by
    two principals are two rows over one blob (``ownership`` docstring), and
    a ref names the content.
    """
    from .models import Audio, File, Image, Video
    from .services import _image_ref_prefixes

    parts = str(ref).split("/")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValueError(
            f"media ref {ref!r} is not '<prefix>/<hash>' — refusing to receipt "
            "an erasure that could not be located"
        )
    prefix, file_hash = parts
    if prefix in _image_ref_prefixes():
        return Image, {"type": prefix, "file_hash": file_hash}
    if prefix == "video":
        return Video, {"file_hash": file_hash}
    if prefix == "file":
        return File, {"file_hash": file_hash}
    if prefix == "audio":
        return Audio, {"file_hash": file_hash}
    raise ValueError(
        f"unknown media ref prefix {prefix!r} (ref {ref!r}) — not an asset type "
        "this deployment serves"
    )


def _destroy(row, counts: dict, *, recheck=None, strays=None) -> bool:
    """Delete one row, unlinking its blob when nothing else holds those bytes.

    Same fail-closed rule as the account path: a blob that cannot be unlinked
    keeps its row, because the row is the only record of where the file is —
    deleting it would turn a failed erasure into personal data nobody can
    ever find again.

    The whole decision runs under the sibling-group lock
    (``ownership.lock_sibling_group``): an upload of the same bytes cannot
    land between "no sibling holds this blob" and the unlink. ``recheck`` is a
    ``Q`` the row must STILL satisfy once the lock is held (the sweep passes
    "zero refs and past the cutoff"); a row that was claimed or removed in the
    meantime is left alone and ``False`` is returned.
    """
    from django.db import transaction

    from .ownership import lock_sibling_group, shared_binary_exists
    from .renditions import RenditionRemovalFailed, derived_dirs, remove_derived
    from .stripping import names_around, same_file

    model = type(row)
    with transaction.atomic():
        lock_sibling_group(model, row.file_hash, getattr(row, "type", None))
        if recheck is not None:
            row = model.objects.filter(pk=row.pk).filter(recheck).first()
            if row is None:
                return False
        last = not shared_binary_exists(row)
        # Rows over the same bytes share the directory, not always the file:
        # each upload is stored under the name its client sent. And a host may
        # have rows of its own over paths in it.
        others = names_around(row, derived_dirs(row) if last else [], strays)
        storage, name = row.original.storage, row.original.name
        if name and not any(same_file(storage, name, other) for other in others):
            _unlink(row, storage, name)
            counts["blobs_unlinked"] += int(last)
        if last:
            # Every derived file goes with the original: thumbnails, preview
            # branches, clean copies, the poster (stapel_cdn.renditions).
            try:
                counts["renditions_removed"] += remove_derived(row, keep=others)
            except RenditionRemovalFailed as exc:
                raise _incomplete(row, "still has derived files on disk") from exc
        row.delete()
    counts["objects_removed"] += 1
    return True


def _unlink(row, storage, name: str) -> None:
    """Delete one stored original and look that it is gone."""
    try:
        storage.delete(name)
        survived = storage.exists(name)
    except Exception as exc:
        raise _incomplete(row, "still holds its bytes on disk") from exc
    if survived:
        raise _incomplete(row, "still holds its bytes on disk")


def _incomplete(row, what: str):
    from .gdpr import MediaErasureIncomplete

    logger.error(
        "erasure incomplete: %s %s %s; the row is kept so the files stay findable",
        type(row).__name__, row.pk, what,
    )
    return MediaErasureIncomplete(
        f"{type(row).__name__} {row.pk} {what}; its row was kept so the files "
        f"remain findable. This subject is NOT erased."
    )


__all__ = [
    "OWNER",
    "media_models",
    "SUBJECT_TYPES",
    "erase",
    "disown",
    "erase_account",
    "erase_entity",
    "erase_file",
]
