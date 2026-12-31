"""Who may see, reuse and keep a stored object.

Every intake path in this module is content-addressed: the SHA-256 of the
bytes is the identity of the object, and the same bytes uploaded twice are the
same object. That is a good storage property and a bad *authorization*
property, because "have these bytes been seen before?" is a question the
uploader is not entitled to ask about anybody else's bytes. A hash lookup
keyed on content alone turns every upload endpoint into an equality oracle
over the whole deployment — a caller who can guess or obtain a file learns
whether some other principal holds it, and gets that principal's row
(identifier, original filename, reference list, timestamps) in the response.

So a lookup answers only for the objects the calling principal already owns,
whatever ``DEDUP_SCOPE`` says. Identical bytes held by two principals are two
rows over one content-addressed blob — see :func:`shared_binary_exists` for
the refcount discipline that keeps one owner's deletion from unlinking bytes
the other one is still serving.

The second half of ownership is *how much* of it one principal may accumulate.
With a free-to-mint identity, "authenticated upload" and "open file hosting"
are the same sentence unless something counts, so the intake paths ask
:func:`quota_exceeded` before they create a row.
"""
from __future__ import annotations

import os

from django.db.models import Q, Sum

from .conf import DEFAULTS, cdn_settings

#: A hash lookup matches only objects the calling principal owns.
SCOPE_OWNER = "owner"
#: Accepted and the same as ``owner`` since 0.37: every uploader gets a row of
#: their own (``checks.W006``).
SCOPE_GLOBAL = "global"

VALID_DEDUP_SCOPES = (SCOPE_OWNER, SCOPE_GLOBAL)

#: The one way to switch a per-owner ceiling off, spelled out.
QUOTA_UNLIMITED = "unlimited"

#: Settings keys holding a per-owner ceiling.
QUOTA_CEILING_KEYS = ("MAX_OBJECTS_PER_OWNER", "MAX_BYTES_PER_OWNER")

def _owned_models():
    """Models an owner's quota is counted across.

    ``Audio`` joined in 0.21.0, in the same release that gave it an HTTP
    intake (``views.AudioUploadView``). A model with an upload endpoint and
    no row here is a hole in the ceiling, not a smaller ceiling: its bytes
    are stored, served and GDPR-erased like everything else, but they count
    towards nothing, so an owner at its quota across images, videos and
    files could keep uploading voice messages forever. The quota is over an
    owner's *storage*, not over one medium of it.
    """
    from .models import Audio, File, Image, Video

    return (Image, Video, File, Audio)


def dedup_scope() -> str:
    """Configured dedup scope, normalised. Unknown values fall back to owner.

    Failing closed on a typo is the whole point: a misspelt scope must not
    silently reopen the cross-principal lookup. ``checks.W005`` reports the
    typo so it is fixed rather than tolerated.
    """
    value = str(cdn_settings.DEDUP_SCOPE or "").strip().lower()
    return value if value in VALID_DEDUP_SCOPES else SCOPE_OWNER


def owner_id(principal) -> int | None:
    """Primary key of a principal, or None when there is no identified one.

    ``AnonymousUser`` and anything else without a primary key answer None here
    — they are not *an* owner, so they can neither own nor inherit anything,
    and :func:`quota_exceeded` refuses rather than exempts them.
    """
    pk = getattr(principal, "pk", None)
    if pk is None or not getattr(principal, "is_authenticated", True):
        return None
    return pk


def dedup_scope_q(principal) -> Q:
    """Queryset filter confining a content-hash lookup to what ``principal`` may see.

    The principal's own rows, under either ``DEDUP_SCOPE``. A caller with no
    identity matches nothing at all rather than falling through to the
    service-owned rows that ``cdn.import_from_url`` writes with
    ``uploaded_by=None``.
    """
    pk = owner_id(principal)
    if pk is None:
        return Q(pk__in=[])
    return Q(uploaded_by_id=pk)


