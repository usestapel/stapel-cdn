"""Files that a service imported and nobody uploaded (``cdn.import_from_url``).

Such a row has no uploader, so no claim on it can be its uploader's and no account
erasure would come to it. Two things stand in for that:

* **the last claim**: when it goes, whoever made it, the clock starts
  (``collection.release``) and the row is deleted after the grace period. Uploads of
  the same bytes are rows of their own and not touched by that;
* **the person an import is for** (``owner_id``, optional), kept in
  :class:`~stapel_cdn.models.ImportedFor`. Their erasure takes the row unless it was
  imported for somebody else too, or for nobody named.

What tells an import from any other row without an uploader is the name the import
gives it, ``import_<start of the hash>``: a person's file loses its name when the
person goes (``erasure.forget_name``).
"""
from __future__ import annotations

import os

from django.db import transaction
from django.db.models import F, Q, Value
from django.db.models.functions import Concat, Substr

PREFIX, DIGITS = "import_", 16


def import_name(file_hash: str, extension: str) -> str:
    return f"{PREFIX}{file_hash[:DIGITS]}{extension}"


def is_import(row) -> bool:
    return row.uploaded_by_id is None and (row.original_filename or "").startswith(
        import_name(row.file_hash, "")
    )


def imported_q() -> Q:
    """:func:`is_import` for a query."""
    return Q(
        uploaded_by__isnull=True,
        original_filename__startswith=Concat(Value(PREFIX), Substr(F("file_hash"), 1, DIGITS)),
    )


def note(row, owner, *, new: bool = False) -> bool:
    """Write down for whom ``row`` was imported; False when it is gone, or going,
    and the bytes have to be stored again. A row that was there without a note may
    be anybody's, so its first note says that too."""
    from .claims import principal_key
    from .models import ImportedFor
    from .ownership import lock_sibling_group

    account = principal_key(owner) or ""
    if len(account) > ImportedFor._meta.get_field("account").max_length:
        account = ""  # names no account
    with transaction.atomic():
        group = lock_sibling_group(type(row), row.file_hash, row.type)
        if not any(r.pk == row.pk and r.deleting_since is None for r in group):
            return False
        notes = ImportedFor.objects.filter(image_id=row.pk)
        if account and not new and not notes.exists():
            notes.create(image_id=row.pk, account="")
        notes.get_or_create(image_id=row.pk, account=account)
    return True


def _notes_of(user_id):
    from .claims import principal_key
    from .models import ImportedFor

    return ImportedFor.objects.filter(account=principal_key(user_id))  # none of None


def let_go_of(user_id, subject: str) -> None:
    """The erasure of an account: forget it, and mark for deletion what was
    imported for it alone."""
    from . import marks
    from .models import Image, ImportedFor
    from .ownership import lock_sibling_group

    for one in _notes_of(user_id).order_by("image_id"):
        with transaction.atomic():
            row = Image.objects.filter(pk=one.image_id).first()
            if row is not None:
                group = lock_sibling_group(Image, row.file_hash, row.type)
                row = next((r for r in group if r.pk == one.image_id), None)
            ImportedFor.objects.filter(pk=one.pk).delete()
            others = ImportedFor.objects.filter(image_id=one.image_id).exists()
            if row is not None and row.uploaded_by_id is None and not others:
                marks.mark(row, subject)


def forget_account(user_id) -> None:
    _notes_of(user_id).delete()


def made_for(user_id) -> int:
    return _notes_of(user_id).count()


def merge_accounts(from_user_id, into_user_id) -> None:
    """An account was merged into another: what was imported for it is the other's."""
    from .claims import principal_key

    held = list(_notes_of(into_user_id).values_list("image_id", flat=True))
    _notes_of(from_user_id).filter(image_id__in=held).delete()
    _notes_of(from_user_id).update(account=principal_key(into_user_id))


def carry(source, target, *, new: bool) -> None:
    """``target``, a ``new`` row or one that was there, stands for ``source`` as well."""
    from .models import ImportedFor

    if not is_import(source):
        return
    accounts = ImportedFor.objects.filter(image_id=source.pk).values_list("account", flat=True)
    for account in list(accounts) or [""]:
        note(target, account, new=new)


def forget(sender, instance, **kwargs) -> None:
    """``post_delete`` of an image."""
    from .models import ImportedFor

    ImportedFor.objects.filter(image_id=instance.pk).delete()


def adopt_name(row) -> None:
    """Make a row without an uploader an import: the service has the bytes now."""
    row.original_filename = import_name(
        row.file_hash, os.path.splitext(row.original.name or "")[1]
    )
    row.save(update_fields=["original_filename", "updated_at"])


__all__ = ["import_name", "imported_q", "is_import"]
