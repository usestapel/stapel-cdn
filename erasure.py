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

- **A `file` subject names the bytes, not a person** (its ref is the object's
  identity). It is the order to take one content down whoever uploaded it,
  so every row over those bytes goes and the blob with them. A host that
  asks for this has already dropped its own reference; any reference still
  attached is counted and logged, never silently kept as a reason to
  refuse — the request is about content, and content is what is destroyed.
- **A `recording` / `workspace` subject names an entity**, so the entity's
  reference is dropped from every object that carries it, and an object
  left with no references at all is destroyed if the entity had claimed it in
  its uploader's name. Otherwise nothing says whose file it was and it stays.
  An object another entity is still using keeps serving.

An `account` subject deletes every upload of the account. What a claim that may
be somebody else's still holds stays without anything that names the account,
and the receipt lists it (:func:`disown`).

Every entry point returns a counts mapping and is idempotent: a redelivered
request finds nothing left to remove and receipts zeros.
"""
from __future__ import annotations

import logging
import os
import re
import shutil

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
    every object is destroyed (row + bytes), but one that a claim of unknown
    owner or a holder in ``ERASURE_RETAINED_REFS`` has stays for them without
    its uploader, and is listed under ``not_deleted`` (:func:`disown`).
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
    """Let go of one upload of an erased account; the caller deletes it when
    nothing holds it any more.

    What held it is looked at under the lock:

    * the account's own claims end with the account. Where nobody else's row
      serves the bytes, the ref resolves to nothing from now on: ``cdn.describe``
      does not know it, its URLs answer 404, a page shows a missing picture;
    * an ownerless claim may be somebody else's, and so is one of a holder in
      ``ERASURE_RETAINED_REFS``. Where another row is over the same bytes it has
      that claim as well (``claims.spread``), so this row goes and the bytes stay.
      Where there is none, the row stays for them and stops being the account's:
      no uploader, no private fields, no file name (:func:`make_nameless`). It
      keeps its mark, is listed in the receipt (``marks.not_deleted``), and is
      deleted at once when its last claim goes.
    """
    from django.db import transaction
    from django.utils import timezone

    from . import claims, marks
    from .collection import STAMPS, release
    from .ownership import lock_sibling_group
    from . import video_place

    model = type(row)
    with transaction.atomic():
        group = lock_sibling_group(model, row.file_hash, getattr(row, "type", None))
        row = next((r for r in group if r.pk == row.pk), None)
        if row is None:
            return
        marks.mark(row, subject)
        claims.spread(group)
        if not row.refs:
            return
        others = [
            r for r in group
            if r.pk != row.pk and r.deleting_since is None
            # Any other marked row is about to go itself.
            and (not marks.is_marked(r) or (r.uploaded_by_id is None and r.refs))
        ]
        holding = marks.holding(row)
        fields = ["refs", "declared_claims", *STAMPS, "updated_at"]
        if holding and not others:
            if row.uploaded_by_id is not None and not _free_service_slot(group):
                return  # still theirs and marked: the erasure stays open
            counts["objects_anonymized"] += row.uploaded_by_id is not None
            row.uploaded_by = None
            row.refs = [key for key in row.refs if key in holding]
            # Whoever they named is not the uploader of this row any more.
            row.declared_claims = {k: False for k in claims.declared(row) if k in holding} or None
            private = fields_of_owner(model)
            for field, empty in private.items():
                setattr(row, field, empty)
            copy = video_place.mark_copy(row)
            forget_name(row)
            row.save(update_fields=[
                "refs", "declared_claims", "uploaded_by", *NAME_FIELDS, *private, *copy, "updated_at",
            ])
            nameless = row
        else:
            nameless = None
            if others:
                # The spread left out retained claims in the account's own name,
                # and rows an earlier erasure left for their holders.
                alone = all(marks.is_marked(r) or video_place.is_copy(r) for r in others)
                for other in others:
                    claims.hold_for(other, holding, group)
                    # The public copy of a video is all that is left of the upload.
                    if marks.is_marked(other) or (alone and video_place.is_copy(other)):
                        marks.mark(other, subject)
            else:
                logger.warning(
                    "cdn: %s %s of an erased account is deleted while still referenced (%s); "
                    "the ref no longer resolves for its holder", model.__name__, row.pk,
                    ", ".join(sorted({marks.holder_kind(r) for r in row.refs})),
                )
                counts["refs_stranded"] += len(row.refs)
                # No claim may land on it any more.
                row.deleting_since = timezone.now()
                fields.append("deleting_since")
            row.refs, row.declared_claims = [], None
            release(row, by_owner=True)
            row.save(update_fields=fields)
    if nameless is not None:
        make_nameless(nameless)
        video_place.settle_later(nameless)


#: What a name may keep of the one the client sent.
_EXTENSION = re.compile(r"^\.[A-Za-z0-9]{1,8}$")


def nameless_filename(row) -> str:
    """The name of a file whose uploader is gone: nothing of theirs."""
    extension = os.path.splitext(row.original.name or row.original_filename or "")[1]
    return f"media-{row.pk}{extension.lower() if _EXTENSION.match(extension) else ''}"


def _shown_name(row) -> str:
    """``original_filename`` of a row that is being renamed: an import keeps its own."""
    from .service_imports import is_import

    return row.original_filename if is_import(row) else nameless_filename(row)


#: What :func:`forget_name` writes.
NAME_FIELDS = ("original_filename", "old_name")


def forget_name(row) -> None:
    """Take the client's file name off ``row`` (the caller saves
    :data:`NAME_FIELDS`), and write down that the stored file has it still, so
    that :func:`make_nameless` is done whatever happens to this process."""
    row.original_filename = nameless_filename(row)
    if row.original.name and not row.old_name:
        row.old_name = row.original.name


def is_nameless(row) -> bool:
    """Whether neither the row nor any stored file of it has the client's file name."""
    name = nameless_filename(row)
    stored = os.path.basename(row.original.name or name)
    return (
        not row.old_name
        and row.original_filename == name and stored.casefold() == name.casefold()
    )


