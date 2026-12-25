"""Action subscriptions of the cdn module.

Handlers must be idempotent: delivery is at-least-once (outbox retries,
broker redelivery).

The erasure protocol is not written here. ``apps.ready()`` registers this
module as a data owner with :func:`stapel_core.gdpr.register_gdpr_owner`,
which subscribes ``gdpr.erasure.requested``, ``gdpr.owner.probe`` and the
pre-0.5.0 ``user.deleted`` account path around
:func:`stapel_cdn.erasure.erase` — one implementation of the protocol for
the fleet, and the ``alive`` answer still comes from the subscriber that
erases.

``user.merged`` is the other half of that account life cycle: a merge
re-parents rows instead of erasing them, and a module that answers only the
deletion strands what the merge was supposed to carry over.
"""
import logging

from django.core.exceptions import ValidationError

from stapel_core.comm import on_action

logger = logging.getLogger(__name__)


class MergeTargetNotReady(RuntimeError):
    """A ``user.merged`` arrived before the surviving account exists here.

    Transient, not a bug: the guest has media to carry over but there is no
    local user row to point ``uploaded_by`` at yet. Raising is the comm
    layer's retry signal — ``deliver()`` wraps a failing handler in
    ``ActionDeliveryError`` and the outbox redelivers — so the transfer
    completes once the survivor's user projection lands. An operator seeing
    this in a redelivery loop is looking at an ordering lag, not a defect.
    Also raised, rarely, for a media object whose deletion has to be finished
    before the merge can move its twin (``_leave_with_guest``).
    """


@on_action("user.deletion_initiated")
def handle_user_deletion_initiated(event):
    """Account-closure grace period started: purge the user's orphan media.

    Grace is cancellable (gdpr ``cancel_closure``), so — following the
    platform precedent (stapel-notifications: soft actions at grace start,
    "full erasure stays on ``user.deleted``") — this handler touches only
    what the platform provably does not use: media with ``refs == []``,
    which nothing serves. Referenced media keeps serving and keeps its
    ownership link until ``user.deleted``, so a cancelled closure loses
    nothing anyone could see. Idempotent (a redelivery finds no orphans
    left and removes nothing).
    """
    from .gdpr import CDNGDPRProvider, StorageNotVerified

    user_id = event.payload.get("user_id")
    if not user_id:
        logger.error(
            "user.deletion_initiated event without user_id: %s", event.event_id
        )
        return
    # Each file in a transaction of its own: see erasure._destroy.
    try:
        removed = CDNGDPRProvider().purge_unreferenced(user_id)
    except StorageNotVerified:
        # Reported per object. A redelivery would come back to this process, and
        # the erasure itself takes them at the end of the grace period.
        return
    logger.info(
        "purged %d unreferenced media object(s) for user %s (deletion grace period)",
        removed, user_id,
    )


@on_action("user.deletion_cancelled")
def handle_user_deletion_cancelled(event):
    """Nothing to restore: the grace period purged only unreferenced media.

    Media with ``refs == []`` is served by nothing, so its purge at grace
    start is irreversible and invisible; referenced media was never touched.
    The answer is stated here so the lifecycle pair check
    (``stapel_core.lifecycle.E001``) sees a decision, not a silence.
    """


# ── Merge: the other half of the account life cycle ───────────────────


def _owner_dedup_fields(model) -> tuple:
    """Columns that, together with ``uploaded_by``, may not repeat.

    Read off the model's own ``UniqueConstraint`` list rather than restated
    here, so a media model added later cannot get its per-owner constraint
    silently ignored by this handler.
    """
    fields: set = set()
    for constraint in model._meta.constraints:
        names = tuple(getattr(constraint, "fields", ()) or ())
        if "uploaded_by" in names:
            fields.update(name for name in names if name != "uploaded_by")
    return tuple(sorted(fields))


