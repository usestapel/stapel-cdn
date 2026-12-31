"""Whose files the claims are on, what is kept for want of an owner, which files
have no uploader any more, and the repair of released rows.

A row does not say who claims it, only for which entity (``refs``) and, since
0.37.0, whether that claim is its uploader's own (``declared_claims``). For a
claim that declared nobody the owner has to come from the entity itself;
``owners`` maps a holder kind to where that is written.
"""
from __future__ import annotations

from collections import Counter
from typing import Callable, Iterable

from django.db import transaction

#: What a claim is, seen from the uploads of the bytes it is on.
OWN, OTHER, SHARED, UNKNOWN = "own", "other", "shared", "unknown"

BATCH = 500


def _contents(model):
    """The rows over each content that something claims, a list per content;
    in batches, without a cursor held open."""
    from .collection import _in_batches

    fields = ["pk", "file_hash", "refs", "declared_claims", "uploaded_by", "original_size", "original_filename"]
    if any(f.name == "type" for f in model._meta.concrete_fields):
        fields.append("type")

    def groups(batch):
        rows: dict = {}
        hashes = {row.file_hash for row in batch}
        for row in model.objects.filter(file_hash__in=hashes).only(*fields, "deleting_since").order_by("pk"):
            rows.setdefault((getattr(row, "type", None), row.file_hash), []).append(row)
        ours = {row.pk for row in batch}
        for group in rows.values():
            # The batch that has the first claimed row counts the whole content. The
            # same bytes under another type may have no claim: nothing to count.
            if next((r.pk for r in group if r.refs), None) in ours:
                yield group

    batch = []
    for row in _in_batches(model.objects.exclude(refs=[]).only("pk", "file_hash", "refs")):
        batch.append(row)
        if len(batch) >= BATCH:
            yield from groups(batch)
            batch = []
    if batch:
        yield from groups(batch)


def count_claims(owners: dict[str, Callable] | None = None) -> dict[str, Counter]:
    """``{holder kind: Counter of OWN/OTHER/SHARED/UNKNOWN}`` over live claims.
    A claim counts once, on however many rows it is recorded.

    ``owners``: ``{"<service>/<entity_type>": entity ids -> {entity id: account
    id}}``. ``SHARED`` is a claim on a file without an uploader. Writes nothing.
    """
    from .erasure import media_models
    from .marks import holder_kind

    owners = owners or {}
    out: dict[str, Counter] = {}
    for model in media_models():
        pending = []
        for group in _contents(model):
            uploaders = {str(r.uploaded_by_id) for r in group if r.uploaded_by_id is not None}
            said: dict = {}
            for row in group:
                for key in row.refs or ():
                    flag = (row.declared_claims or {}).get(key)
                    said[key] = flag if said.get(key) is None else said[key] or bool(flag)
            for key, own in said.items():
                kind = holder_kind(key)
                tally = out.setdefault(kind, Counter())
                if not uploaders and not own:  # proven while the uploader was there
                    tally[SHARED] += 1
                elif own is not None:
                    tally[OWN if own else OTHER] += 1
                elif kind in owners:
                    pending.append((kind, str(key).split("/", 2)[-1], uploaders))
                else:
                    tally[UNKNOWN] += 1
            if len(pending) >= BATCH:
                _judge(pending, owners, out)
                pending = []
        _judge(pending, owners, out)
    return out


def _judge(pending: Iterable[tuple], owners: dict, out: dict) -> None:
    from .claims import principal_key

    by_kind: dict[str, list] = {}
    for kind, entity_id, uploaders in pending:
        by_kind.setdefault(kind, []).append((entity_id, uploaders))
    for kind, pairs in by_kind.items():
        found = {
            str(k): principal_key(v)
            for k, v in owners[kind](sorted({entity_id for entity_id, _ in pairs})).items()
        }
        for entity_id, uploaders in pairs:
            owner = found.get(entity_id)
            out[kind][UNKNOWN if owner is None else OWN if owner in uploaders else OTHER] += 1


def kept_for_want_of_an_owner() -> dict[str, int]:
    """Files no scheduled job deletes, because nothing shows whose claim it is or
    was: ``held_*`` have an ownerless claim now, ``kept_*`` have none any more
    (``collection.kept_q``). ``*_files`` counts uploads (rows), ``*_bytes`` the
    stored originals, each content once. Files an erasure is waiting for are not
    among the kept ones, and imports are in neither: they go with their last claim
    (``service_imports``). Writes nothing.
    """
    from django.db.models import Max, Sum

    from .claims import ownerless
    from .collection import kept_q
    from .erasure import media_models
    from .marks import marked_rows
    from .service_imports import is_import

    out = dict.fromkeys(("held_files", "held_bytes", "kept_files", "kept_bytes"), 0)
    for model in media_models():
        for group in _contents(model):
            uploads = [row for row in group if not is_import(row)]
            if uploads and ownerless(group):
                out["held_files"] += len(uploads)
                out["held_bytes"] += max(row.original_size or 0 for row in uploads)
        rows = model.objects.filter(kept_q()).exclude(pk__in=marked_rows(model).values("pk"))
        content = ["file_hash"]
        if any(f.name == "type" for f in model._meta.concrete_fields):
            content.append("type")
        out["kept_files"] += rows.count()
        out["kept_bytes"] += (
            rows.order_by().values(*content).annotate(size=Max("original_size"))
            .aggregate(total=Sum("size"))["total"] or 0
        )
    return out