def make_nameless(row) -> bool:
    """Give a row without an uploader and its stored file a name of our own; False
    while that is not done (the erasure stays open, ``marks.still_held``).

    Two transactions, so that the row points at a file whatever fails. The first
    copies the file to the new name and commits the row over it, with the old
    stored name in ``old_name``; the second deletes that one and empties the
    column. Any later call goes on from there, ``collect_released`` makes one, and
    a deletion of the row deletes both (:func:`finish_deletion`). Like a deletion it waits
    for the commit of a caller's transaction, and for a process that sees the
    storage.
    """
    from django.db import transaction

    from . import marks
    from .gdpr import StorageNotVerified
    from .storage_identity import before_deletion

    model, pk = type(row), row.pk
    if row.uploaded_by_id is None and is_nameless(row):
        return True
    if in_callers_transaction():
        transaction.on_commit(lambda: _nameless_after_commit(model, pk))
        return False
    before_deletion(row)
    try:
        for step in (_move_to_nameless, _drop_old_name):
            with transaction.atomic():
                row = _locked_nameless(model, pk)
                if row is None:
                    return False
                require_served_storage(row)
                step(row)
                for subject in marks.subjects_of(row):
                    transaction.on_commit(lambda subject=subject: marks.settle(subject))
        return True
    except StorageNotVerified:
        return False  # reported; collect_released finishes it where the files are


def _locked_nameless(model, pk):
    """The row under its group's lock, or None when it is gone, going or somebody's."""
    from .ownership import lock_sibling_group

    row = model.objects.filter(pk=pk).first()
    if row is None:
        return None
    group = lock_sibling_group(model, row.file_hash, getattr(row, "type", None))
    return next((
        r for r in group
        if r.pk == pk and r.uploaded_by_id is None and r.deleting_since is None
    ), None)


def _move_to_nameless(row) -> None:
    from django.utils import timezone

    from .storage import is_there
    from .stripping import names_in_use

    storage, old, filename = row.original.storage, row.original.name, nameless_filename(row)
    directory, stored = os.path.split(old or "")
    if stored.casefold() in ("", filename.casefold()):
        return
    new = f"{directory}/{filename}" if directory else filename
    if names_in_use(storage, [new], besides=[row]):
        raise _incomplete(row, f"cannot be renamed: {filename} is taken")
    if row.old_name and row.old_name != old:
        _unlink_old_name(row)  # the original was replaced since
    try:
        if is_there(storage, old):
            _copy(storage, old, new)
    except Exception as exc:  # noqa: BLE001 - whatever a storage backend raises
        raise _incomplete(row, "could not be renamed") from exc
    type(row).objects.filter(pk=row.pk).update(
        original=new, original_filename=_shown_name(row), old_name=old, updated_at=timezone.now(),
    )


