"""
comm Function providers of the cdn module.

Registered from ``CdnConfig.ready()`` (importing this module is enough:
re-imports are no-ops and re-registering the same handler object is
idempotent). Other modules call these by name via
``stapel_core.comm.call`` — no import of this package needed:

    from stapel_core.comm import call

    call("cdn.media_exists", {"ref": "product/<hash>"})
    call("cdn.describe", {"ref": "product/<hash>"})
    call("cdn.describe_many", {"refs": ["product/<hash>", "audio/<hash>"]})
    call("cdn.ownership", {"refs": ["file/<hash>"], "owner_id": "42"})
    call("cdn.refs_sync", {"service": "shop", "entity_type": "product",
                           "entity_id": "42", "new_hashes": [...]})
"""
import hashlib
import logging
import time

from stapel_core.comm import function

logger = logging.getLogger(__name__)

MEDIA_EXISTS_SCHEMA = {
    "type": "object",
    "properties": {
        "ref": {
            "type": "string",
            "description": "Media reference in <type>/<id> form, e.g. product/<hash>",
        },
    },
    "required": ["ref"],
}

REFS_SYNC_SCHEMA = {
    "type": "object",
    "properties": {
        "service": {"type": "string"},
        "entity_type": {"type": "string"},
        "entity_id": {"type": ["string", "integer"]},
        "old_hashes": {"type": "array", "items": {"type": "string"}},
        "new_hashes": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["service", "entity_type", "entity_id"],
}

IMPORT_FROM_URL_SCHEMA = {
    "type": "object",
    "properties": {
        "url": {"type": "string", "description": "https:// URL of the image to import"},
        "image_type": {
            "type": "string",
            "description": "CDN image type, e.g. 'avatar' or 'product'",
        },
        "caller": {
            "type": ["string", "null"],
            "description": "Opaque caller id for per-caller rate limiting (e.g. user id)",
        },
    },
    "required": ["url", "image_type"],
}


DESCRIBE_SCHEMA = {
    "type": "object",
    "properties": {
        "ref": {
            "type": "string",
            "description": "Media reference in <type>/<id> form, e.g. product/<hash>",
        },
        "clean": {
            "type": "boolean",
            "description": (
                "Internal readers only: add short-lived signed URLs for the "
                "unwatermarked copies (clean_url on marked variants, and the "
                "protected original)."
            ),
        },
    },
    "required": ["ref"],
}

DESCRIBE_MANY_SCHEMA = {
    "type": "object",
    "properties": {
        "refs": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Media references in <type>/<id> form.",
        },
    },
    "required": ["refs"],
}

#: Most refs one ``cdn.ownership`` call answers for.
OWNERSHIP_LIMIT = 100

OWNERSHIP_SCHEMA = {
    "type": "object",
    "properties": {
        "refs": {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": OWNERSHIP_LIMIT,
            "description": "Media references in <type>/<id> form.",
        },
        "owner_id": {
            "type": ["string", "integer", "null"],
            "description": (
                "A principal to test: each item's `owned` says whether this "
                "principal holds a row for the ref."
            ),
        },
    },
    "required": ["refs"],
}


def __getattr__(name):
    """``DESCRIBE_MANY_LIMIT`` lives in :mod:`stapel_cdn.metadata` now.

    It is shared with the HTTP endpoint and the serializer, neither of which
    should import this module (importing it registers comm handlers), so the
    constant moved next to the snapshot it bounds. Re-exported lazily rather
    than at module level because this module is imported from
    ``CdnConfig.ready()`` and must not pull in Django models to do it.
    """
    if name == "DESCRIBE_MANY_LIMIT":
        from .metadata import DESCRIBE_MANY_LIMIT

        return DESCRIBE_MANY_LIMIT
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