def _fold_refs(keeper, duplicate) -> None:
    """Union the duplicate row's reference keys onto the row that stays.

    The two rows are one blob under two owners, so the references the guest
    accumulated name content the survivor is about to own; dropping them
    would make the object look unreferenced and eligible for the next purge.
    When nothing ever claimed one of them, it may be in use by a holder that
    sends no claims. The row that stays then stands for those bytes too, so no
    release, earlier or later, makes it collectable (``collection.keep``).
    """
    from .collection import STAMPS, keep, looks_never_claimed

    pair = (keeper, duplicate)
    kept_since = keeper.uncollectable_since or duplicate.uncollectable_since
    keeper_refs, theirs = (r.refs if isinstance(r.refs, list) else [] for r in pair)
    never_claimed = any(looks_never_claimed(r) for r in pair)
    clocks = [r.unreferenced_since for r in pair]
    keeper.refs = list(dict.fromkeys([*keeper_refs, *theirs]))
    if kept_since or never_claimed:
        keep(keeper, kept_since)
    elif keeper.refs:
        keeper.unreferenced_since = keeper.released_at = None
    else:  # both released
        keeper.unreferenced_since = max((c for c in clocks if c), default=None)
        if duplicate.released_at is None:
            keeper.released_at = None
    keeper.save(update_fields=["refs", *STAMPS, "updated_at"])


def _finish(ending) -> bool:
    """Finish interrupted deletions; False, with nothing changed in the database,
    when one cannot be finished here now."""
    from django.db import transaction

    from .erasure import finish_deletion
    from .gdpr import MediaErasureIncomplete

    try:
        with transaction.atomic():
            for row in ending:
                finish_deletion(row)
        return True
    except MediaErasureIncomplete:
        return False  # logged


def _leave_with_guest(keeper, row, group, from_user_id, into_user_id):
    """Give the survivor the live one of two rows over the same bytes and leave
    the guest the one whose deletion could not be finished; its primary key.

    ``collect_released`` finishes it where the files are. It is marked for the
    survivor, whose own erasure is then not confirmed before that.
    """
    from . import marks

    if any(r.uploaded_by_id is None for r in group):
        # The guest's row could not become ownerless when the account goes.
        raise MergeTargetNotReady(
            f"user.merged {from_user_id} -> {into_user_id}: the deletion of "
            f"{type(row).__name__} {row.pk} has to be finished first; redeliver"
        )
    rows, ending = type(row).objects, row
    if not (row.deleting_since and not row.refs):  # the survivor's own is ending
        ending = keeper
        # Out of the unique constraint while the two change owners.
        rows.filter(pk=keeper.pk).update(file_hash=f"merge-{keeper.pk}")
        rows.filter(pk=row.pk).update(uploaded_by_id=into_user_id)
        rows.filter(pk=keeper.pk).update(uploaded_by_id=from_user_id, file_hash=keeper.file_hash)
    marks.mark(ending, marks.account_pseudonym(into_user_id))
    return ending.pk


def _carry_media(model, from_user_id, into_user_id) -> tuple:
    """Re-point one media model from the guest to the survivor.

    Returns ``(moved, folded)``. Dedup here is owner-scoped
    (:mod:`stapel_cdn.ownership`), so the same bytes may be held twice — one
    row each over one content-addressed blob. A blind update would break the
    per-owner uniqueness constraint, so a guest row the survivor already
    matches is folded: its refs move onto the survivor's row and the
    duplicate row is dropped. The blob is never unlinked — the survivor's row
    still points at the same ``<type>/<hash>/`` path.
    """
    from .ownership import lock_sibling_group

    folded, left = 0, []
    dedup_fields = _owner_dedup_fields(model)
    if dedup_fields:
        held = {
            tuple(values)
            for values in model.objects.filter(
                uploaded_by_id=into_user_id
            ).values_list(*dedup_fields)
        }
        if held:
            for row in model.objects.filter(uploaded_by_id=from_user_id):
                key = tuple(getattr(row, name) for name in dedup_fields)
                if key not in held:
                    continue
                group = lock_sibling_group(model, row.file_hash, getattr(row, "type", None))
                row = next((r for r in group if r.pk == row.pk), None)
                keeper = next((r for r in group if str(r.uploaded_by_id) == str(into_user_id)), None)
                if row is None or keeper is None:  # deleted since they were read
                    continue
                ending = [r for r in (keeper, row) if r.deleting_since and not r.refs]
                if ending:  # finished here, not folded: its files may be gone
                    if not _finish(ending):
                        left.append(_leave_with_guest(keeper, row, group, from_user_id, into_user_id))
                    continue
                _fold_refs(keeper, row)
                row.delete()
                folded += 1
    moved = model.objects.filter(uploaded_by_id=from_user_id).exclude(pk__in=left).update(
        uploaded_by_id=into_user_id
    )
    return moved, folded