def _drop_old_name(row) -> None:
    from django.utils import timezone

    from .models import Video
    from .ownership import siblings_of
    from .video_place import remove_rowless_trees

    filename = nameless_filename(row)
    _unlink_old_name(row)
    if isinstance(row, Video):  # it may be the old name of a move to the other tree
        remove_rowless_trees(row.file_hash, [row, *siblings_of(row)], done=row.pk)
    type(row).objects.filter(pk=row.pk).update(
        original_filename=_shown_name(row), file_extension=os.path.splitext(filename)[1],
        old_name=None, updated_at=timezone.now(), **fields_of_owner(type(row)),
    )


def _unlink_old_name(row, *, goes: bool = False) -> None:
    """Delete the file ``row.old_name`` unless it is somebody else's upload too.
    The caller holds the group's lock. Of a video that stays (``goes`` is False) the
    file under its name is read back first."""
    from .models import Video
    from .storage import is_there
    from .stripping import names_in_use
    from .video_place import require_whole

    storage, old = row.original.storage, row.old_name
    if not old or old.casefold() == (row.original.name or "").casefold():
        return
    try:
        there = is_there(storage, old)
    except Exception as exc:  # noqa: BLE001 - whatever a storage backend raises
        raise _incomplete(row, "may still have its old name") from exc
    if there and not names_in_use(storage, [old], besides=[row]):
        if isinstance(row, Video) and not goes:
            require_whole(row, storage.size(old))
        _unlink(row, storage, old)


def _nameless_after_commit(model, pk) -> None:
    """:func:`make_nameless`, put off. Never raises, as :func:`_destroy_after_commit`."""
    try:
        row = model.objects.filter(pk=pk, uploaded_by__isnull=True).first()
        if row is not None:
            make_nameless(row)
    except Exception:
        logger.exception("cdn: %s %s keeps its file name; its erasure stays open", model.__name__, pk)


def _copy(storage, old: str, new: str) -> None:
    """``old`` under the name ``new`` as well, replacing what an interrupted run
    left there. Raises unless the whole file is there afterwards. The directory and
    the file have the permissions ``storage`` gives: a file that has others is copied,
    since all links of one file share them."""
    from .storage import store_beside

    try:
        source, target = storage.path(old), storage.path(new)
    except NotImplementedError:  # no local files: S3 and its like
        if storage.exists(new):
            storage.delete(new)
        with storage.open(old, "rb") as content:
            saved = storage.save(new, content)
        if saved != new:  # a storage that never overwrites
            storage.delete(saved)
            raise OSError("the storage saved the copy under another name") from None
        if storage.size(new) != storage.size(old):
            raise OSError("the copy is incomplete") from None
        return
    if os.path.exists(target) and os.path.samefile(source, target):
        return  # renaming one link over the other would leave both
    temporary = store_beside(storage, new)
    if os.stat(source).st_mode == os.stat(temporary).st_mode:
        os.unlink(temporary)
        try:
            os.link(source, temporary)
        except OSError:  # another volume, or one without links
            temporary = store_beside(storage, new)
    if not os.path.samefile(source, temporary):
        shutil.copyfile(source, temporary)
    os.replace(temporary, target)


def _free_service_slot(group) -> bool:
    """Whether a row of the locked ``group`` can lose its owner: the database
    allows one ownerless row per content, of videos one public copy. One that is being
    deleted is finished here; False when that does not work out now."""
    from django.db import transaction

    from .gdpr import MediaErasureIncomplete
    from .models import Video
    from .video_place import is_copy

    for row in group:
        if is_copy(row) if isinstance(row, Video) else row.uploaded_by_id is None:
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
            row.refs, row.declared_claims = [], None
            row.unreferenced_since = row.released_at = timezone.now()
            row.save(update_fields=[
                "refs", "declared_claims", "unreferenced_since", "released_at", "updated_at",
            ])
    for row in rows:
        _destroy(row, counts, recheck=Q(refs=[]))
    if rows_of_ref(ref).exists():
        marks.put_off(subject, counts)
        return None
    logger.info("cdn: media ref %s erased (%s)", ref, counts)
    return counts