def service_scope_q() -> Q:
    """Dedup scope for the service-owned pool (``uploaded_by IS NULL``).

    ``cdn.import_from_url`` runs on behalf of an opaque caller id with no user
    row behind it. Its pool is its own: it neither reads nor is read by any
    end user's objects, under either ``DEDUP_SCOPE``.
    """
    return Q(uploaded_by__isnull=True)


def shared_binary_exists(instance) -> bool:
    """Whether another row still points at ``instance``'s content-addressed blob.

    Two principals holding identical bytes share one path under
    ``<type>/<hash>/``. Unlinking on the first delete would silently break the
    object the other one is still serving, so deletion asks this first.
    """
    return siblings_of(instance).exists()


def siblings_of(instance):
    """The other rows over ``instance``'s content-addressed blob."""
    model = type(instance)
    siblings = model.objects.filter(file_hash=instance.file_hash).exclude(pk=instance.pk)
    if hasattr(instance, "type"):
        siblings = siblings.filter(type=instance.type)
    return siblings


def still_there(row):
    """``row`` for a caller about to reuse it instead of storing the bytes again.

    A released object may be past its grace period, with the collector about to
    delete it before the new claim arrives, so reusing it restarts the clock.
    None when it was deleted meanwhile: the caller then stores it like new.
    None as well for one whose deletion has started: its files may be gone, and
    :func:`create_media` finishes that before it stores the bytes.
    An object nothing ever claimed is returned as it is.
    """
    from django.utils import timezone

    if row is not None and row.deleting_since is not None:
        return None
    if row is None or row.refs or row.released_at is None:
        return row
    kept = type(row).objects.filter(pk=row.pk, deleting_since__isnull=True).update(unreferenced_since=timezone.now())
    return row if kept else None


def adopt_left_behind(row):
    """``row`` of the service pool for an import of the same bytes.

    What an erased account left with a holder has no uploader either, nor has the
    upload of an account whose user row was deleted directly. From here on the
    service has these bytes itself, so the row is an import (``service_imports``),
    the client's file name goes, and the erasures that listed it no longer do.
    None when it was deleted meanwhile.
    """
    from django.db import transaction

    from . import erasure, marks
    from .collection import STAMPS, looks_never_claimed, release
    from .service_imports import import_name, is_import

    if row is None:
        return None
    if marks.is_marked(row):
        if row.refs and not marks.try_nameless(row):
            return row
    elif is_import(row):
        return row
    model = type(row)
    with transaction.atomic():
        group = lock_sibling_group(model, row.file_hash, getattr(row, "type", None))
        row = next((r for r in group if r.pk == row.pk), None)
        if row is None or row.deleting_since is not None:
            return None
        subjects = marks.subjects_of(row)
        if subjects and not row.refs:
            return None  # on its way out: create_media stores the bytes again
        marks.unmark(row)
        if not is_import(row):
            if not erasure.is_nameless(row):
                erasure.forget_name(row)
            extension = os.path.splitext(erasure.nameless_filename(row))[1]
            row.original_filename = import_name(row.file_hash, extension)
            untouched = row.unreferenced_since is not None and looks_never_claimed(row)
            if not row.refs and not untouched:  # its last claim has gone already
                release(row, by_owner=False)
            row.save(update_fields=[*erasure.NAME_FIELDS, *STAMPS, "updated_at"])
        if row.old_name:
            transaction.on_commit(lambda: erasure._nameless_after_commit(model, row.pk))
        for subject in subjects:
            transaction.on_commit(lambda subject=subject: marks.settle(subject))
    return model.objects.filter(pk=row.pk).first()  # its file may have another name now


