"""Claims on the rows over one content: what each of them holds, and what its
release may start.

Identical bytes uploaded by two people are two rows, and a ref names both. There
are two kinds of claim:

* **proven**: it declared an owner, and that account has an upload of its own
  over these bytes. It is recorded on that row alone, and only it can lead to
  the deletion of that row: when it goes last, or when its entity is erased;
* **ownerless**: it declared nobody, or an account that uploaded none of it.
  Nothing says whose it is, so it is recorded on every row over the bytes and
  holds all of them. It gives nobody the right to delete anything: when it
  goes, no clock starts, and the rows stay until their uploader's account is
  erased (``claim_audit`` counts them). Only an import, which nobody uploaded,
  goes with its last claim (``service_imports``).

A row created after an ownerless claim gets it as well (``ownership.create_media``).
Claims recorded by an earlier release are on one row only; :func:`spread` puts
them on the others, and every deletion calls it first.

What a claim declared is kept per row in ``declared_claims``: True for a proven
one, False for one that declared somebody else, nothing for one that declared
nobody. Never an id.
"""
from __future__ import annotations


def principal_key(value) -> str | None:
    """An account id in the one spelling ids are compared in; None for nobody."""
    if value is None or value == "":
        return None
    from django.contrib.auth import get_user_model
    from django.core.exceptions import ValidationError

    try:
        return str(get_user_model()._meta.pk.to_python(value))
    except (ValidationError, TypeError, ValueError):
        return str(value)  # names no account here, so it matches no row


def owned_by(row, owner: str | None) -> bool:
    return owner is not None and row.uploaded_by_id is not None and str(row.uploaded_by_id) == owner


def is_account(key: str | None) -> bool:
    """Whether this database has a user of that id."""
    from django.contrib.auth import get_user_model
    from django.core.exceptions import ValidationError

    try:
        return key is not None and get_user_model()._base_manager.filter(pk=key).exists()
    except (ValidationError, TypeError, ValueError, OverflowError):
        return False


def declared(row) -> dict:
    return dict(row.declared_claims or {})


def is_proven(row, key) -> bool:
    return declared(row).get(key) is True


def ownerless(group) -> dict:
    """``{key: False or None}`` of the ownerless claims on the rows of ``group``,
    with what they declared. A row being deleted holds nothing."""
    found: dict = {}
    proven = set()
    for row in group:
        if row.deleting_since is not None:
            continue
        flags = declared(row)
        for key in row.refs or ():
            if flags.get(key) is True:
                proven.add(key)
            elif found.get(key) is None:
                found[key] = flags.get(key)
    return {key: said for key, said in found.items() if key not in proven}


def spread(group: list) -> None:
    """Put every ownerless claim of ``group``, the locked rows over one content,
    on each of its rows. Not on one that an erasure marked: its uploader is gone,
    and the claims have their other rows."""
    from .marks import is_marked

    held = ownerless(group)
    for row in group:
        missing = {k: said for k, said in held.items() if k not in (row.refs or [])}
        if missing and row.deleting_since is None and not is_marked(row):
            _record(row, missing, group)


def _record(row, claims: dict, like=()) -> None:
    """Add ``{key: what it declared}`` to one locked row, and stop its clock."""
    from . import video_place
    from .collection import STAMPS, hold

    before = (list(row.refs or []), row.declared_claims or None)
    flags = declared(row)
    for key, said in claims.items():
        if said is None:
            flags.pop(key, None)
        else:
            flags[key] = said
    refs = list(dict.fromkeys([*before[0], *claims]))
    if (refs, flags or None) == before:
        return
    row.refs, row.declared_claims = refs, flags or None
    hold(row)
    row.save(update_fields=[
        "refs", "declared_claims", *STAMPS, *video_place.record(row, claims, like), "updated_at",
    ])
    video_place.settle_later(row)


def hold_for(row, keys, like=()) -> None:
    """Hold one locked row for ``keys``, claims of a row that goes. They were not
    made in the name of this row's uploader."""
    _record(row, {k: False for k in keys if k not in (row.refs or [])}, like)


def put(group: list, key: str, owner: str | None) -> bool:
    """Record claim ``key`` on ``group``, the locked rows over one content; at
    least one is usable. False when it was there.

    A claim that is there already becomes proven, on the owner's own row alone,
    when it is sent again with an owner who has one, and ownerless when it is
    sent with another. Sent without an owner it stays what it is.
    """
    from .marks import is_marked

    spread(group)
    holding = [row for row in group if key in (row.refs or [])]
    usable = [row for row in group if row.deleting_since is None]
    own = next((r for r in usable if owned_by(r, owner) and not is_marked(r)), None)
    if own is not None:
        _record(own, {key: True})
        for row in holding:
            if row.pk != own.pk:
                drop(row, [key], moved=True)
        return not holding
    if owner is None and any(is_proven(row, key) for row in holding):
        return False
    if any(is_proven(r, key) and r.uploaded_by_id is None for r in holding) and not is_account(owner):
        return False  # proven while its uploader was there, and nobody says otherwise
    said = False if owner is not None else ownerless(group).get(key)
    # An erased account's row only when there is no other over the bytes.
    rows = [r for r in usable if not is_marked(r)] or [r for r in usable if r in holding] or usable[:1]
    for row in rows:
        _record(row, {key: said})
    return not holding


def drop(row, keys, *, released_by: str | None = None, moved: bool = False) -> None:
    """Take claims off one locked row and save it.

    Its clock starts when the last of them went and was proven, and was not
    released in another owner's name. Of an uploader whose user row is gone the
    proof counts, unless somebody who is there releases it. ``moved``: the claim lives on, on another
    row, so nobody released anything.
    """
    from . import video_place
    from .collection import STAMPS, release
    from .marks import release_marked

    flags = declared(row)
    by_owner = [flags.pop(key, None) is True for key in keys]
    row.refs = [ref for ref in row.refs or [] if ref not in keys]
    row.declared_claims = flags or None
    fields = ["refs", "declared_claims", *video_place.record(row, ()), "updated_at"]
    if not row.refs:
        release(row, by_owner=(
            bool(by_owner) and all(by_owner) and not moved
            and (
                released_by is None or owned_by(row, released_by)
                or (row.uploaded_by_id is None and not is_account(released_by))
            )
        ))
        fields += STAMPS
    row.save(update_fields=fields)
    video_place.settle_later(row)
    if not row.refs:
        release_marked(row)


def merged_flags(*rows) -> dict | None:
    """``declared_claims`` of a row that stands for ``rows``, all one person's."""
    out: dict = {}
    for row in rows:
        for key, own in declared(row).items():
            out[key] = bool(own or out.get(key))
    return out or None


__all__ = [
    "declared", "drop", "hold_for", "is_proven", "merged_flags", "owned_by", "ownerless",
    "principal_key", "put", "spread",
]