def erase_entity(entity_type: str, entity_id: str) -> dict | None:
    """Drop an entity's references everywhere, and destroy the files it was the
    last holder of and had claimed in their uploader's name.

    A file it held without saying whose it is (``claims``: an ownerless claim)
    loses the reference and stays; ``cdn_audit_claims`` counts it.

    The reverse lookup is the ``refs`` list itself: a key is
    ``<service>/<entity_type>/<entity_id>``, so every service's reference to
    this entity matches, whichever module wrote it. The references are edited
    on the locked row, so a claim that lands meanwhile is neither lost nor its
    file deleted. ``None``: files are left, see :func:`erase_account`.
    """
    from django.db import transaction
    from django.db.models import Q
    from django.utils import timezone

    from . import claims, marks, video_place
    from .collection import STAMPS, release
    from .ownership import lock_contents, lock_sibling_group
    from .stripping import StrayNames

    counts, strays = _zero_counts(), StrayNames()
    subject = marks.subject_name(entity_type, entity_id)
    contents = dict.fromkeys(
        (type(row), row.file_hash, getattr(row, "type", None))
        for row in rows_of_entity(entity_type, entity_id)
    )
    if in_callers_transaction():  # it keeps every lock until its end
        for model in media_models():
            lock_contents(model, [file_hash for m, file_hash, _type in contents if m is model])
    for content in contents:
        with transaction.atomic():
            group = lock_sibling_group(*content)
            claims.spread(group)
            gone = set()
            for row in group:
                matching = [r for r in row.refs or [] if _matches(r, entity_type, entity_id)]
                if not matching:
                    continue
                gone.update(matching)
                proven = all(claims.is_proven(row, key) for key in matching)
                flags = claims.declared(row)
                row.refs = [r for r in row.refs if r not in matching]
                row.declared_claims = {k: v for k, v in flags.items() if k not in matching} or None
                fields = ["refs", "declared_claims", "updated_at"]
                goes = proven and not row.refs and not row.uncollectable_since
                if goes:
                    marks.mark(row, subject)
                    row.unreferenced_since = row.released_at = timezone.now()
                    fields += ["unreferenced_since", "released_at"]
                else:
                    counts["objects_kept_referenced"] += 1
                    if not row.refs:
                        release(row, by_owner=False)
                        fields += STAMPS
                row.save(update_fields=fields)
                video_place.settle_later(row)
                if not goes and not row.refs:
                    marks.release_marked(row)  # its uploader was erased: goes now
            counts["refs_removed"] += len(gone)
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


def fields_of_owner(model) -> dict:
    """The columns of ``model`` that go with the uploader, and what an empty one holds."""
    return {
        **dict.fromkeys(getattr(model, "PRIVATE_FIELDS", ())),
        **dict.fromkeys(getattr(model, "OWNER_TEXT_FIELDS", ()), ""),
    }


def clear_private_fields_of_owner(user_id) -> int:
    """Clear every :func:`fields_of_owner` column on the media ``user_id`` uploaded.

    Rows that keep a file after their owner is gone (``uploaded_by`` is
    ``SET_NULL``) must not keep what the file carried about that owner: once
    the link is cut no later erasure can find them. One ``UPDATE`` per field
    and model, no ``save()``; returns the number of rows changed.
    """
    cleared = 0
    for model in media_models():
        for field, empty in fields_of_owner(model).items():
            cleared += model.objects.filter(uploaded_by_id=user_id).exclude(
                **({f"{field}__isnull": True} if empty is None else {field: empty})
            ).update(**{field: empty})
    return cleared