@function("cdn.describe", schema=DESCRIBE_SCHEMA)
def describe(payload: dict) -> dict:
    """Render-metadata snapshot for a media ref (images-and-cdn.md §5).

    Payload: ``{"ref": "<type>/<id>"}``. Returns the immutable snapshot::

        {ref, kind, mime, ext, bytes, width, height, aspect, square,
         animated, duration_ms, preview_b64, preview_kind, poster_url,
         meta_status, meta_reason, variants[]}

    ``preview_b64`` is an inline ``data:`` URI bounded by
    ``STAPEL_CDN["MICRO_PREVIEW_MAX_BYTES"]``; ``preview_kind`` says what it
    depicts — ``"blur"`` (16px LQIP of an image), ``"poster"`` (a frame of a
    video) or ``"waveform"`` (an amplitude strip for a voice message).
    ``kind`` comes from the open media-kind registry (``stapel_cdn.kinds``),
    so ``"gif"`` — and any kind a host adds, stickers included — arrives
    without a release here. ``variants`` carries per-tier per-branch geometry
    (thumbnails: ``branch: null`` min-side; previews: ``"w"``/``"h"``; square
    images only ``"w"`` with ``square: true``) plus the original.

    Whenever something is missing, ``meta_status`` is ``"partial"``/
    ``"missing"`` and ``meta_reason`` NAMES why (``ffmpeg_missing``,
    ``not_generated``, ``preview_over_budget``, …
    ``stapel_cdn.metadata.REASONS``) — there is no path that returns an
    unexplained null.

    A consumer may keep the facts that do not expire (geometry, size,
    duration, preview, ``meta_*``) with the ref it stores, but never a URL:
    a URL to a private or protected object is a signed link that expires
    after ``SIGNED_MEDIA_TTL_SECONDS``, so URLs are resolved again on every
    read. This Function answers a service caller, and the consuming service
    decides which of its readers may receive what it returns.

    ``{"clean": true}`` is for machine readers (moderation, vision models):
    watermarked variants gain a signed ``clean_url`` and a protected original
    is returned as a signed URL. Without it — and always over HTTP — only
    the marked renditions are exposed. Signed URLs expire
    (``SIGNED_MEDIA_TTL_SECONDS``), so never denormalize a clean snapshot.

    Raises ``LookupError`` for an unknown ref (surfaced to the caller as a
    ``FunctionCallError``) — a missing asset is the caller's placeholder
    case, not an empty snapshot.
    """
    from .services import _batch_resolve_media, build_render_metadata

    ref = payload["ref"]
    resolved = _batch_resolve_media([ref])
    if ref not in resolved:
        raise LookupError(f"cdn.describe: unknown media ref {ref!r}")
    return build_render_metadata(resolved[ref], clean=bool(payload.get("clean")))


@function("cdn.describe_many", schema=DESCRIBE_MANY_SCHEMA)
def describe_many(payload: dict) -> dict:
    """:func:`describe` for a page of refs, in ONE query per model.

    Payload: ``{"refs": ["avatar/<hash>", "audio/<hash>", ...]}``. Returns
    ``{"items": {ref: snapshot}, "missing": [ref, ...]}``.

    A chat page resolves every attachment it is about to render in one call
    rather than N — the resolution itself is already batched
    (``services._batch_resolve_media``), and a per-attachment comm round trip
    was the only thing left making that N. Unlike :func:`describe`, an
    unknown ref is **data, not an error**: a page with one deleted
    attachment still renders the other thirty-nine, and ``missing`` tells the
    caller exactly which to draw a placeholder for.

    At most ``metadata.DESCRIBE_MANY_LIMIT`` refs per call (duplicates
    collapse); more raises ``ValueError``. Every snapshot may inline a
    preview, so the batch size is the response size.

    The body is :func:`stapel_cdn.services.describe_refs`, shared with the
    ``POST /cdn/api/v1/describe/`` endpoint a browser calls — a browser
    cannot reach the comm bus, and both must answer identically.
    """
    from .services import describe_refs

    return describe_refs(payload["refs"])


@function("cdn.ownership", schema=OWNERSHIP_SCHEMA)
def ownership(payload: dict) -> dict:
    """Who holds each ref, and how it is stored — the write-side check.

    Payload: ``{"refs": [...], "owner_id": <principal or null>}``. Returns
    ``{"items": [{ref, exists, owner_id, owned, visibility}, ...]}``, one
    item per distinct ref, in the order asked:

    * ``exists`` — the ref resolves to a stored object;
    * ``owner_id`` — the uploader of the row ``cdn.describe`` resolves the
      ref to, as a string; ``null`` for the service-owned pool or an unknown
      ref. Identical bytes uploaded by two principals are two rows over one
      blob, so this is one holder, not the only one;
    * ``owned`` — whether the principal named by ``owner_id`` in the payload
      holds a row for the ref (``null`` when the payload names nobody). This
      is the field a consumer checks before accepting a ref from a sender;
    * ``visibility`` — ``public``, ``private`` (stored under
      ``PRIVATE_MEDIA_PREFIX``) or ``protected`` (a watermarked original);
      ``null`` for an unknown ref.

    Service-to-service only (a comm Function); at most
    :data:`OWNERSHIP_LIMIT` distinct refs per call, more raises
    ``ValueError``. One query per model.
    """
    from .access import owners_by_ref, visibility
    from .services import _batch_resolve_media

    refs = [str(r) for r in dict.fromkeys(payload.get("refs") or [])]
    if len(refs) > OWNERSHIP_LIMIT:
        raise ValueError(
            f"cdn.ownership: {len(refs)} refs exceeds the per-call limit of "
            f"{OWNERSHIP_LIMIT}"
        )
    principal = payload.get("owner_id")
    principal = None if principal in (None, "") else str(principal)
    resolved = _batch_resolve_media(refs)
    holders = owners_by_ref(list(resolved))
    items = []
    for ref in refs:
        obj = resolved.get(ref)
        if obj is None:
            items.append({
                "ref": ref, "exists": False, "owner_id": None,
                "owned": None if principal is None else False,
                "visibility": None,
            })
            continue
        owner = getattr(obj, "uploaded_by_id", None)
        held = {str(o) for o in holders.get(ref, set()) if o is not None}
        items.append({
            "ref": ref,
            "exists": True,
            "owner_id": None if owner is None else str(owner),
            "owned": None if principal is None else principal in held,
            "visibility": visibility(obj),
        })
    return {"items": items}


