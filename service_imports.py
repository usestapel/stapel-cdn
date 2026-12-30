"""Files that a service imported and nobody uploaded (``cdn.import_from_url``).

Such a row has no uploader, so no claim on it can be its uploader's and no account
erasure comes to it. Its last claim stands in for that: when it goes, whoever made
it, the clock starts (``collection.release``) and the row is deleted after the grace
period. Uploads of the same bytes are rows of their own and not touched by that.

What tells an import from any other row without an uploader is the name the import
gives it, ``import_<start of the hash>``: a person's file loses its name when the
person goes (``erasure.forget_name``).
"""
from __future__ import annotations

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


__all__ = ["import_name", "imported_q", "is_import"]
