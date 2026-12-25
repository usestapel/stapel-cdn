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
    their uploader and are destroyed when the last reference is released.
    ``None`` means "not yet", which core's protocol answers with no receipt;
    ``marks`` sends it when the last object is gone. Inside a transaction of
    the caller, as in core's handler, every file goes after the commit, so
    there it is ``None`` whenever there was something to delete.
    """
    from . import marks
    from .gdpr import CDNGDPRProvider, MediaStillReferenced

    try:
        counts = CDNGDPRProvider().delete(user_id)
    except MediaStillReferenced as exc:
        marks.put_off(marks.account_pseudonym(user_id), exc.counts)
        if not in_callers_transaction():
            logger.warning("cdn: media erasure of account %s stays open: %s", user_id, exc)
        return None
    logger.info("cdn: media erased for account %s (%s)", user_id, counts)
    return counts


def disown(row, subject: str, counts: dict) -> None:
    """Take an erased account off one of its uploads.

    When somebody else holds the same bytes as an upload of their own, the
    references move to that row and this one is left unreferenced, to be
    destroyed: a group records its claims on one row, so without this another
    person's message would keep the erased account's. Otherwise a referenced row stays, ownerless and marked
    (``stapel_cdn.marks``), until its last reference goes.
    """
    from django.db import transaction
    from django.utils import timezone

    from . import marks
    from .collection import STAMPS, keep, looks_never_claimed
    from .ownership import lock_sibling_group

    model = type(row)
    with transaction.atomic():
        group = lock_sibling_group(model, row.file_hash, getattr(row, "type", None))
        row = next((r for r in group if r.pk == row.pk), None)
        if row is None:
            return
        others = [r for r in group if r.pk != row.pk and r.deleting_since is None]
        marks.mark(row, subject)
        if row.refs and not others:
            if not _free_service_slot(group):
                return  # still theirs and marked: the erasure stays open
            row.uploaded_by = None
            fields = ["uploaded_by", *getattr(model, "PRIVATE_FIELDS", ())]
            for field in fields[1:]:
                setattr(row, field, None)
            row.save(update_fields=fields)
            counts["objects_anonymized"] += 1
            return
        if row.refs:
            # Somebody's own copy before one another erased account left.
            marked = {r.pk for r in others if marks.is_marked(r)}
            keeper = min(others, key=lambda r: (r.pk in marked, r.created_at, r.pk))
            never_claimed = looks_never_claimed(keeper)
            keeper.refs = list(dict.fromkeys([*(keeper.refs or []), *row.refs]))
            keeper.unreferenced_since = keeper.released_at = None
            if never_claimed:
                keep(keeper)
            keeper.save(update_fields=["refs", *STAMPS, "updated_at"])
            if keeper.pk in marked:
                marks.mark(keeper, subject)
            row.refs = []
            row.unreferenced_since = row.released_at = timezone.now()
            row.save(update_fields=["refs", "unreferenced_since", "released_at", "updated_at"])


def _free_service_slot(group) -> bool:
    """Whether a row of the locked ``group`` can lose its owner: the database
    allows one ownerless row per content. One that is being deleted is finished
    here; False when that does not work out now."""
    from django.db import transaction

    from .gdpr import MediaErasureIncomplete

    for row in group:
        if row.uploaded_by_id is None:
            if not row.deleting_since or row.refs:
                return False
            try:
                with transaction.atomic():
                    finish_deletion(row)
            except MediaErasureIncomplete:
                return False  # logged
    return True


def erase_file(ref: str) -> dict | None:
    """Destroy the object a media ref names: every row over those bytes, and
    the bytes themselves.

    ``ref`` is the string this module hands out (``<prefix>/<hash>``) — the
    same value ``cdn.import_from_url`` returns and hosts store. An
    unparseable or unknown prefix raises: erasing nothing while receipting
    success is how a request completes over data that is still there. ``None``:
    rows are left, see :func:`erase_account`.
    """
    from django.db import transaction
    from django.db.models import Q
    from django.utils import timezone

    from . import marks
    from .ownership import lock_sibling_group

    counts, subject = _zero_counts(), marks.subject_name("file", ref)
    first = rows_of_ref(ref).first()
    if first is None:
        logger.info("cdn: media ref %s already absent — erasure is a no-op", ref)
        return counts

    with transaction.atomic():
        rows = lock_sibling_group(type(first), first.file_hash, getattr(first, "type", None))
        for row in rows:
            marks.mark(row, subject)
            if not row.refs:
                continue
            # Not a refusal: the request names this content, and the host is
            # responsible for having released its own references first. Say
            # loudly which ones are now dangling instead of leaving the bytes.
            logger.warning(
                "cdn: erasing %s with %d live reference(s) still attached: %s",
                ref, len(row.refs), row.refs,
            )
            counts["refs_stranded"] += len(row.refs)
            row.refs = []
            row.unreferenced_since = row.released_at = timezone.now()
            row.save(update_fields=["refs", "unreferenced_since", "released_at", "updated_at"])
    for row in rows:
        _destroy(row, counts, recheck=Q(refs=[]))
    if rows_of_ref(ref).exists():
        marks.put_off(subject, counts)
        return None
    logger.info("cdn: media ref %s erased (%s)", ref, counts)
    return counts


def erase_entity(entity_type: str, entity_id: str) -> dict | None:
    """Drop an entity's references everywhere, and destroy what it was the
    last holder of.

    The reverse lookup is the ``refs`` list itself: a key is
    ``<service>/<entity_type>/<entity_id>``, so every service's reference to
    this entity matches, whichever module wrote it. The references are edited
    on the locked row, so a claim that lands meanwhile is neither lost nor its
    file deleted. ``None``: files are left, see :func:`erase_account`.
    """
    from django.db import transaction
    from django.db.models import Q
    from django.utils import timezone

    from . import marks
    from .ownership import lock_sibling_group
    from .stripping import StrayNames

    counts, strays = _zero_counts(), StrayNames()
    subject = marks.subject_name(entity_type, entity_id)
    for found in rows_of_entity(entity_type, entity_id):
        model = type(found)
        with transaction.atomic():
            group = lock_sibling_group(model, found.file_hash, getattr(found, "type", None))
            row = next((r for r in group if r.pk == found.pk), None)
            matching = [r for r in row.refs if _matches(r, entity_type, entity_id)] if row else []
            if not matching:
                continue
            row.refs = [r for r in row.refs if r not in matching]
            counts["refs_removed"] += len(matching)
            fields = ["refs", "updated_at"]
            if row.refs or row.uncollectable_since:
                # Kept too when its bytes may be in use without a claim.
                counts["objects_kept_referenced"] += 1
            else:
                marks.mark(row, subject)
                row.unreferenced_since = row.released_at = timezone.now()
                fields += ["unreferenced_since", "released_at"]
            row.save(update_fields=fields)
            if row.uncollectable_since and not row.refs:
                marks.release_marked(row)  # its uploader was erased: goes now
    for model in media_models():
        # These, and what an earlier attempt could not delete.
        for row in list(marks.marked_rows(model, subject).filter(refs=[])):
            _destroy(row, counts, recheck=Q(refs=[]), strays=strays)
    if marks.undeleted(subject):
        marks.put_off(subject, counts)
        return None
    marks.drop_marks(subject)
    logger.info("cdn: %s %s erased (%s)", entity_type, entity_id, counts)
    return counts


# ── internals ────────────────────────────────────────────────────────


def rows_of_ref(ref: str):
    """Every row over the bytes a ``<prefix>/<hash>`` ref names."""
    model, lookup = _resolve_ref(ref)
    return model.objects.filter(**lookup).order_by("pk")


def rows_of_entity(entity_type: str, entity_id: str):
    """Rows that record a reference to one entity, as read without a lock.

    An erasure is rare and correctness beats a scan: rows carrying no reference
    cannot match, so they are excluded in the database and the remainder is
    matched in Python (JSON containment is not portable across the backends
    this module supports).
    """
    for model in media_models():
        for row in model.objects.exclude(refs=[]).iterator():
            if any(_matches(r, entity_type, entity_id) for r in row.refs or ()):
                yield row


def in_callers_transaction() -> bool:
    """Whether the current transaction is one somebody else commits.

    Then nothing may be unlinked: a rollback brings the row back and not the
    file. The transaction Django's ``TestCase`` wraps a test in does not count,
    as for ``atomic(durable=True)``.
    """
    from django.db import transaction

    return any(
        not getattr(block, "_from_testcase", False)
        for block in transaction.get_connection().atomic_blocks
    )


class Counts(dict):
    """The counts of a receipt; ``removed`` names the media rows for the log."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.removed: list[str] = []


