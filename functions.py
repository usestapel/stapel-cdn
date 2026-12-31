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
        "owner_id": {
            "type": ["string", "integer", "null"],
            "description": (
                "Account in whose name the entity holds the files (a message's "
                "author, a listing's owner). Declare an account only when the "
                "holder knows that the file is that account's. A claim without "
                "an owner, or with one who did not upload the file, only holds it."
            ),
        },
        "private": {
            "type": ["boolean", "null"],
            "description": (
                "Whether the entity keeps its videos private. Without it the "
                "service decides (STAPEL_CDN['PRIVATE_CLAIM_SERVICES'])."
            ),
        },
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


#: What both describe Functions read beside the refs.
_READER_PROPERTIES = {
    "viewer_id": {
        "type": ["string", "integer", "null"],
        "description": (
            "Account the answer is for. It gets URLs of its own private and "
            "protected uploads (STAPEL_CDN['PRIVATE_URL_AUDIENCE'])."
        ),
    },
    "allow_private_urls": {
        "type": "boolean",
        "description": (
            "The caller has decided that whoever it passes the answer to may "
            "receive every object named: include signed URLs of private and "
            "protected ones. Without it, and without a viewer_id that has "
            "access, they come without URLs (private ones with them where "
            "STAPEL_CDN['PRIVATE_URL_AUDIENCE'] is 'any')."
        ),
    },
    "owner_id": {
        "type": ["string", "integer", "null"],
        "description": (
            "Account whose upload is meant (a message's author): its own row "
            "answers when several people uploaded the same bytes, before the "
            "viewer's. If it has none, as if it were not named. Grants nothing."
        ),
    },
    "consumer": {
        "type": "string",
        "description": "Name of the calling module, for the log line of a withheld URL.",
    },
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
                "protected original). Needs allow_private_urls."
            ),
        },
        **_READER_PROPERTIES,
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
        **_READER_PROPERTIES,
        "owners": {
            "type": "object",
            "additionalProperties": {"type": ["string", "integer", "null"]},
            "description": (
                "owner_id per ref, for a page of several authors: {ref: account id}. "
                "A ref in it goes by it and not by owner_id; null names nobody."
            ),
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
    (``SIGNED_MEDIA_TTL_SECONDS``, for a video or a recording
    ``SIGNED_VIDEO_TTL_SECONDS`` or ``SIGNED_AUDIO_TTL_SECONDS``), so URLs are
    resolved again on every read.

    A private object comes with its URLs only when the call names

    * ``viewer_id``, an account that may receive them
      (:mod:`stapel_cdn.access`: its uploader), or
    * ``allow_private_urls: true``, by which the consuming service states that
      it has checked its own readers.

    Otherwise the snapshot comes without them, that of a video without ``preview_b64`` too,
    with ``meta_reason: "not_authorized"``, and a call that named neither is logged
    once at WARNING with the consumer and the kinds. With
    ``PRIVATE_URL_AUDIENCE = "any"`` every call gets the URLs of a private
    object, also one that names neither, and nothing is logged.

    ``owner_id`` picks the row when several people uploaded the same bytes: the answer
    is the one there would be if nobody else had. When that account has no row (any more),
    the answer is that of a call without ``owner_id``: the row of ``viewer_id``, else the
    oldest; of a video whose oldest file has its metadata still, the clean public copy. The oldest row's signed links carry ``media-<id>.<ext>`` for the file name
    where an owner is named or several people uploaded the bytes.

    ``{"clean": true}`` is for machine readers (moderation, vision models):
    watermarked variants gain a signed ``clean_url`` and a protected original
    is returned as a signed URL. It needs ``allow_private_urls``. Without it —
    and always over HTTP — only the marked renditions are exposed. These URLs expire
    after ``SIGNED_MEDIA_TTL_SECONDS``, so never denormalize a clean snapshot.

    Raises ``LookupError`` for an unknown ref (surfaced to the caller as a
    ``FunctionCallError``) — a missing asset is the caller's placeholder
    case, not an empty snapshot.
    """
    ref = payload["ref"]
    items, _missing = _describe("cdn.describe", [ref], payload, clean=bool(payload.get("clean")))
    if ref not in items:
        raise LookupError(f"cdn.describe: unknown media ref {ref!r}")
    return items[ref]


def _describe(name: str, refs, payload: dict, *, clean: bool = False) -> tuple[dict, list]:
    """``(snapshots by ref, missing)`` with the URLs this call may have."""
    from . import access
    from .metadata import build_render_metadata
    from .services import resolve_for_describe

    consent = payload.get("allow_private_urls") is True
    viewer_id = payload.get("viewer_id")
    named = viewer_id not in (None, "")
    owners, owner_id = payload.get("owners") or {}, payload.get("owner_id")
    resolved, missing = resolve_for_describe(
        refs, lambda ref: owners.get(ref, owner_id), viewer=viewer_id, vouched=consent,
    )
    viewer = access.NOBODY
    if named and not consent and any(access.is_restricted(obj) for obj, _ in resolved.values()):
        viewer = access.viewer_named(viewer_id)
    items, withheld = {}, set()
    for ref, (obj, nameless) in resolved.items():
        if consent:
            items[ref] = build_render_metadata(obj, clean=clean, nameless=nameless)
            continue
        snapshot = build_render_metadata(obj, nameless=nameless)
        kind = ref.split("/")[0]
        if access.visibility(obj) == access.VISIBILITY_PRIVATE:
            if not access.may_receive_urls(obj, viewer):
                snapshot = access.withhold(snapshot, obj)
                if not named:
                    withheld.add(kind)
        elif clean and _has_clean_copies(obj):
            # What is public of it stays: the marked renditions.
            snapshot = access.refused(snapshot)
            withheld.add(kind)
        items[ref] = snapshot
    if withheld:
        logger.warning(
            "%s: URLs withheld from %s for private or protected media of kind %s; "
            "the call names no viewer_id with access and no allow_private_urls",
            name, _consumer(payload), ", ".join(sorted(withheld)),
        )
    return items, missing


def _has_clean_copies(obj) -> bool:
    from .access import is_restricted

    return is_restricted(obj) or any(
        entry.get("watermarked") for entry in getattr(obj, "variants_meta", None) or []
    )


def _consumer(payload: dict) -> str:
    """Who asked: the name in the call, else the module that made it.

    The latter is read off the stack, which only happens for the warning above.
    A call from another process shows its transport there and not its caller.
    """
    import sys

    said = payload.get("consumer")
    if said:
        return repr(str(said)[:100])
    frame = sys._getframe(1)
    while frame is not None:
        module = str(frame.f_globals.get("__name__") or "")
        if module in ("stapel_core.comm.http", "stapel_core.comm.nats"):
            break
        if module.split(".")[0] not in ("stapel_core", "stapel_cdn") or ".tests." in module:
            return module or "an unnamed consumer"
        frame = frame.f_back
    return "an unnamed consumer in another process"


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

    ``viewer_id``, ``allow_private_urls``, ``owner_id`` and ``consumer`` as in
    :func:`describe`, for the whole page; one WARNING per call at most. ``owners``
    (``{ref: account id}``) says ``owner_id`` for single refs.

    Resolution, deduplication and the ceiling are shared with the
    ``POST /cdn/api/v1/describe/`` endpoint a browser calls
    (:func:`stapel_cdn.services.resolve_for_describe`).
    """
    items, missing = _describe("cdn.describe_many", payload["refs"], payload)
    return {"items": items, "missing": missing}


@function("cdn.ownership", schema=OWNERSHIP_SCHEMA)
def ownership(payload: dict) -> dict:
    """Who holds each ref, and how it is stored — the write-side check.

    Payload: ``{"refs": [...], "owner_id": <principal or null>}``. Returns
    ``{"items": [{ref, exists, owner_id, owned, shared, visibility}, ...]}``,
    one item per distinct ref, in the order asked:

    * ``exists`` — the ref resolves to a stored object;
    * ``owner_id`` — the uploader of the row that answers, as a string:
      the named principal's own when it has one, else the oldest over these
      bytes; ``null`` for the service-owned pool or an unknown ref. Identical
      bytes uploaded by two principals are two rows over one blob, so this is
      one holder, not the only one;
    * ``owned`` — whether the principal named by ``owner_id`` in the payload
      holds a row for the ref (``null`` when the payload names nobody). This
      is the field a consumer checks before accepting a ref from a sender;
    * ``shared`` — a public object of the service-owned pool (no uploader),
      which anybody may reference; never because of the public copy of a video;
    * ``visibility`` — ``public``, ``private`` (stored under
      ``PRIVATE_MEDIA_PREFIX``) or ``protected`` (a watermarked original);
      ``null`` for an unknown ref.

    Service-to-service only (a comm Function); at most
    :data:`OWNERSHIP_LIMIT` distinct refs per call, more raises
    ``ValueError``. One query per model.
    """
    from .access import VISIBILITY_PUBLIC, visibility
    from .claims import owned_by, principal_key
    from .marks import marked_among
    from .services import _rows_by_ref, _usable
    from .video_place import is_copy

    refs = [str(r) for r in dict.fromkeys(payload.get("refs") or [])]
    if len(refs) > OWNERSHIP_LIMIT:
        raise ValueError(
            f"cdn.ownership: {len(refs)} refs exceeds the per-call limit of "
            f"{OWNERSHIP_LIMIT}"
        )
    principal = principal_key(payload.get("owner_id"))
    groups = {
        ref: usable for ref, rows in _rows_by_ref(refs).items()
        if (usable := [row for row in rows if _usable(row)])
    }
    # Ownerless too, and nobody's to share: what an erased account left behind.
    # Nor is the public copy of a video: it shows somebody's upload.
    pool = [
        row for rows in groups.values() for row in rows
        if row.uploaded_by_id is None and not is_copy(row)
    ]
    genuine = {(type(row), row.pk) for row in pool}
    left_behind = marked_among(pool)
    items = []
    for ref in refs:
        rows = groups.get(ref)
        if not rows:
            items.append({
                "ref": ref, "exists": False, "owner_id": None,
                "owned": None if principal is None else False,
                "shared": False, "visibility": None,
            })
            continue
        own = next((row for row in rows if owned_by(row, principal)), None)
        obj = own or next((row for row in rows if not is_copy(row)), rows[0])
        owner = obj.uploaded_by_id
        items.append({
            "ref": ref,
            "exists": True,
            "owner_id": None if owner is None else str(owner),
            "owned": None if principal is None else own is not None,
            "shared": any(
                (type(row), row.pk) in genuine - left_behind
                and visibility(row) == VISIBILITY_PUBLIC
                for row in rows
            ),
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

    The file has no uploader. It is deleted a grace period after its last claim
    went, whoever made that (:mod:`stapel_cdn.service_imports`).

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
    from .ownership import adopt_left_behind, create_media, service_scope_q, still_there
    from .service_imports import import_name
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
    existing = adopt_left_behind(still_there(Image.objects.filter(
        service_scope_q(), file_hash=file_hash, type=image_type
    ).first()))
    content = ContentFile(data, name=import_name(file_hash, ext))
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
    ``services.apply_ref_sync``, which says what ``owner_id`` does. Returns
    ``{"added": int, "removed": int, "errors": [ref, ...]}``, and
    ``"withheld": [ref, ...]`` for videos a public claim shows nowhere after this
    call (``video_place.ensure_copy``).
    """
    from .services import apply_ref_sync

    return apply_ref_sync(
        service=payload["service"],
        entity_type=payload["entity_type"],
        entity_id=str(payload["entity_id"]),
        old_hashes=list(payload.get("old_hashes") or []),
        new_hashes=list(payload.get("new_hashes") or []),
        owner_id=payload.get("owner_id"),
        private=payload.get("private"),
    )
