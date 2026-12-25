"""What an erasure still has to delete, and the receipt that follows.

Two things keep an erasure from deleting a file when it is asked to:

* other content still points at it. The holder (a chat message, a listing)
  releases its reference on its own schedule, often after the media owner was
  asked;
* it runs inside a transaction it does not own (core's comm handler). A file
  unlinked there is gone even when that transaction rolls back and the row
  returns, so files are deleted after the commit.

Either way the erasure leaves a mark (:class:`~stapel_cdn.models.ErasedUpload`)
on the row, and

* the object is deleted the moment nothing references it, with no grace period
  and no scheduled task (:func:`delete_if_unreferenced`);
* the erasure stays open until nothing of the subject is left
  (:func:`remains`), and is then receipted from here (:func:`settle`) for
  every request that was waiting (:class:`~stapel_cdn.models.PendingErasure`).

A mark names its subject by a digest under a salt kept in the database
(:class:`~stapel_cdn.models.ErasureSalt`), not by id: a row whose
``uploaded_by`` was cut must not say in another column whose it was. The salt
does not depend on ``SECRET_KEY``, so rotating the key loses no mark.
"""
from __future__ import annotations

import logging
from collections import Counter
from contextvars import ContextVar

from django.db import transaction

logger = logging.getLogger(__name__)

SUBJECT_ACCOUNT = "account"


#: ``(subject, counts)`` of the erasure that last ended without an answer here;
#: read by :func:`note_open_request`, which runs next in the same delivery.
_put_off: ContextVar = ContextVar("stapel_cdn_erasure_put_off", default=None)


#: In ``PendingErasure.counts``: the media rows deleted so far, for the log line.
#: Not part of a receipt.
REMOVED = "removed"
#: At most so many of them are named.
NAMED = 50


def _named(rows) -> list[str]:
    return list(rows)[:NAMED]


def put_off(subject: str, counts: dict) -> None:
    _put_off.set((subject, counts))


def kind_of(model) -> str:
    """``image`` / ``video`` / ``file`` / ``audio``."""
    return model._meta.model_name


class ErasureSaltMissing(RuntimeError):
    """The salt row is gone while erasures are open.

    Under a new salt their marks would not be found and an erasure would be
    reported done over files that are still there, so none is created.
    """


def _salt() -> str:
    """The stored salt; created only while nothing was named under one."""
    import secrets

    from .models import ErasedUpload, ErasureSalt, PendingErasure

    stored = ErasureSalt.objects.filter(pk=1)
    row = stored.first()
    if row is None and (ErasedUpload.objects.exists() or PendingErasure.objects.exists()):
        row = stored.first()  # another process may just have created both
        if row is None:
            raise ErasureSaltMissing(
                "cdn_erasure_salt is empty but cdn_erased_upload or cdn_pending_erasure is "
                "not: open erasures cannot be found again. No erasure is answered until the "
                "salt row (id 1) is restored from a backup; see Known limits in CHANGELOG 0.36.0."
            )
    if row is None:
        row, _ = ErasureSalt.objects.get_or_create(
            pk=1, defaults={"salt": secrets.token_hex(32)}
        )
    return row.salt


def subject_name(subject_type: str, subject_key) -> str:
    """The stored name of one subject: HMAC-SHA256 under the stored salt."""
    import hashlib
    import hmac

    salt = _salt()
    text = f"{subject_type}:{normalised_key(subject_type, subject_key)}"
    return hmac.new(salt.encode(), text.encode(), hashlib.sha256).hexdigest()


def normalised_key(subject_type: str, subject_key) -> str:
    """One spelling per subject. Raises for a key that cannot name an account."""
    if subject_type != SUBJECT_ACCOUNT:
        return str(subject_key)
    from django.contrib.auth import get_user_model

    return str(get_user_model()._meta.pk.to_python(subject_key))


def account_pseudonym(user_id) -> str:
    """:func:`subject_name` of an account, whatever type its id came as."""
    return subject_name(SUBJECT_ACCOUNT, user_id)


def mark(row, subject: str) -> None:
    from .models import ErasedUpload

    ErasedUpload.objects.get_or_create(kind=kind_of(type(row)), object_id=row.pk, subject=subject)


def is_marked(row) -> bool:
    return bool(subjects_of(row))


def drop_marks(subject: str) -> None:
    """Forget the marks of one subject; the rows stay."""
    from .models import ErasedUpload

    ErasedUpload.objects.filter(subject=subject).delete()