def _zero_counts() -> Counts:
    return Counts(
        objects_removed=0,
        blobs_unlinked=0,
        refs_removed=0,
        refs_stranded=0,
        objects_kept_referenced=0,
        renditions_removed=0,
    )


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

    Two transactions. The first commits ``deleting_since``, from where on no
    claim and no upload uses the row; the second deletes files and row. If it
    fails anywhere, its commit included, the row is left in that state and any
    later call finishes it; a file already gone is no error, provided this
    process sees the storage the files are served from. Otherwise nothing is
    deleted and :class:`~stapel_cdn.gdpr.StorageNotVerified` is raised.

    Same fail-closed rule as the account path: a blob that cannot be unlinked
    keeps its row, because the row is the only record of where the file is —
    deleting it would turn a failed erasure into personal data nobody can
    ever find again.

    Both take the sibling-group lock (``ownership.lock_sibling_group``): an
    upload of the same bytes cannot land between "no sibling holds this blob"
    and the unlink. ``recheck`` is a ``Q`` the row must STILL satisfy when the
    deletion starts (the sweep passes "zero refs and past the cutoff"); a row
    that was claimed or removed in the meantime is left alone and ``False`` is
    returned.

    **Inside a caller's transaction nothing happens yet**: a rollback would
    undo the state and not the unlink. It returns ``False`` and runs, and
    counts, after that transaction has committed.
    """
    from django.db import transaction
    from django.utils import timezone

    from .gdpr import StorageNotVerified
    from .marks import is_marked
    from .ownership import lock_sibling_group
    from .storage_identity import before_deletion

    model, pk = type(row), row.pk
    if in_callers_transaction():
        transaction.on_commit(lambda: _destroy_after_commit(model, pk, recheck, counts))
        return False
    before_deletion(row)
    group = (model, row.file_hash, getattr(row, "type", None))
    rows = model.objects.filter(pk=pk)
    with transaction.atomic():
        lock_sibling_group(*group)
        row = rows.first()
        if row is None:
            return False
        if row.deleting_since is None:
            if recheck is not None and not rows.filter(recheck).exists():
                return False
            try:
                require_served_storage(row)
            except StorageNotVerified:
                if not is_marked(row):
                    raise  # nobody waits for it: it stays as it is, claims included
                # An erasure waits: no claim may land on it until it is finished.
            rows.update(deleting_since=timezone.now())
    with transaction.atomic():
        lock_sibling_group(*group)
        row = rows.first()
        if row is None:
            return False  # another run finished it
        if row.refs and recheck is not None:
            # Only a process of the previous release, which does not know the
            # state, can have claimed it.
            rows.update(deleting_since=None)
            name = row.original.name
            if name and not row.original.storage.exists(name):
                logger.error(
                    "cdn: %s %s was claimed by a process of the previous release after its "
                    "file was deleted; it is referenced by %s and has no original",
                    model.__name__, pk, row.refs,
                )
            return False
        done = finish_deletion(row, strays)
    for key, value in done.items():
        counts[key] += value
    getattr(counts, "removed", []).append(f"{model._meta.model_name} {pk}")
    return True


def finish_deletion(row, strays=None) -> dict:
    """Delete the files and the row of an object whose ``deleting_since`` is
    committed; the counts. The caller holds the group's lock, in a transaction.

    That transaction may be anybody's: rolled back, it leaves a row in the
    state it had, which is the one that may be without files.
    """
    import copy

    from .ownership import shared_binary_exists, siblings_of
    from .renditions import RenditionRemovalFailed, derived_dirs, remove_derived
    from .storage_identity import only_record_of_files
    from .stripping import names_around, same_file

    last = not shared_binary_exists(row)
    # Rows over the same bytes share the directory, not always the file:
    # each upload is stored under the name its client sent. And a host may
    # have rows of its own over paths in it.
    others = names_around(row, derived_dirs(row) if last else [], strays)
    storage, name = row.original.storage, row.original.name
    own_file = bool(name) and not any(same_file(storage, name, other) for other in others)
    if last or own_file or only_record_of_files(row, siblings_of(row)):
        require_served_storage(row)
    copy.copy(row).delete()  # a copy: the instance loses its pk
    renditions = 0
    try:
        if last:
            # Every derived file goes with the original: thumbnails, preview
            # branches, clean copies, the poster (stapel_cdn.renditions).
            renditions = remove_derived(row, keep={*others, name} if own_file else others)
        if own_file:
            _unlink(row, storage, name)
            if last:
                remove_derived(row, keep=others)  # its directory
    except RenditionRemovalFailed as exc:
        raise _incomplete(row, "still has derived files on disk") from exc
    return {
        "objects_removed": 1,
        "renditions_removed": renditions,
        "blobs_unlinked": int(last and own_file),
    }


def require_served_storage(row) -> None:
    """Raise unless this process can tell whether ``row``'s files are gone."""
    from .gdpr import StorageNotVerified
    from .storage_identity import report_held, unverified

    why = unverified(row)
    if why:
        report_held(row, why)
        raise StorageNotVerified(
            f"{type(row).__name__} {row.pk} was not deleted: storage_not_verified ({why}). "
            "This subject is NOT erased."
        )


def _destroy_after_commit(model, pk, recheck, counts) -> None:
    """The deletion :func:`_destroy` put off. Never raises, so that it cannot
    keep other callbacks of that commit from running; a failure is logged and
    leaves the row."""
    from .gdpr import StorageNotVerified

    try:
        row = model.objects.filter(pk=pk).first()
        if row is not None:
            _destroy(row, counts, recheck=recheck)
    except StorageNotVerified:
        pass  # reported; the row waits for a process that sees the storage
    except Exception:
        logger.exception("cdn: %s %s could not be deleted after the commit", model.__name__, pk)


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
    "finish_deletion",
    "require_served_storage",
    "in_callers_transaction",
    "rows_of_entity",
    "rows_of_ref",
]