@on_action("user.merged")
def handle_user_merged(event):
    """Carry a merged-away account's stored media over to the survivor.

    Re-points ``uploaded_by`` on every media model this module owns —
    :class:`~stapel_cdn.models.Image`, :class:`~stapel_cdn.models.Video`,
    :class:`~stapel_cdn.models.File` and :class:`~stapel_cdn.models.Audio` —
    from the guest that ceased to exist onto the account that absorbed it.
    Nothing is erased: a merge is the opposite instruction to a deletion.

    Without this handler the loss is silent rather than loud. ``uploaded_by``
    is ``SET_NULL``, so a guest's uploads survive auth's deletion as
    *service-owned* objects: they keep serving, they stop belonging to
    anybody, they never appear in the survivor's listing or quota, and no
    erasure is ever requested for them.

    Two different "unknown id" situations, and conflating them loses data:

    * the guest owns no media here (never uploaded, or a previous delivery
      already moved it all) — a genuine no-op, returned quietly;
    * the guest owns media but the survivor has no user row here yet — NOT a
      no-op. :class:`MergeTargetNotReady` is raised so the event is
      redelivered, because returning success would let the outbox mark it
      delivered and leave the uploads behind an id nobody can sign in as.

    Quota is deliberately not consulted: refusing to carry media over would
    strand it, and a survivor pushed over ``MAX_BYTES_PER_OWNER`` by a merge
    is stopped at their next upload, which is where the ceiling belongs.
    """
    from django.contrib.auth import get_user_model
    from django.db import transaction

    from .erasure import media_models

    payload = event.payload or {}
    from_user_id = payload.get("from_user_id")
    into_user_id = payload.get("into_user_id")
    if not from_user_id or not into_user_id:
        logger.error("user.merged without from/into user id: %s", event.event_id)
        return
    if str(from_user_id) == str(into_user_id):
        return

    with transaction.atomic():
        # Both reads and the decision they feed happen inside the transaction
        # and before the first write, so the "not yet" path below can never
        # leave half the media moved.
        try:
            owns_something = any(
                model.objects.filter(uploaded_by_id=from_user_id).exists()
                for model in media_models()
            )
            # The survivor probe is read here, under the same guard, because a
            # malformed *into* id must not escape as a poison pill either.
            survivor_exists = (
                get_user_model().objects.filter(pk=into_user_id).exists()
            )
        except (ValidationError, ValueError, TypeError):
            # Django raises ValidationError (not ValueError) for a malformed
            # UUID; an id that cannot address a row here names nothing, and an
            # escaping exception is a poison pill no redelivery repairs.
            logger.warning("user.merged with unusable user ids: %s", event.event_id)
            return
        if not owns_something:
            # Nothing to carry: the guest never uploaded here, or a previous
            # delivery already moved everything. Quiet by design — this is
            # also the at-least-once idempotency path.
            return
        if not survivor_exists:
            raise MergeTargetNotReady(
                f"user.merged {from_user_id} -> {into_user_id}: the surviving "
                f"account has no user row in stapel-cdn yet; redeliver once "
                f"its projection has landed"
            )

        moved = folded = 0
        for model in media_models():
            model_moved, model_folded = _carry_media(
                model, from_user_id, into_user_id
            )
            moved += model_moved
            folded += model_folded

    logger.info(
        "user.merged %s -> %s: %s media object(s) carried over, %s folded into "
        "media the survivor already held",
        from_user_id, into_user_id, moved, folded,
    )
