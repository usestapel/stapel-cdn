"""The original metadata of an upload, kept for operators and never served.

Since 0.34 every image original is re-encoded without metadata
(``geostrip``), so EXIF/GPS, XMP and IPTC never reach a downloadable file.
Since 0.35 what the upload carried is kept on the row instead
(``Image.source_metadata``), readable in the admin by holders of
``cdn.view_image_source_metadata`` and by the subject's GDPR export, and by
nothing else: no serializer, describe snapshot, comm Function or file carries
it (``tests/test_source_metadata.py`` walks them all).

The metadata is read in the sanitiser child (``_sanitize_worker``), never in
the web process, and arrives here as JSON that an attacker wrote most of.
:func:`validate_source_metadata` is the boundary: a pydantic model with
``extra="forbid"``, bounded sizes and depth, strings that PostgreSQL JSONB
accepts (no NUL, no lone surrogates, no control characters). Anything that
does not validate is dropped with a WARNING; the upload itself is unaffected.

Shape (``v: 1``)::

    {"v": 1,
     "exif": {"ifd0-Make": "AcmeCam (AcmeCam, ASCII, 8 components, 8 bytes)", ...},
     "xmp": "<x:xmpmeta ...>" | {"omitted": "<n> bytes"},
     "iptc": {"90:City": "Berlin", "25:Keywords": ["a", "b"]},
     "comments": {"png-comment-0-Software": "..."},
     "blobs": {"exif-data": {"omitted": "166 bytes"}, ...},
     "derived": {"gps": {"lat": 52.52, "lon": 13.4, "alt": 34.0},
                 "captured_at": "2024-05-01T12:00:00+02:00",
                 "camera": {"make": "AcmeCam", "model": "X1"}},
     "import": {"host": "...", "final_host": "...", "content_type": "image/jpeg",
                "redirects": 1},
     "truncated": false}

Binary values (MakerNote, embedded thumbnails, the raw EXIF block) are
replaced by ``{"omitted": "<n> bytes"}``; the serialised document never
exceeds :data:`META_CAP` bytes.
"""
from __future__ import annotations

import json
import logging
import math
import re
from typing import Annotated, Literal, Union

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
)

logger = logging.getLogger(__name__)

#: Serialised size cap, the same number the worker enforces.
META_CAP = 64 * 1024
#: The worker's JSON is refused above this before it is even parsed.
RAW_CAP = 2 * META_CAP
#: C0 controls (but tab/LF/CR), DEL, and the bidi overrides/isolates and
#: line/paragraph separators that make text render other than it reads
#: (the same set the worker strips).
_CONTROL = re.compile(
    "[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u061c\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069]"
)


def clean_text(value: str) -> str:
    """Text PostgreSQL JSONB stores and an admin page renders as it reads:
    no NUL/controls, no bidi overrides or line separators, no lone surrogates."""
    value = value.encode("utf-8", "replace").decode("utf-8")
    return _CONTROL.sub("", value)


def _bounded(limit: int):
    return Annotated[str, AfterValidator(clean_text), Field(max_length=limit)]


Key = _bounded(128)
Text = _bounded(32 * 1024)