def clear_private_fields_on_user_delete(sender, instance, **kwargs) -> None:
    """``pre_delete`` receiver for the user model (connected in ``apps.ready``).

    Deleting a user directly (admin "delete user", ``user.delete()``, a
    queryset ``delete()``) bypasses the GDPR providers; ``SET_NULL`` then
    leaves the rows ownerless with their private fields and file names intact.
    Runs inside the delete's transaction, before Django nulls ``uploaded_by``; the
    stored files are renamed after it (:func:`make_nameless`). The files stay: it
    is no erasure, and only what was declared before says whether they were still
    the uploader's to delete (``claims``). A raw SQL
    delete or ``QuerySet._raw_delete`` sends no signal and is not covered.
    """
    from django.contrib.auth import get_user_model
    from django.db import transaction

    if not isinstance(instance, get_user_model()._meta.concrete_model) or instance.pk is None:
        return
    cleared = clear_private_fields_of_owner(instance.pk)
    for model in media_models():
        for row in model.objects.filter(uploaded_by_id=instance.pk).order_by("pk"):
            forget_name(row)
            row.save(update_fields=[*NAME_FIELDS, "updated_at"])
            transaction.on_commit(lambda model=model, pk=row.pk: _nameless_after_commit(model, pk))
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

    from .claims import spread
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
        locked = lock_sibling_group(*group)
        row = rows.first()
        if row is None:
            return False
        if row.deleting_since is None:
            # An ownerless claim recorded on another row only, by an earlier
            # release, holds this one: from here on it is on this one too.
            spread(locked)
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

    from .models import Video
    from .ownership import shared_binary_exists, siblings_of
    from .renditions import RenditionRemovalFailed, derived_dirs, remove_derived
    from .storage_identity import only_record_of_files
    from .stripping import names_around, same_file
    from .video_place import remove_rowless_trees

    last = not shared_binary_exists(row)
    # Rows over the same bytes share the directory, not always the file:
    # each upload is stored under the name its client sent. And a host may
    # have rows of its own over paths in it.
    others = names_around(row, derived_dirs(row) if last else [], strays)
    storage, name = row.original.storage, row.original.name
    own_file = bool(name) and not any(same_file(storage, name, other) for other in others)
    if last or own_file or row.old_name or only_record_of_files(row, siblings_of(row)):
        require_served_storage(row)
    copy.copy(row).delete()  # a copy: the instance loses its pk
    renditions = 0
    try:
        if last:
            # Every derived file goes with the original: thumbnails, preview
            # branches, clean copies, the poster (stapel_cdn.renditions).
            keep = {*others, *([name] if own_file else ()), *filter(None, [row.old_name])}
            renditions = remove_derived(row, keep=keep)
        _unlink_old_name(row, goes=True)  # a renaming that was not finished
        if own_file:
            _unlink(row, storage, name)
            if last:
                remove_derived(row, keep=others)  # its directory
        if not last and isinstance(row, Video):
            # The rows that stay may all be in the other tree.
            renditions += remove_rowless_trees(row.file_hash, list(siblings_of(row)), goes=True)
    except RenditionRemovalFailed as exc:
        raise _incomplete(row, "still has derived files on disk") from exc
    return {
        "objects_removed": 1,
        "renditions_removed": renditions,
        "blobs_unlinked": int(last and own_file),
    }


def drop_folded(row) -> None:
    """Delete a row another one stands for (``actions._carry_media``) and, after the
    commit, the files of it that no row names."""
    import copy

    from django.db import transaction

    folded = copy.copy(row)
    row.delete()

    def run():
        from .models import Video
        from .ownership import lock_sibling_group
        from .storage import is_there
        from .storage_identity import before_deletion
        from .stripping import names_in_use
        from .video_place import remove_rowless_trees, require_proven_whole

        try:
            with transaction.atomic():
                rows = lock_sibling_group(
                    type(folded), folded.file_hash, getattr(folded, "type", None)
                )
                before_deletion(folded)
                require_served_storage(folded)
                storage = folded.original.storage
                for name in filter(None, (folded.old_name, folded.original.name)):
                    if is_there(storage, name) and not names_in_use(storage, [name]):
                        if isinstance(folded, Video):
                            require_proven_whole(rows, storage.size(name))
                        _unlink(folded, storage, name)
                if isinstance(folded, Video):
                    remove_rowless_trees(folded.file_hash, rows)
        except Exception:  # noqa: BLE001 - must not stop the other callbacks
            logger.exception(
                "cdn: files of a merged %s are left; cdn_audit_orphans lists them",
                type(folded).__name__,
            )

    transaction.on_commit(run)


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
    from .storage import is_there

    try:
        storage.delete(name)
        survived = is_there(storage, name)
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
    "forget_name",
    "make_nameless",
    "erase_account",
    "erase_entity",
    "erase_file",
    "finish_deletion",
    "require_served_storage",
    "in_callers_transaction",
    "rows_of_entity",
    "rows_of_ref",
]