def subjects_of(row) -> list[str]:
    from .models import ErasedUpload

    return list(
        ErasedUpload.objects.filter(kind=kind_of(type(row)), object_id=row.pk)
        .values_list("subject", flat=True)
    )


def carry(source, target) -> None:
    """Put ``source``'s marks on ``target``, a row that took over its bytes."""
    for subject in subjects_of(source):
        mark(target, subject)


def marked_rows(model, subject: str | None = None):
    """Rows of ``model`` that carry a mark (of ``subject``, when given)."""
    from .models import ErasedUpload

    marks = ErasedUpload.objects.filter(kind=kind_of(model))
    if subject is not None:
        marks = marks.filter(subject=subject)
    return model.objects.filter(pk__in=marks.values("object_id"))


# -- what still holds an erased subject's bytes ----------------------------


def retained_holders() -> frozenset[str]:
    """``STAPEL_CDN["ERASURE_RETAINED_REFS"]`` as ``<service>/<entity_type>``."""
    from .conf import cdn_settings

    return frozenset(
        v for v in as_entries(cdn_settings.ERASURE_RETAINED_REFS) if is_holder_kind(v)
    )


def as_entries(raw) -> tuple:
    """The setting's entries, whatever a host wrote; ``checks.W025`` names bad ones."""
    if raw is None or raw == "":
        return ()
    return tuple(raw) if isinstance(raw, (list, tuple, set, frozenset)) else (raw,)


def is_holder_kind(value) -> bool:
    return isinstance(value, str) and value.count("/") == 1 and all(value.split("/"))


def holder_kind(ref_key) -> str:
    return "/".join(str(ref_key).split("/")[:2])


def still_held(subject: str) -> tuple[int, int, Counter]:
    """``(open, retained, holders)`` for the marked objects of one subject.

    ``open`` objects keep the erasure from completing: they are referenced by
    something that has not released them, or wait for a commit or another try
    at their files (``holders`` counts them per ``<service>/<entity_type>``,
    the latter as ``"none"``). ``retained`` ones are referenced by a holder the host declared
    in ``ERASURE_RETAINED_REFS``.
    """
    from .erasure import media_models

    allowed = retained_holders()
    open_, retained, holders = 0, 0, Counter()
    for model in media_models():
        for refs in marked_rows(model, subject).values_list("refs", flat=True):
            kinds = {holder_kind(r) for r in refs or ()}
            if kinds & allowed:
                retained += 1
                continue
            open_ += 1
            holders.update(kinds or {"none"})
    return open_, retained, holders


def remains(subject_type: str, subject_key, subject: str) -> tuple[int, int, Counter]:
    """:func:`still_held` for any subject, plus what carries no mark: an upload
    that landed while its account was being erased, a new row over an erased
    file. Read last, after every deletion."""
    from .erasure import media_models, rows_of_entity, rows_of_ref

    if subject_type == SUBJECT_ACCOUNT:
        open_, retained, holders = still_held(subject)
        owned = sum(
            m.objects.filter(uploaded_by_id=subject_key)
            .exclude(pk__in=marked_rows(m, subject).values("pk")).count()
            for m in media_models()
        )
        if owned:
            holders["uploaded meanwhile"] = owned
        return open_ + owned, retained, holders
    if subject_type == "file":
        count = rows_of_ref(subject_key).count()
        return count, 0, Counter({"file": count} if count else {})
    # A recording or a workspace: only what it was the last holder of is its
    # own. A marked row that something else claimed meanwhile is not.
    due = sum(marked_rows(m, subject).filter(refs=[]).count() for m in media_models())
    naming = sum(1 for _ in rows_of_entity(subject_type, subject_key))
    return due + naming, 0, Counter({"none": due + naming} if due + naming else {})


def undeleted(subject: str) -> int:
    """Marked objects nothing references: due, and still there."""
    from .erasure import media_models

    return sum(marked_rows(m, subject).filter(refs=[]).count() for m in media_models())


# -- deletion on the last release ------------------------------------------


def release_marked(row) -> None:
    """Schedule the deletion of ``row`` if an erased account uploaded it. Call
    in the transaction that removed its last reference: the file goes after
    the commit, so a release that is rolled back loses nothing."""
    if subjects_of(row):
        model, pk = type(row), row.pk
        transaction.on_commit(lambda: delete_if_unreferenced(model, pk))