def owner_lookup(target: str) -> Callable:
    """Where an entity's owner is written: ``app_label.Model.field``, a field of
    a model in this process, or ``id``: the entity id is the account's own.

    Raises ``LookupError`` or ``ValueError`` when there is no such thing.
    """
    if target == "id":
        return lambda ids: {i: i for i in ids}
    from django.apps import apps
    from django.core.exceptions import FieldDoesNotExist, ValidationError

    parts = target.split(".")
    if len(parts) != 3:
        raise ValueError(f"{target!r} is neither 'id' nor 'app_label.Model.field'")
    model, name = apps.get_model(parts[0], parts[1]), parts[2]
    try:
        attname = model._meta.get_field(name).attname
    except FieldDoesNotExist as exc:
        raise LookupError(str(exc)) from exc

    def look(ids):
        usable = {}
        for entity_id in ids:
            try:
                usable[model._meta.pk.to_python(entity_id)] = entity_id
            except (ValidationError, TypeError, ValueError):
                continue
        rows = model._base_manager.filter(pk__in=list(usable)).values_list("pk", attname)
        return {usable[pk]: owner for pk, owner in rows}

    return look


def released_counts() -> dict[str, int]:
    """Unreferenced rows with a release stamp: by their uploader's own claim, and
    the rest, which :func:`repair_released` would unstamp."""
    from .collection import released_by_owner_q
    from .erasure import media_models

    return {
        "by_owner": sum(
            m.objects.filter(released_by_owner_q(), refs=[], deleting_since__isnull=True).count()
            for m in media_models()
        ),
        "by_others": sum(_to_repair(m).count() for m in media_models()),
    }


def _to_repair(model):
    """Not the rows an erasure marked: those are to be deleted."""
    from .collection import released_by_others_q
    from .marks import marked_rows

    return model.objects.filter(released_by_others_q()).exclude(
        pk__in=marked_rows(model).values("pk")
    )


def _unowned(model):
    """Rows without an uploader that are neither an import nor left by an erasure:
    the user row was deleted directly, or a host stored the file itself."""
    from .marks import marked_rows
    from .service_imports import imported_q

    return (
        model.objects.filter(uploaded_by__isnull=True, deleting_since__isnull=True)
        .exclude(imported_q()).exclude(pk__in=marked_rows(model).values("pk")).order_by("pk")
    )


def unowned_files() -> list[dict]:
    """``{ref, bytes, holders, renamed}`` of every file that has no uploader and that
    no erasure of an account can find. ``holders`` are kinds; ``renamed``: it has no
    name a person gave it. Writes nothing."""
    from .erasure import is_nameless, media_models
    from .marks import holder_kind
    from .services import media_ref

    return [
        {
            "ref": media_ref(row),
            "bytes": row.original_size or 0,
            "holders": sorted({holder_kind(key) for key in row.refs or ()}),
            "renamed": is_nameless(row),
        }
        for model in media_models() for row in _unowned(model)
    ]


def forget_names(*, dry_run: bool = True) -> dict[str, int]:
    """Give every file of :func:`unowned_files` a name of our own. The files stay;
    links to the original made earlier answer 404. Idempotent."""
    from .erasure import NAME_FIELDS, forget_name, is_nameless, media_models
    from .marks import try_nameless
    from .ownership import lock_sibling_group

    out = {"names": 0, "renamed": 0}
    for model in media_models():
        for row in list(_unowned(model)):
            if is_nameless(row):
                continue
            out["names"] += 1
            if dry_run:
                continue
            with transaction.atomic():
                group = lock_sibling_group(model, row.file_hash, getattr(row, "type", None))
                row = next((r for r in group if r.pk == row.pk), None)
                if row is None or row.uploaded_by_id is not None or row.deleting_since:
                    continue
                forget_name(row)
                row.save(update_fields=[*NAME_FIELDS, "updated_at"])
            out["renamed"] += try_nameless(row)
    return out


def repair_released(*, dry_run: bool = True, batch: int = BATCH) -> dict[str, int]:
    """Take the release stamp and its clock off every row that nothing shows to
    have been released by its uploader. Not off an import, which has none: its
    release was right. Deletes nothing. Idempotent; each batch
    is one ``UPDATE`` that asks the condition again."""
    from .erasure import media_models

    out = {"candidates": 0, "repaired": 0}
    for model in media_models():
        if dry_run:
            out["candidates"] += _to_repair(model).count()
            continue
        last = 0
        while True:
            pks = list(
                _to_repair(model).filter(pk__gt=last).order_by("pk")
                .values_list("pk", flat=True)[:batch]
            )
            if not pks:
                break
            last = pks[-1]
            out["candidates"] += len(pks)
            out["repaired"] += _to_repair(model).filter(pk__in=pks).update(
                unreferenced_since=None, released_at=None, owner_released_at=None
            )
    return out


__all__ = [
    "count_claims", "forget_names", "kept_for_want_of_an_owner", "owner_lookup", "released_counts",
    "repair_released", "unowned_files",
]