class Omitted(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    omitted: _bounded(32)


Value = Union[Text, Omitted]


class Gps(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lat: Annotated[float, Field(ge=-90, le=90, allow_inf_nan=False)]
    lon: Annotated[float, Field(ge=-180, le=180, allow_inf_nan=False)]
    alt: Annotated[float, Field(ge=-100000, le=100000, allow_inf_nan=False)] | None = None


class Camera(BaseModel):
    model_config = ConfigDict(extra="forbid")
    make: _bounded(128) | None = None
    model: _bounded(128) | None = None


class Derived(BaseModel):
    model_config = ConfigDict(extra="forbid")
    gps: Gps | None = None
    captured_at: _bounded(40) | None = None
    camera: Camera | None = None


class ImportProvenance(BaseModel):
    """Where a server-side import (``cdn.import_from_url``) fetched from.

    The host only, never the URL: provider avatar URLs carry signed query
    strings.
    """

    model_config = ConfigDict(extra="forbid")
    host: _bounded(255)
    final_host: _bounded(255)
    content_type: _bounded(128)
    redirects: Annotated[int, Field(ge=0, le=100)] = 0


class SourceMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    v: Literal[1]
    exif: dict[Key, Value] = Field(default_factory=dict, max_length=1024)
    xmp: Value | None = None
    iptc: dict[Key, Union[Value, Annotated[list[Value], Field(max_length=64)]]] = Field(
        default_factory=dict, max_length=256
    )
    comments: dict[Key, Value] = Field(default_factory=dict, max_length=256)
    blobs: dict[Key, Omitted] = Field(default_factory=dict, max_length=256)
    derived: Derived | None = None
    import_: ImportProvenance | None = Field(default=None, alias="import")
    truncated: bool = False


def _dump(model: SourceMetadata) -> dict:
    out = model.model_dump(by_alias=True, exclude_none=True)
    for section in ("exif", "iptc", "comments", "blobs"):
        if not out.get(section):
            out.pop(section, None)
    if not out.get("truncated"):
        out.pop("truncated", None)
    return out


def validate_source_metadata(raw) -> dict | None:
    """The worker's metadata JSON (bytes/str/dict) as a storable dict, or ``None``.

    ``None`` means "nothing trustworthy to keep" and is logged at WARNING;
    it never refuses the upload.
    """
    if raw is None or raw == b"" or raw == "":
        return None
    try:
        if isinstance(raw, (bytes, bytearray, str)):
            if len(raw) > RAW_CAP:
                raise ValueError(f"{len(raw)} bytes, over the {RAW_CAP} byte cap")
            data = json.loads(raw)
        else:
            data = raw
        model = SourceMetadata.model_validate(data)
        out = _dump(model)
        size = len(json.dumps(out, ensure_ascii=False).encode("utf-8"))
        if size > META_CAP:
            raise ValueError(f"{size} bytes after validation, over the {META_CAP} byte cap")
    except (ValueError, TypeError, RecursionError, ValidationError) as exc:
        # ValidationError subclasses ValueError; named for the reader.
        logger.warning("source metadata dropped: %s", str(exc).splitlines()[0][:200])
        return None
    return out


def import_provenance_only(provenance: dict) -> dict | None:
    """``{"v": 1, "import": {...}}`` (validated), or ``None`` on failure.

    What a server-side import (``cdn.import_from_url``) keeps: where it came
    from, never what the file carried. Such a row has no owner
    (``uploaded_by`` is NULL, a service-pool object deduplicated across
    callers), so no account erasure could ever reach camera metadata stored
    on it; it is therefore never read.
    """
    return validate_source_metadata({"v": 1, "import": provenance})


def for_row(meta: dict | None, *, owned: bool) -> dict | None:
    """What of ``meta`` a row may keep.

    Owned rows keep everything (cleared by the owner's erasure, exported to
    the owner). A row without an owner keeps at most the ``import``
    provenance block: nothing about a person may sit where no erasure can
    find it.
    """
    if meta is None or owned:
        return meta
    provenance = meta.get("import") if isinstance(meta, dict) else None
    return {"v": 1, "import": provenance} if provenance else None


# ---------------------------------------------------------------- retention


def retention_days() -> int | None:
    """``SOURCE_METADATA_RETENTION_DAYS`` as a positive int, ``None`` = keep."""
    from .conf import cdn_settings

    value = cdn_settings.SOURCE_METADATA_RETENTION_DAYS
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip().lower()
        if value in ("", "none", "off", "0"):
            return None
    days = int(value)
    return days if days > 0 else None


def retention_cutoff():
    """Rows created before this instant are past retention; ``None`` = never."""
    from datetime import timedelta

    from django.utils import timezone

    days = retention_days()
    return None if days is None else timezone.now() - timedelta(days=days)


def purge_expired_source_metadata(*, dry_run: bool = False) -> int:
    """Clear ``source_metadata`` on images older than the retention window.

    Returns the number of rows cleared (or that would be). A no-op returning
    0 while ``SOURCE_METADATA_RETENTION_DAYS`` is unset. The image, its file
    and its ``reencode_report`` stay; only what the upload carried goes.
    Idempotent; run by ``tasks.purge_source_metadata`` (beat, see
    ``get_cdn_beat_schedule``) or ``manage.py cdn_purge_source_metadata``.
    """
    from .models import Image

    cutoff = retention_cutoff()
    if cutoff is None:
        return 0
    expired = Image.objects.filter(created_at__lt=cutoff, source_metadata__isnull=False)
    if dry_run:
        return expired.count()
    cleared = expired.update(source_metadata=None)
    if cleared:
        logger.info("source metadata cleared on %d image(s) past %d day(s) of retention", cleared, retention_days())
    return cleared


# -------------------------------------------------------- re-encode report


class _Geometry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    format: _bounded(16)
    width: Annotated[int, Field(ge=0)]
    height: Annotated[int, Field(ge=0)]
    bytes: Annotated[int, Field(ge=0)]
    quality: Annotated[int, Field(ge=1, le=100)] | None = None


class _Attempt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    q: Annotated[int, Field(ge=1, le=100)] | None = None
    w: Annotated[int, Field(ge=0)]
    h: Annotated[int, Field(ge=0)]
    bytes: Annotated[int, Field(ge=0)]
    max_compression: bool | None = None


class ReencodeReport(BaseModel):
    """What the sanitiser did to an original: source vs stored, the ladder."""

    model_config = ConfigDict(extra="forbid")
    source: _Geometry
    stored: _Geometry
    downscaled: bool
    attempts: Annotated[list[_Attempt], Field(max_length=16)]


def validate_report(raw) -> dict | None:
    try:
        return ReencodeReport.model_validate(raw).model_dump(exclude_none=True)
    except (ValueError, TypeError, ValidationError) as exc:
        logger.warning("re-encode report dropped: %s", str(exc).splitlines()[0][:200])
        return None


def has_location(meta) -> bool:
    gps = ((meta or {}).get("derived") or {}).get("gps") if isinstance(meta, dict) else None
    return bool(gps) and all(
        isinstance(gps.get(k), (int, float)) and math.isfinite(gps[k]) for k in ("lat", "lon")
    )


#: Audit event name for an operator opening an image's source metadata.
ACCESS_EVENT = "cdn.source_metadata_viewed"


#: Audit event name for an operator filtering images by their source metadata.
FILTER_EVENT = "cdn.source_metadata_filtered"


def _audit(event: str, body: dict) -> None:
    """Send ``body`` to stapel-core's access-audit seam, best-effort.

    ``STAPEL_ACCESS["AUDIT_SINK"]``, stream ``AUDIT_STREAM``, then the
    optional ``NOTIFY`` shim — the sink ``access.dac_escalation`` and
    ``access.step_up_denied`` land on. A sink outage is logged, never raised
    into the admin page.
    """
    try:
        from stapel_core.access.conf import access_settings

        access_settings.AUDIT_SINK(access_settings.AUDIT_STREAM, body, project=None, container=None)
        notify = access_settings.NOTIFY
        if notify is not None:
            notify(event, body)
    except Exception:
        logger.exception("access audit sink failed for %s", event)


def record_source_metadata_access(user, image) -> None:
    """Record that ``user`` viewed ``image``'s source metadata.

    Goes to the access-audit seam (:func:`_audit`); an INFO log line is the
    durable record either way.
    """
    body = {
        "event": ACCESS_EVENT,
        "user_id": str(getattr(user, "pk", None)),
        "image_id": str(image.pk),
        "file_hash": image.file_hash,
        "has_location": has_location(image.source_metadata),
    }
    logger.info("source metadata of image %s viewed by user %s", image.pk, body["user_id"])
    _audit(ACCESS_EVENT, body)


def record_source_metadata_filter(user, parameter: str, value: str) -> None:
    """Record that ``user`` filtered the image list by source metadata
    (the admin's ``has_location`` filter): which rows carry a location is
    itself read from the private field."""
    body = {
        "event": FILTER_EVENT,
        "user_id": str(getattr(user, "pk", None)),
        "filter": parameter,
        "value": value,
    }
    logger.info("images filtered by source metadata (%s=%s) by user %s", parameter, value, body["user_id"])
    _audit(FILTER_EVENT, body)


__all__ = [
    "ACCESS_EVENT",
    "FILTER_EVENT",
    "META_CAP",
    "record_source_metadata_access",
    "record_source_metadata_filter",
    "ReencodeReport",
    "SourceMetadata",
    "for_row",
    "has_location",
    "import_provenance_only",
    "purge_expired_source_metadata",
    "retention_cutoff",
    "retention_days",
    "validate_report",
    "validate_source_metadata",
]