def delete_if_unreferenced(model, pk) -> bool:
    """Delete one object unless it was referenced again meanwhile.

    Never raises: it runs after the commit of whoever released the reference.
    A failure is logged and leaves row and mark, so the erasure stays open and
    the next request, or ``collect_released``, tries again.
    """
    from django.db.models import Q

    from .erasure import _destroy, _zero_counts
    from .gdpr import StorageNotVerified

    try:
        row = model.objects.filter(pk=pk).first()
        return row is not None and _destroy(row, _zero_counts(), recheck=Q(refs=[]))
    except StorageNotVerified:
        return False  # reported; collect_released finishes it where the files are
    except Exception:
        logger.exception(
            "cdn: %s %s is no longer referenced but could not be deleted; an erasure "
            "that waits for it stays open", model.__name__, pk,
        )
        return False


def forget_marks(sender, instance, **kwargs) -> None:
    """``post_delete`` of every media model: the marks go with the row, and the
    erasures that waited for it count it and are completed after the commit."""
    from .models import ErasedUpload, PendingErasure

    marks = ErasedUpload.objects.filter(kind=kind_of(sender), object_id=instance.pk)
    subjects = list(marks.values_list("subject", flat=True))
    if not subjects:
        return
    marks.delete()
    for waiting in (
        PendingErasure.objects.select_for_update().filter(subject__in=subjects).order_by("pk")
    ):
        counts = waiting.counts
        counts["objects_removed"] = counts.get("objects_removed", 0) + 1
        counts[REMOVED] = _named([*counts.get(REMOVED, ()), f"{kind_of(sender)} {instance.pk}"])
        waiting.save(update_fields=["counts"])
    for subject in subjects:
        transaction.on_commit(lambda subject=subject: settle(subject))


# -- the receipt that follows ----------------------------------------------


def note_open_request(event) -> None:
    """Answer an erasure request that core's handler could not receipt.

    A second subscriber of ``gdpr.erasure.requested`` and of the deprecated
    ``user.deleted``, after core's handler ran :func:`stapel_cdn.erasure.erase`.
    That callable is not told the correlation id, and cannot say "done" while
    the transaction around it is open: the files go after its commit, which has
    happened by now. The request is recorded and receipted, at once when
    nothing is left, or when the last object goes.

    Raises :class:`~stapel_cdn.gdpr.MediaErasureIncomplete` when files could not
    be deleted, so that the delivery is repeated. Not when the only reason is that
    this process does not see the storage they are served from: a repetition
    would come back here. The rows are marked and the request is recorded, so
    ``collect_released`` finishes both in a process that does.
    """
    from django.core.exceptions import ValidationError
    from django.db.models import Q

    from stapel_core.comm.delivery_scope import claim_once
    from stapel_core.gdpr import SECTION_ERASED, receipt_id

    from .erasure import (
        OWNER,
        SUBJECT_TYPES,
        _destroy,
        _zero_counts,
        in_callers_transaction,
        media_models,
        rows_of_ref,
    )
    from .gdpr import MediaErasureIncomplete, StorageNotVerified
    from .models import PendingErasure

    payload = getattr(event, "payload", None) or {}
    correlation_id = payload.get("correlation_id")
    subject_type = payload.get("subject_type")
    key = payload.get("subject_key")
    if subject_type is None and key is None:  # user.deleted
        subject_type, key = SUBJECT_ACCOUNT, payload.get("user_id")
    if subject_type not in SUBJECT_TYPES or not key:
        return
    correlation_id, key = str(correlation_id or ""), str(key)
    if len(correlation_id) > 255 or len(key) > 255:
        return  # nothing here can store it; core's handler has the payload
    try:
        subject = subject_name(subject_type, key)
        if subject_type == "file":
            rows_of_ref(key)
    except (TypeError, ValueError, ValidationError):
        return  # core's handler has logged the unusable key
    if correlation_id:
        receipt = receipt_id(OWNER, subject_type, key, correlation_id)
        if not claim_once(f"{SECTION_ERASED}:{receipt}"):
            return  # core's handler receipted it in this delivery
    noted = _put_off.get() or (None, None)
    _put_off.set(None)
    counts = noted[1] if noted[0] == subject else _zero_counts()
    waits = in_callers_transaction()
    failed = 0
    if not waits:
        # Usually nothing: the commit of core's handler has deleted them.
        for model in media_models():
            for row in list(marked_rows(model, subject).filter(refs=[])):
                try:
                    _destroy(row, counts, recheck=Q(refs=[]))
                except StorageNotVerified:
                    pass  # reported
                except MediaErasureIncomplete:
                    failed += 1  # logged by _destroy
    if correlation_id:  # without one (user.deleted) nobody waits for a receipt
        with transaction.atomic():
            waiting, created = PendingErasure.objects.select_for_update().get_or_create(
                correlation_id=correlation_id, subject=subject,
                defaults={
                    "subject_type": subject_type, "subject_key": key,
                    "counts": {**counts, REMOVED: _named(getattr(counts, "removed", ()))},
                },
            )
            if not created:  # asked again; what went meanwhile is counted (forget_marks)
                waiting.counts = {
                    **waiting.counts,
                    **{k: v + waiting.counts.get(k, 0) for k, v in counts.items() if k != "objects_removed"},
                }
                waiting.save(update_fields=["counts"])
    if waits:
        transaction.on_commit(lambda: settle(subject))
    else:
        settle(subject)
    if failed:
        raise MediaErasureIncomplete(
            f"{failed} media object(s) of this {subject_type} still hold their bytes; "
            "their rows were kept so the files remain findable. It is NOT erased."
        )