@function("cdn.media_exists", schema=MEDIA_EXISTS_SCHEMA)
def media_exists(payload: dict) -> dict:
    """Check whether a media ref resolves to a stored CDN asset.

    Payload: ``{"ref": "<type>/<id>"}`` where <type> is an image type
    (product, avatar), ``video`` or ``file``, and <id> is the file hash.
    Returns ``{"exists": bool}``. Same resolution logic as the refs sync
    service / FileExistsView.
    """
    from .services import _batch_resolve_media

    ref = payload["ref"]
    resolved = _batch_resolve_media([ref])
    return {"exists": ref in resolved}


@function("cdn.import_from_url", schema=IMPORT_FROM_URL_SCHEMA)
def import_from_url(payload: dict) -> dict:
    """Fetch an external image over an SSRF-hardened path and store it on CDN.

    Payload: ``{"url": "https://...", "image_type": "avatar",
    "caller": "<opaque id>"}``. Returns ``{"ref": "<image_type>/<hash>"}``
    pointing at a stored asset with resize variants generated exactly like a
    normal upload.

    Security posture (this is an outbound-egress SSRF sink — the URL is
    attacker-influenced): all hardening lives in :mod:`stapel_cdn.fetch`
    (https-only, DNS→IP allowlisting re-run per redirect, IP-pinned connect
    to defeat rebinding, size/timeout caps, magic-byte content check,
    per-caller rate limit). This function is intentionally a comm Function,
    **not** an HTTP endpoint, so it cannot be driven as an open proxy from
    the outside.

    Fails closed: any validation/fetch/format problem raises
    ``ImageImportError`` (surfaced to the caller as a ``FunctionCallError``);
    there is no code path that returns a ref for an unvalidated source.
    Every refusal is logged once at WARNING with its code. The caller is
    usually a sign-in (stapel-profiles imports the provider avatar on
    ``user.registered``) and treats a refusal as "no avatar": the sanitiser
    queue wait is ``IMPORT_SANITIZE_QUEUE_WAIT_S`` (short), not the upload
    routes' ``SANITIZE_QUEUE_WAIT_S``, so a busy sanitiser costs the login
    about a second and then code ``sanitizer_busy``. The whole import (fetch
    + sanitise) runs under ``IMPORT_DEADLINE_S`` (default 5 s): the deadline
    is checked between network reads (each bounded by
    ``IMPORT_FROM_URL_TIMEOUT``) and what is left of it is the sanitiser's
    timeout and queue wait; past it the code is ``deadline_exceeded``.

    The fetched host, the host that answered and the declared content type
    are recorded in the row's source metadata (``import``). The file's own
    EXIF/XMP/IPTC is not read: the row belongs to no account (service pool,
    ``uploaded_by`` NULL), so nothing about a person is kept where no
    account erasure reaches. None of it is ever served.
    """
    from .fetch import ImageImportError

    try:
        return _import_from_url(payload)
    except ImageImportError as exc:
        logger.warning(
            "cdn.import_from_url refused (%s) for caller %s: %s",
            exc.code, payload.get("caller") or "-", str(exc)[:300],
        )
        raise


