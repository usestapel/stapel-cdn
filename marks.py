"""Uploads that outlive the erasure of the account that made them.

An account erasure cannot delete a file while other content still points at
it: the holder (a chat message, a listing) releases its reference on its own
schedule, often after the media owner was asked. So the erasure leaves a mark
(:class:`~stapel_cdn.models.ErasedUpload`) on what it could not delete, and

* the object is deleted the moment its last reference is released, with no
  grace period and no scheduled task (:func:`delete_if_unreferenced`, called by
  ``services.apply_ref_sync``);
* the ``media`` part of the erasure stays open until no marked object of the
  subject is left (:func:`still_held`), and is then receipted from here
  (:func:`settle`) for every request that was waiting
  (:class:`~stapel_cdn.models.PendingErasure`).

The mark names the subject by ``stapel_core.gdpr.pseudonymize``, not by id: a
row whose ``uploaded_by`` was cut must not say in another column whose it was.
"""
from __future__ import annotations

import logging
from collections import Counter

from django.db import transaction

logger = logging.getLogger(__name__)

SUBJECT_ACCOUNT = "account"


def kind_of(model) -> str:
    """``image`` / ``video`` / ``file`` / ``audio``."""
    return model._meta.model_name


def account_pseudonym(user_id) -> str:
    """The stored name of an erased account, whatever type its id came as."""
    from django.contrib.auth import get_user_model

    from stapel_core.gdpr import pseudonymize

    return pseudonymize(str(get_user_model()._meta.pk.to_python(user_id)))


def mark(row, subject: str) -> None:
    from .models import ErasedUpload

    ErasedUpload.objects.get_or_create(kind=kind_of(type(row)), object_id=row.pk, subject=subject)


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

    raw = cdn_settings.ERASURE_RETAINED_REFS or ()
    if isinstance(raw, str):
        raw = (raw,)
    return frozenset(v for v in raw if is_holder_kind(v))


def is_holder_kind(value) -> bool:
    return isinstance(value, str) and value.count("/") == 1 and all(value.split("/"))


def holder_kind(ref_key) -> str:
    return "/".join(str(ref_key).split("/")[:2])


def still_held(subject: str) -> tuple[int, int, Counter]:
    """``(open, retained, holders)`` for the marked objects of one subject.

    ``open`` objects keep the erasure from completing: they are referenced by
    something that has not released them, or could not be deleted yet
    (``holders`` counts them per ``<service>/<entity_type>``, the latter as
    ``"none"``). ``retained`` ones are referenced by a holder the host declared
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


# -- deletion on the last release ------------------------------------------


def release_marked(row) -> None:
    """Schedule the deletion of ``row`` if an erased account uploaded it. Call
    in the transaction that removed its last reference: the file goes after
    the commit, so a release that is rolled back loses nothing."""
    if subjects_of(row):
        model, pk = type(row), row.pk
        transaction.on_commit(lambda: delete_if_unreferenced(model, pk))


def delete_if_unreferenced(model, pk) -> bool:
    """Delete one marked object unless it was referenced again meanwhile.

    Never raises: it runs after the commit of whoever released the reference.
    A failure is logged and leaves row and mark, so the erasure stays open and
    the next request, or ``collect_released``, tries again.
    """
    from django.db.models import Q

    from .erasure import _destroy, _zero_counts

    try:
        row = model.objects.filter(pk=pk).first()
        return row is not None and _destroy(row, _zero_counts(), recheck=Q(refs=[]))
    except Exception:
        logger.exception(
            "cdn: %s %s of an erased account lost its last reference but could not be "
            "deleted; its erasure stays open", model.__name__, pk,
        )
        return False


def forget_marks(sender, instance, **kwargs) -> None:
    """``post_delete`` of every media model: the marks go with the row, and the
    erasures that waited for it are completed after the commit."""
    from .models import ErasedUpload

    marks = ErasedUpload.objects.filter(kind=kind_of(sender), object_id=instance.pk)
    subjects = list(marks.values_list("subject", flat=True))
    if not subjects:
        return
    marks.delete()
    for subject in subjects:
        transaction.on_commit(lambda subject=subject: settle(subject))


# -- the receipt that follows ----------------------------------------------


def note_open_request(event) -> None:
    """Remember an account erasure this module could not complete.

    A second subscriber of ``gdpr.erasure.requested``, after core's handler ran
    :func:`stapel_cdn.erasure.erase`: that callable is not told the
    correlation id, and without it no receipt can follow later.
    """
    from django.core.exceptions import ValidationError

    from .erasure import media_models
    from .models import PendingErasure

    payload = getattr(event, "payload", None) or {}
    correlation_id, user_id = payload.get("correlation_id"), payload.get("subject_key")
    if payload.get("subject_type") != SUBJECT_ACCOUNT or not correlation_id or not user_id:
        return
    if len(str(correlation_id)) > 255 or len(str(user_id)) > 255:
        return  # core's handler has the payload; nothing here can store it
    try:
        subject = account_pseudonym(user_id)
        owned = any(m.objects.filter(uploaded_by_id=user_id).exists() for m in media_models())
    except (TypeError, ValueError, ValidationError):
        return  # core's handler has logged the unusable key
    if not owned and not still_held(subject)[0]:
        return
    PendingErasure.objects.get_or_create(
        correlation_id=str(correlation_id),
        defaults={"subject": subject, "subject_type": SUBJECT_ACCOUNT, "subject_key": str(user_id)},
    )
    # The last object may have gone between the look and the insert.
    transaction.on_commit(lambda: settle(subject))


def settle(subject: str) -> int:
    """Receipt every erasure of ``subject`` that was waiting, once nothing of it
    is left. Returns how many. Never raises: the orchestrator asks an owner
    again whose receipt did not arrive."""
    from stapel_core.comm import emit
    from stapel_core.comm.delivery_scope import claim_once
    from stapel_core.gdpr import SECTION_ERASED, receipt_id

    from .erasure import OWNER, media_models
    from .models import PendingErasure

    try:
        if not PendingErasure.objects.filter(subject=subject).exists():
            return 0
        with transaction.atomic():
            waiting = list(PendingErasure.objects.select_for_update().filter(subject=subject))
            if not waiting:
                return 0
            open_, retained, _holders = still_held(subject)
            user_id = waiting[0].subject_key
            if open_ or any(
                m.objects.filter(uploaded_by_id=user_id).exists() for m in media_models()
            ):
                return 0
            for request in waiting:
                receipt = receipt_id(
                    OWNER, request.subject_type, request.subject_key, request.correlation_id
                )
                request.delete()
                # Core's handler already sent this one in the same delivery.
                if not claim_once(f"{SECTION_ERASED}:{receipt}"):
                    continue
                emit(
                    SECTION_ERASED,
                    {
                        "owner": OWNER,
                        "subject_type": request.subject_type,
                        "subject_key": request.subject_key,
                        "correlation_id": request.correlation_id,
                        "receipt_id": receipt,
                        "counts": {"objects_held": 0, "objects_retained": retained},
                    },
                    key=request.subject_key,
                )
        logger.info("cdn: %d open media erasure(s) completed", len(waiting))
        return len(waiting)
    except Exception:
        logger.exception("cdn: could not receipt a completed media erasure")
        return 0


__all__ = [
    "SUBJECT_ACCOUNT",
    "account_pseudonym",
    "carry",
    "delete_if_unreferenced",
    "forget_marks",
    "is_holder_kind",
    "mark",
    "marked_rows",
    "note_open_request",
    "release_marked",
    "retained_holders",
    "settle",
    "still_held",
    "subjects_of",
]