def settle(subject: str) -> int:
    """Receipt every erasure of ``subject`` that was waiting, once nothing of it
    is left. Returns how many. Never raises: the orchestrator asks an owner
    again whose receipt did not arrive."""
    from stapel_core.comm import emit
    from stapel_core.gdpr import SECTION_ERASED, receipt_id

    from .erasure import OWNER
    from .models import PendingErasure

    try:
        if not PendingErasure.objects.filter(subject=subject).exists():
            return 0
        with transaction.atomic():
            waiting = list(
                PendingErasure.objects.select_for_update().filter(subject=subject).order_by("pk")
            )
            if not waiting:
                return 0
            subject_type, key = waiting[0].subject_type, waiting[0].subject_key
            open_, retained, _holders = remains(subject_type, key, subject)
            if open_:
                return 0
            done = []
            for request in waiting:
                counts = dict(request.counts)
                removed = counts.pop(REMOVED, [])
                if request.subject_type == SUBJECT_ACCOUNT:  # as CDNGDPRProvider.delete reports
                    counts = {
                        "objects_removed": counts.get("objects_removed", 0),
                        "objects_anonymized": counts.get("objects_anonymized", 0),
                        "objects_retained": retained,
                    }
                payload = {
                    "owner": OWNER,
                    "subject_type": request.subject_type,
                    "subject_key": request.subject_key,
                    "correlation_id": request.correlation_id,
                    "receipt_id": receipt_id(
                        OWNER, request.subject_type, request.subject_key, request.correlation_id
                    ),
                    "counts": counts,
                }
                if request.subject_type == SUBJECT_ACCOUNT:
                    payload["user_id"] = request.subject_key
                request.delete()
                done.append((counts.get("objects_removed", 0), removed))
                emit(SECTION_ERASED, payload, key=request.subject_key)
            if subject_type != SUBJECT_ACCOUNT:
                drop_marks(subject)  # on rows something else claimed meanwhile
        for number, removed in done:
            logger.info(
                "cdn: open media erasure completed, %d object(s) removed: %s%s", number,
                ", ".join(removed) or "none", ", ..." if number > len(removed) else "",
            )
        return len(waiting)
    except Exception:
        logger.exception("cdn: could not receipt a completed media erasure")
        return 0


def settle_complete() -> int:
    """:func:`settle` for every open request: one whose last object went in a
    process that stopped before the receipt has no other occasion."""
    from .models import PendingErasure

    subjects = PendingErasure.objects.order_by("subject").values_list("subject", flat=True).distinct()
    return sum(settle(subject) for subject in list(subjects))


__all__ = [
    "ErasureSaltMissing",
    "SUBJECT_ACCOUNT",
    "account_pseudonym",
    "as_entries",
    "carry",
    "delete_if_unreferenced",
    "drop_marks",
    "forget_marks",
    "is_holder_kind",
    "is_marked",
    "mark",
    "marked_rows",
    "note_open_request",
    "release_marked",
    "put_off",
    "remains",
    "retained_holders",
    "settle",
    "settle_complete",
    "still_held",
    "subject_name",
    "subjects_of",
    "undeleted",
]