def lock_all(qs) -> list:
    """The rows of ``qs``, locked in primary-key order. Postgres answers with those
    there were when it began to wait for a lock. When another one was committed
    meanwhile, the locks are given back and taken again: its key may be the lowest."""
    from django.db import connections, transaction

    qs = qs.order_by("pk")
    if not connections[qs.db].features.has_select_for_update:
        return list(qs)
    while True:
        with transaction.atomic(using=qs.db):
            rows = list(qs.select_for_update())
            if not qs.exclude(pk__in=[row.pk for row in rows]).exists():
                return rows
            transaction.set_rollback(True, using=qs.db)  # to the savepoint


def lock_contents(model, hashes) -> None:
    """Take every content of ``hashes`` that has rows, for a transaction that goes on
    with them one by one: in the order of their rows, as ``cdn.refs_sync`` does."""
    lock_all(model.objects.filter(file_hash__in=hashes))


def lock_sibling_group(model, file_hash: str, type: str | None = None) -> list:
    """Take one content for this transaction; the rows over it, in primary-key order.

    Rows of one ``(model, type, file_hash)`` group share a single path on
    disk and the storage overwrites in place, so "does another row still hold
    these bytes?" is only a stable answer while nobody can add or remove a
    sibling. The sweep's unlink and every upload that writes the group's blob
    take this first. Must run inside ``transaction.atomic()``; plain reading on
    SQLite, which serialises writers anyway.

    Without a row there is nothing to lock. The content is then held by its place
    for an ownerless row, of a video for its public copy, which the database gives out
    once (``cdn_*_hash_service_unique``, ``cdn_video_public_copy_unique``): a row is put there and taken away, and until
    this transaction ends whoever else does that waits. Not while there are rows:
    who holds those may need the place (``video_place.ensure_copy``).
    """
    from django.db import IntegrityError, connections, transaction
    from django.utils import timezone

    which = {"file_hash": file_hash} if type is None else {"file_hash": file_hash, "type": type}
    qs = model.objects.filter(**which)
    group = lock_all(qs)
    if not connections[qs.db].features.has_select_for_update:
        return group
    if model._meta.model_name == "video":
        which["public_copy_since"] = timezone.now()
    while not group:
        try:
            with transaction.atomic(using=qs.db):
                # Neither sends a signal: no other code is to see this row.
                place = model.objects.using(qs.db).bulk_create([model(**which, original_size=0)])[0]
                qs.filter(pk=place.pk)._raw_delete(qs.db)
                if not qs.exists():
                    return []
                transaction.set_rollback(True, using=qs.db)  # somebody was first: their rows, not the place
        except IntegrityError:
            pass  # another row has the place meanwhile
        group = lock_all(qs)
    return group


def create_media(model, **fields):
    """``model.objects.create(**fields)`` under the sibling-group lock.

    The create-or-reuse path of every upload: the file write and the row
    insert happen while the group is locked, so a sweep that is deciding
    whether to unlink the shared blob either finishes first (the upload then
    rewrites the bytes) or sees the new row and keeps the file. A row of the
    same owner whose deletion was interrupted is finished first; it would
    violate the unique constraint. The ownerless claims on these bytes hold the
    new row too (``claims.spread``).
    """
    from django.db import IntegrityError, transaction

    from .claims import spread
    from .erasure import finish_deletion
    from .video_place import is_copy

    owner = getattr(fields.get("uploaded_by"), "pk", None)  # None: the service pool
    try:
        with transaction.atomic():
            group = lock_sibling_group(model, fields["file_hash"], fields.get("type"))
            for row in group:
                if row.uploaded_by_id != owner or is_copy(row):
                    continue
                if row.deleting_since is None:  # as the database says it, before a file is written
                    raise IntegrityError("the owner has a row over these bytes")
                if not row.refs:
                    finish_deletion(row)
            created = model.objects.create(**fields)
            spread([*group, created])
            return created
    except IntegrityError:
        # Two identical uploads at the same moment: the other one won the
        # unique (hash, type, owner) constraint. Same answer as the dedup
        # path -- hand back the row that exists.
        lookup = {k: fields[k] for k in ("file_hash", "type", "uploaded_by") if k in fields}
        if owner is None and model._meta.model_name == "video":
            lookup["public_copy_since"] = None
        existing = model.objects.filter(**lookup).first()
        if existing is None or existing.deleting_since:
            raise
        upload = fields.get("original")
        if getattr(upload, "_stapel_sanitized", False):
            from .stripping import bind_upload, needs_strip

            if needs_strip(existing, upload):
                existing = bind_upload(existing, upload)
                if existing is None:
                    raise  # deleted meanwhile
        return existing