def _import_from_url(payload: dict) -> dict:
    from django.core.exceptions import ValidationError
    from django.core.files.base import ContentFile

    from .conf import cdn_settings
    from .fetch import (
        ImageImportError,
        detect_image_extension,
        enforce_rate_limit,
        fetch_image,
    )
    from .geostrip import (
        LocationStripBusy,
        LocationStripRefused,
        LocationStripTooLarge,
        LocationStripTooManyPixels,
        LocationStripUnavailable,
        sanitize_upload,
    )
    from .models import Image
    from .ownership import create_media, service_scope_q, still_there
    from .stripping import bind_upload, needs_strip
    from .validators import validate_image_file

    url = payload["url"]
    image_type = payload["image_type"]
    caller = payload.get("caller")

    # image_type must be a configured CDN asset type (avatar, ... — open,
    # cdn-modularity.md §2.1: STAPEL_CDN["ASSET_TYPES"], same key the
    # client-side stapel_core.django.cdn field checks read).
    valid_types = set()
    for entry in cdn_settings.ASSET_TYPES:
        valid_types.add(entry if isinstance(entry, str) else entry[0])
    if image_type not in valid_types:
        raise ImageImportError("invalid_image_type", f"unknown image_type {image_type!r}")

    # Rate-limit BEFORE any DNS/network work — open-proxy / amplification guard.
    enforce_rate_limit(caller)

    deadline = time.monotonic() + float(cdn_settings.IMPORT_DEADLINE_S)

    def remaining() -> float:
        left = deadline - time.monotonic()
        if left <= 0:
            raise ImageImportError("deadline_exceeded", "the import ran out of its time budget")
        return left

    fetched = fetch_image(url, deadline=deadline)
    data = fetched.data
    ext = detect_image_extension(data)

    file_hash = hashlib.sha256(data).hexdigest()

    # Content-addressed dedup, scoped to the service-owned pool (CDN-02):
    # this path runs for an opaque caller id with no user row behind it, so it
    # must not read — or hand back — an object some end user uploaded.
    existing = still_there(Image.objects.filter(
        service_scope_q(), file_hash=file_hash, type=image_type
    ).first())
    content = ContentFile(data, name=f"import_{file_hash[:16]}{ext}")
    if existing and not needs_strip(existing, content):
        return {"ref": f"{image_type}/{file_hash}"}

    # Route through the same validator the upload endpoints use
    # (ALLOWED_IMAGE_EXTENSIONS + libvips decode) for parity/defence-in-depth.
    try:
        validate_image_file(content)
    except ValidationError as exc:
        raise ImageImportError("invalid_image_file", "; ".join(exc.messages)) from exc

    left = remaining()
    try:
        content = sanitize_upload(
            content,
            provenance=fetched.provenance(),
            queue_wait=min(float(cdn_settings.IMPORT_SANITIZE_QUEUE_WAIT_S), left),
            timeout=min(float(cdn_settings.SANITIZE_TIMEOUT_S), left),
        )
        if existing and bind_upload(existing, content):
            return {"ref": f"{image_type}/{file_hash}"}
        ext = content.name[content.name.rindex("."):].lower()
        image = create_media(
            Image,
            file_hash=file_hash,
            original_filename=content.name,
            file_extension=ext,
            type=image_type,
            original=content,
            original_size=content.size,
            uploaded_by=None,
        )
    except LocationStripRefused as exc:
        if time.monotonic() > deadline:
            code = "deadline_exceeded"
        elif isinstance(exc, LocationStripBusy):
            code = "sanitizer_busy"
        elif isinstance(exc, LocationStripUnavailable):
            code = "image_decoder_unavailable"
        elif isinstance(exc, LocationStripTooManyPixels):
            code = "image_too_many_pixels"
        elif isinstance(exc, LocationStripTooLarge):
            code = "image_too_large"
        else:
            code = "image_not_sanitizable"
        raise ImageImportError(code, str(exc)) from exc
    return {"ref": f"{image_type}/{image.file_hash}"}


@function("cdn.refs_sync", schema=REFS_SYNC_SCHEMA)
def refs_sync(payload: dict) -> dict:
    """Sync entity → media reference tracking.

    comm equivalent of the ``RefSyncView`` HTTP endpoint; delegates to
    ``services.apply_ref_sync``. Returns
    ``{"added": int, "removed": int, "errors": [ref, ...]}``.
    """
    from .services import apply_ref_sync

    return apply_ref_sync(
        service=payload["service"],
        entity_type=payload["entity_type"],
        entity_id=str(payload["entity_id"]),
        old_hashes=list(payload.get("old_hashes") or []),
        new_hashes=list(payload.get("new_hashes") or []),
    )