def owner_usage(principal) -> tuple[int, int]:
    """``(objects, bytes)`` currently stored for ``principal`` across all media."""
    pk = owner_id(principal)
    if pk is None:
        return (0, 0)
    objects = 0
    total = 0
    for model in _owned_models():
        qs = model.objects.filter(uploaded_by_id=pk)
        objects += qs.count()
        total += qs.aggregate(total=Sum("original_size"))["total"] or 0
    return (objects, total)


def quota_ceiling(key: str) -> int | None:
    """Resolve one per-owner ceiling from settings. ``None`` means no ceiling.

    Switching a ceiling off has to be *said*: the value ``"unlimited"``, and
    nothing else, does it. The previous rule was ``int(setting or 0)`` with 0
    meaning unbounded, so ``0``, ``None``, ``""`` and a missing key all landed
    on "no ceiling" — three of the four by accident rather than by intent. A
    storage ceiling that removes itself on a typo, an empty environment
    variable or a refactor that drops a key is not a ceiling.

    So anything that is neither ``"unlimited"`` nor a positive whole number
    falls back to the shipped default, which is the safe direction, and
    ``checks.W007`` names the value at boot so it is fixed rather than
    silently absorbed.
    """
    raw = getattr(cdn_settings, key)
    if isinstance(raw, str) and raw.strip().lower() == QUOTA_UNLIMITED:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return int(DEFAULTS[key])
    return value if value > 0 else int(DEFAULTS[key])


def quota_exceeded(principal, incoming_bytes: int = 0) -> dict | None:
    """Report which per-owner ceiling ``incoming_bytes`` would cross, if any.

    Returns ``None`` when the upload fits, otherwise a detail dict naming the
    limit — the intake path turns that into a 403 the caller can act on
    (delete something) instead of an opaque refusal.

    A principal the quota cannot attribute an object to is **refused**, not
    exempted. It used to return ``None`` here on the reasoning that such a
    caller "has no usage to bound" — which is true, and is exactly the
    problem: with nothing to count against it, its ceiling is infinite, so the
    one caller the quota cannot measure was the one caller it did not bound.
    Storing bytes nobody can be billed, quota'd or GDPR-erased for is not a
    thing this module should do quietly, so the ceilings being configured at
    all is enough to require an owner.
    """
    max_objects = quota_ceiling("MAX_OBJECTS_PER_OWNER")
    max_bytes = quota_ceiling("MAX_BYTES_PER_OWNER")
    if max_objects is None and max_bytes is None:
        return None
    if owner_id(principal) is None:
        return {"limit": "owner", "max": 0, "used": 0}

    objects, used = owner_usage(principal)
    if max_objects and objects + 1 > max_objects:
        return {"limit": "objects", "max": max_objects, "used": objects}
    if max_bytes and used + int(incoming_bytes or 0) > max_bytes:
        return {"limit": "bytes", "max": max_bytes, "used": used}
    return None


__all__ = [
    "adopt_left_behind",
    "QUOTA_CEILING_KEYS",
    "QUOTA_UNLIMITED",
    "SCOPE_GLOBAL",
    "SCOPE_OWNER",
    "VALID_DEDUP_SCOPES",
    "dedup_scope",
    "dedup_scope_q",
    "owner_id",
    "owner_usage",
    "quota_ceiling",
    "quota_exceeded",
    "service_scope_q",
    "shared_binary_exists",
    "still_there",
]
