"""Location privacy by construction: re-encode, never parse.

``sanitize_image(data)`` decodes an upload with libvips and writes a fresh
file that carries pixels and the ICC profile only. No metadata byte of the
input is copied, so there is nothing to find: EXIF/GPS, XMP, IPTC, Photoshop
resources, MPF secondary images, thumbnails, trailers after EOI and chunks
after IEND all go with the old container. Orientation is baked into the
pixels (``autorot``) because the tag goes too.

Output format per input format (decided from the bytes, never the filename):

* JPEG -> JPEG, quality 95 (one generation of loss)
* PNG  -> PNG (lossless)
* WebP -> WebP, lossless when the source is (lossy when only that fits the
  stored-size budget), else quality 95
* GIF  -> GIF with all frames when this libvips can write GIF, else a PNG of
  the first frame
* HEIC / HEIF / AVIF -> JPEG, quality 95 (alpha flattened on white); not every
  libvips can write HEIF, and a JPEG is what every browser shows

Larger than ``MAX_STORED_PIXELS`` -> downscaled first (orientation applied);
over the stored-size budget -> the quality ladder (lossy) or the maximum
compression (lossless), then bounded downscales (``_sanitize_worker``;
:func:`sanitize_image` says exactly what can still be refused). The same child reads the source metadata it is about
to drop (``stapel_cdn.source_metadata``), so EXIF is never parsed here.

The result is read back and refused when any metadata field or marker is
still there. Anything that cannot be decoded or exceeds the pixel cap raises
:class:`LocationStripRefused`; a sanitiser that cannot run, runs out of time
or is killed by the OOM killer raises :class:`LocationStripUnavailable` (503).
Either way the caller must not store the input.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import threading
from dataclasses import dataclass

from django.core.exceptions import ValidationError

from .conf import cdn_settings

logger = logging.getLogger(__name__)

#: The decode runs in a child process (``_sanitize_worker``): fuzzing found
#: libvips aborting the interpreter on damaged input (glib "VIPS-WARNING
#: (recursed)"), and libvips offers no safe in-process interrupt, so a crash,
#: hang or memory blow-up costs one disposable process and refuses the upload.
#: Bounds: ``SANITIZE_TIMEOUT_S``, ``SANITIZE_MAX_CONCURRENCY``, the pixel cap
#: (``MAX_IMAGE_PIXELS``), ``MAX_STORED_PIXELS`` and the stored-size budget
#: (``MAX_STORED_IMAGE_SIZE``, default ``MAX_IMAGE_SIZE``).
#: Environment variables the child may see: no application secrets.
_ENV_ALLOW = ("PATH", "HOME", "TMPDIR", "TEMP", "TMP", "LANG", "LD_LIBRARY_PATH", "SYSTEMROOT")
_ENV_ALLOW_PREFIXES = ("LC_", "VIPS_", "DYLD_", "MAGICK_", "G_", "COVERAGE_")

_slots_lock = threading.Lock()
_slots: threading.BoundedSemaphore | None = None


#: A real 16x16 HEIC (HEVC) for the boot check: can this libvips decode what an
#: iPhone uploads? Decoded by the sanitiser child (:func:`sanitizer_capabilities`).
HEIC_PROBE = base64.b64decode(
    "AAAAJGZ0eXBoZWljAAAAAG1pZjFNaVBybWlhZk1pSEJoZWljAAABw21ldGEAAAAAAAAAIWhkbHIA"
    "AAAAAAAAAHBpY3QAAAAAAAAAAAAAAAAAAAAAJGRpbmYAAAAcZHJlZgAAAAAAAAABAAAADHVybCAA"
    "AAABAAAADnBpdG0AAAAAAAEAAAA4aWluZgAAAAAAAgAAABVpbmZlAgAAAAABAABodmMxAAAAABVp"
    "bmZlAgAAAQACAABFeGlmAAAAABppcmVmAAAAAAAAAA5jZHNjAAIAAQABAAAA5mlwcnAAAADFaXBj"
    "bwAAABNjb2xybmNseAACAAIABoAAAAAMY2xsaQDLAEAAAAAUaXNwZQAAAAAAAAAQAAAAEAAAAAlp"
    "cm90AAAAABBwaXhpAAAAAAMICAgAAABxaHZjQwEDcAAAALAAAAAAAB7wAPz9+PgAAAsDoAABABdA"
    "AQwB//8DcAAAAwCwAAADAAADAB5wJKEAAQAjQgEBA3AAAAMAsAAAAwAAAwAeoBQgQcCTDOIe5FlU"
    "3AgIGAKiAAEACUQBwGFyyEBTJAAAABlpcG1hAAAAAAAAAAEAAQaBAgMFhoQAAAAsaWxvYwAAAABE"
    "AAACAAEAAAABAAACPwAAAK4AAgAAAAEAAAH3AAAASAAAAAFtZGF0AAAAAAAAAQYAAAAGRXhpZgAA"
    "TU0AKgAAAAgABAEGAAMAAAABAAIAAAESAAMAAAABAAEAAAFCAAQAAAABAAACAAFDAAQAAAABAAAC"
    "AAAAAAAAAACqKAGvoROQGmG1UxXrw1rVoP4nlBgCHfR7QtW0hF7QfMEsi2T0ZsZKEnYz0ppMMDUS"
    "viHaeXDNnDewMP4fevi2NOpF/9pzUe6n7z0xv/O1URvrV4mPOzPUP2N6ETHYAziHottTxVEPh0sk"
    "C15sD04NPvhdfb4yFVzcge/4yQt+SxO1Xt//efL//ljT/+l9vZ//2RT/+jL//NXX+icc32ldk9O5"
    "OjZ8O4LZPNg="
)


class LocationStripRefused(ValidationError):
    """The image could not be made metadata-free; it must not be stored."""

    def __init__(self, reason: str):
        super().__init__(f"Image refused: {reason}")
        self.reason = reason


class LocationStripBusy(LocationStripRefused):
    """Every decoder slot is taken; the caller may retry."""


class LocationStripTooLarge(LocationStripRefused):
    """The re-encoded image still exceeds the stored-size budget after the
    quality ladder and the downscale steps (``MAX_STORED_IMAGE_SIZE``)."""


class LocationStripTooManyPixels(LocationStripRefused):
    """The image exceeds ``MAX_IMAGE_PIXELS`` (the decompression-bomb cap)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        import re

        found = re.search(r"\((\d+)x(\d+)\)", reason)
        self.width, self.height = (int(found[1]), int(found[2])) if found else (None, None)


class OriginalNameTaken(LocationStripRefused):
    """The converted original's name belongs to another stored file."""

    def __init__(self):
        super().__init__("the converted original's name belongs to another stored file")


class LocationStripUnavailable(LocationStripRefused):
    """The sanitiser cannot run in this deployment; the file was never judged.

    No image stack in the sanitiser's interpreter, the child cannot be started,
    or it failed before reading the image. An operator's problem: callers
    answer ``503 error.503.image_decoder_unavailable``, never "bad file".
    """


class LocationStripNoImageStack(LocationStripUnavailable):
    """pyvips/libvips is not importable where the sanitiser runs."""


class LocationStripInterrupted(LocationStripUnavailable):
    """The child was stopped before it judged the file: the time budget
    (``SANITIZE_TIMEOUT_S`` or an import's remaining deadline) ran out, or it
    was killed by SIGKILL (in practice the kernel OOM killer). Capacity, not
    the file: 503, and the client may retry."""


#: Exit codes of ``_sanitize_worker`` (kept in step with the worker's
#: ``EXIT_CODES``; ``tests/test_strip_location.py`` pins both tables).
_EXIT_OK = 0
_EXIT_REFUSED = 3
_EXIT_NO_IMAGE_STACK = 4
_EXIT_TOO_MANY_PIXELS = 5
#: What each exit means to the caller: the exception class it raises.
EXIT_MEANINGS = {
    _EXIT_OK: None,
    _EXIT_REFUSED: LocationStripRefused,
    _EXIT_NO_IMAGE_STACK: LocationStripNoImageStack,
    _EXIT_TOO_MANY_PIXELS: LocationStripTooManyPixels,
}
#: Signals that stop the child for reasons outside the file. SIGSEGV, SIGABRT
#: and SIGBUS stay with the file (libvips failing on damaged input).
_INFRASTRUCTURE_SIGNALS = frozenset({9})  # SIGKILL


@dataclass(frozen=True)
class Sanitized:
    data: bytes
    extension: str
    width: int
    height: int
    #: Validated source metadata (``source_metadata``), ``None`` when
    #: preservation is off or nothing trustworthy came back.
    source_metadata: dict | None = None
    #: What the re-encode did (``source_metadata.ReencodeReport``).
    report: dict | None = None


def _interpreter() -> str:
    import sys

    configured = cdn_settings.SANITIZE_PYTHON
    if configured:
        return str(configured)
    exe = sys.executable or ""
    if os.path.basename(exe).lower().startswith("python"):
        return exe
    return os.path.join(sys.prefix, "bin", "python")


def _child_env() -> dict:
    env = {
        k: v for k, v in os.environ.items()
        if k in _ENV_ALLOW or k.startswith(_ENV_ALLOW_PREFIXES)
    }
    env["VIPS_WARNING"] = "0"
    return env


def _acquire_slot(queue_wait: float | None = None) -> threading.BoundedSemaphore:
    global _slots
    with _slots_lock:
        if _slots is None:
            _slots = threading.BoundedSemaphore(max(1, int(cdn_settings.SANITIZE_MAX_CONCURRENCY)))
        slots = _slots
    wait = float(cdn_settings.SANITIZE_QUEUE_WAIT_S if queue_wait is None else queue_wait)
    if not slots.acquire(timeout=wait):
        raise LocationStripBusy("all image sanitiser slots are busy; retry shortly")
    return slots


def _unavailable(reason: str, cls=None) -> LocationStripUnavailable:
    cls = cls or LocationStripUnavailable
    logger.error(
        "image sanitiser unavailable, uploads are refused with 503 until an "
        "operator fixes it: %s (interpreter %s)", reason, _interpreter(),
    )
    return cls(reason)


def _interrupted(reason: str) -> LocationStripInterrupted:
    logger.warning(
        "image sanitiser interrupted, the upload is refused with 503 and may be "
        "retried: %s (SANITIZE_TIMEOUT_S, the host's memory limit)", reason,
    )
    return LocationStripInterrupted(reason)


def _run_worker(
    mode_args: list[str], data: bytes, queue_wait: float | None = None, timeout: float | None = None
) -> bytes:
    """Run the child decoder; return its stdout or raise a refusal.

    Only exit 3/5 (the worker judged the input) and a crash signal (SIGSEGV,
    SIGABRT, SIGBUS: libvips failing on damaged input) blame the file. A child
    stopped by the timeout or killed by SIGKILL (the kernel OOM killer) raises
    :class:`LocationStripInterrupted`; everything else means the sanitiser
    could not run and raises :class:`LocationStripUnavailable`. Both are 503.
    """
    import subprocess

    from . import decoders

    if not cdn_settings.SANITIZE_PYTHON and not decoders.available():
        raise _unavailable("pyvips is not importable in this interpreter", LocationStripNoImageStack)
    timeout = float(cdn_settings.SANITIZE_TIMEOUT_S if timeout is None else timeout)
    slots = _acquire_slot(queue_wait)
    try:
        try:
            done = subprocess.run(  # noqa: S603 -- fixed argv, no shell
                [_interpreter(), "-I", "-m", "stapel_cdn._sanitize_worker", *mode_args],
                input=data, capture_output=True, timeout=timeout, env=_child_env(),
            )
        except subprocess.TimeoutExpired as exc:
            raise _interrupted(f"time budget of {timeout}s exceeded") from exc
        except OSError as exc:
            raise _unavailable(f"cannot start the image decoder: {exc}") from exc
    finally:
        slots.release()
    return _classify_exit(done.returncode, done.stdout, done.stderr)


def _classify_exit(returncode: int, stdout: bytes, stderr_bytes: bytes) -> bytes:
    """Map a worker exit to its stdout or the refusal it means (see :data:`EXIT_MEANINGS`)."""
    if returncode == _EXIT_OK:
        return stdout
    stderr = stderr_bytes.decode("utf-8", "replace").strip()
    if returncode == _EXIT_REFUSED:
        raise LocationStripRefused(stderr[:300])
    if returncode == _EXIT_TOO_MANY_PIXELS:
        raise LocationStripTooManyPixels(stderr[:300])
    if returncode == _EXIT_NO_IMAGE_STACK:
        raise _unavailable(
            stderr[:300] or "no image stack in the sanitiser's interpreter",
            LocationStripNoImageStack,
        )
    if returncode < 0:
        if -returncode in _INFRASTRUCTURE_SIGNALS:
            raise _interrupted(f"image decoder killed (signal {-returncode})")
        raise LocationStripRefused(f"image decoder crashed (signal {-returncode})")
    raise _unavailable(f"image decoder failed (exit {returncode}): {stderr[-300:]}")


def metadata_fields(data: bytes) -> list[str]:
    """Names of metadata a libvips read-back (and a marker scan) finds in ``data``.

    Empty list means clean. Used by the backfill command to judge originals
    and variants, and by tests. Decodes out of process like
    :func:`sanitize_image`.
    """
    out = _run_worker(["inspect"], data)
    return json.loads(out.split(b"\n", 1)[0])["fields"]


def carries_strippable_image(file) -> bool:
    """Whether an open file's first bytes are an image the sanitiser re-encodes
    (JPEG, PNG, WebP, GIF, HEIC/HEIF/AVIF). Name and content type are not asked."""
    from . import decoders

    try:
        _kind(decoders.read_head(file))
    except LocationStripRefused:
        return False
    return True


def _kind(data: bytes) -> str:
    from . import decoders

    ext = decoders.sniff(data[: decoders.SNIFF_BYTES])
    if ext in (".jpg", ".jpeg"):
        return "jpeg"
    if ext == ".png":
        return "png"
    if ext == ".webp":
        return "webp"
    if ext == ".gif":
        return "gif"
    if ext in (".heic", ".heif", ".avif"):
        return "heif"
    raise LocationStripRefused("not a recognised image format")


def _optional_int(value) -> int | None:
    """A positive int, or ``None`` for ``None``/``0``/``""``/``"none"``/``"off"``."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip().lower()
        if value in ("", "none", "off", "0"):
            return None
    number = int(value)
    return number if number > 0 else None


def max_stored_pixels() -> int | None:
    """``MAX_STORED_PIXELS``: larger originals are downscaled to it; ``None`` keeps all."""
    return _optional_int(cdn_settings.MAX_STORED_PIXELS)


def stored_size_budget() -> int:
    """``MAX_STORED_IMAGE_SIZE``, falling back to ``MAX_IMAGE_SIZE``."""
    return _optional_int(cdn_settings.MAX_STORED_IMAGE_SIZE) or int(cdn_settings.MAX_IMAGE_SIZE)


def preserve_source_metadata() -> bool:
    return bool(cdn_settings.PRESERVE_SOURCE_METADATA)


#: What the child may answer as the stored extension.
_STORED_EXTENSIONS = frozenset({".jpg", ".png", ".webp", ".gif"})
#: No byte budget (the stored-size policy off): larger than any file.
_NO_BUDGET = 2 ** 62


def sanitize_image(
    data: bytes,
    *,
    queue_wait: float | None = None,
    stored_size_policy: bool = True,
    timeout: float | None = None,
    want_metadata: bool | None = None,
) -> Sanitized:
    """A metadata-free re-encode of ``data``; raises :class:`LocationStripRefused`.

    With ``stored_size_policy`` (the default; upload routes and imports):

    * larger than ``MAX_STORED_PIXELS`` -> downscaled (orientation first);
    * over the stored-size budget (``MAX_STORED_IMAGE_SIZE``) -> lossy stills
      (JPEG, HEIC/AVIF -> JPEG, lossy WebP) step through
      ``_sanitize_worker.QUALITY_LADDER``; a lossless PNG is re-encoded at
      maximum compression; a lossless WebP gets maximum compression and then
      the quality ladder (lossy); then a still is downscaled in at most
      ``MAX_DOWNSCALE_STEPS`` steps;
    * animated images are never resized: an animated WebP steps through the
      encodes above (lossless first when every frame is), an animated GIF
      gets one encode;
    * the loop stops at 60 % of the time budget.

    Whatever is still over the budget after that is refused
    (:class:`LocationStripTooLarge`) and logged with every attempt: in
    practice an animated image too large for the budget, or a still the
    deadline cut short. ``stored_size_policy=False`` (the strip command's
    default for old originals) keeps the resolution and has no byte budget:
    one encode at quality 95 / lossless.

    ``timeout`` overrides ``SANITIZE_TIMEOUT_S`` (an import's remaining
    deadline); ``want_metadata`` overrides ``PRESERVE_SOURCE_METADATA``.
    """
    from .source_metadata import for_storage, validate_report, validate_source_metadata

    kind = _kind(data)
    budget = stored_size_budget() if stored_size_policy else _NO_BUDGET
    pixels = (max_stored_pixels() or 0) if stored_size_policy else 0
    timeout = float(cdn_settings.SANITIZE_TIMEOUT_S if timeout is None else timeout)
    want_meta = preserve_source_metadata() if want_metadata is None else bool(want_metadata)
    out = _run_worker(
        [
            "sanitize", kind, str(int(cdn_settings.MAX_IMAGE_PIXELS)),
            str(pixels), str(budget),
            str(max(0.5, timeout * 0.6)), "1" if want_meta else "0",
        ],
        data,
        queue_wait,
        timeout,
    )
    header, _, rest = out.partition(b"\n")
    try:
        meta = json.loads(header)
        if not isinstance(meta, dict):
            raise TypeError("header is not an object")
        meta_bytes = int(meta.get("meta_bytes", 0))
        if meta_bytes < 0:
            raise ValueError("negative meta_bytes")
        extension = meta["ext"]
        if extension not in _STORED_EXTENSIONS:
            raise ValueError(f"unexpected extension {extension!r}")
        width, height = int(meta["w"]), int(meta["h"])
        if width <= 0 or height <= 0:
            raise ValueError("non-positive dimensions")
    except (ValueError, TypeError, KeyError, OverflowError) as exc:
        raise LocationStripRefused("image decoder returned garbage") from exc
    raw_meta, body = rest[:meta_bytes], rest[meta_bytes:]
    if not body:
        raise LocationStripRefused("image decoder returned no image")
    if want_meta and meta.get("meta_error"):
        logger.warning(
            "source metadata not captured: the extraction failed (%s); the image is stored",
            str(meta["meta_error"])[:64],
        )
    report = meta.get("report")
    if len(body) > budget:
        attempts = (report or {}).get("attempts") if isinstance(report, dict) else None
        logger.warning(
            "re-encoded image refused: %d bytes over the %d byte budget; "
            "source %s, stored %sx%s, attempts %s",
            len(body), budget, (report or {}).get("source") if isinstance(report, dict) else None,
            meta.get("w"), meta.get("h"), attempts,
        )
        raise LocationStripTooLarge(f"re-encoded image is {len(body)} bytes, over the {budget} cap")
    return Sanitized(
        body, extension, width, height,
        source_metadata=for_storage(validate_source_metadata(raw_meta)) if want_meta else None,
        report=validate_report(report) if report is not None else None,
    )


def sanitize_upload(
    uploaded,
    *,
    provenance: dict | None = None,
    queue_wait: float | None = None,
    timeout: float | None = None,
    stored_size_policy: bool = True,
    want_metadata: bool | None = None,
):
    """``uploaded`` replaced by its sanitised twin (a ``ContentFile``), or itself.

    Called by the upload routes BEFORE the quota check and before the sibling
    group lock is taken, so a slow decode never holds the lock and quota is
    accounted on the stored size. The result carries ``_stapel_sanitized`` so
    ``Image.save`` does not do the work twice; it also carries ``name`` with
    the stored extension (HEIC/AVIF -> ``.jpg``).

    ``provenance`` marks a server-side import (``cdn.import_from_url``): its
    row has no owner, so the file's own metadata is not read at all and the
    source metadata is the ``import`` block only
    (:func:`stapel_cdn.source_metadata.import_provenance_only`).
    ``queue_wait`` overrides ``SANITIZE_QUEUE_WAIT_S``; ``timeout`` overrides
    ``SANITIZE_TIMEOUT_S``; ``stored_size_policy`` and ``want_metadata`` are
    :func:`sanitize_image`'s.
    """
    if not cdn_settings.STRIP_LOCATION_METADATA or getattr(uploaded, "_stapel_sanitized", False):
        return uploaded
    from django.core.files.base import ContentFile

    uploaded.seek(0)
    raw = uploaded.read()
    uploaded.seek(0)
    try:
        if provenance is None:
            clean = sanitize_image(
                raw, queue_wait=queue_wait, timeout=timeout,
                stored_size_policy=stored_size_policy, want_metadata=want_metadata,
            )
        else:
            from dataclasses import replace

            from .source_metadata import import_provenance_only

            clean = sanitize_image(raw, queue_wait=queue_wait, timeout=timeout, want_metadata=False)
            if preserve_source_metadata():
                clean = replace(clean, source_metadata=import_provenance_only(provenance))
    except LocationStripUnavailable as exc:
        exc.extension = os.path.splitext(uploaded.name or "")[1].lower()
        raise
    stem = os.path.splitext(os.path.basename(uploaded.name))[0]
    out = ContentFile(clean.data, name=stem + clean.extension)
    out._stapel_sanitized = True
    out.client_name = os.path.basename(uploaded.name)  # what the client called it
    out.sanitized = clean
    return out


def sanitize_file_upload(uploaded):
    """:func:`sanitize_upload` for the generic-file route.

    The bytes decide: an image the sanitiser reads is re-encoded, whatever it
    is called; anything else (documents, archives, TIFF, ...) is returned as
    is. Resolution is kept and no byte budget applies, because a file sent as
    a file is not a picture to be fitted for display. ``File`` has no place
    for source metadata, so none is read.
    """
    if not cdn_settings.STRIP_LOCATION_METADATA or not carries_strippable_image(uploaded):
        return uploaded
    return sanitize_upload(uploaded, stored_size_policy=False, want_metadata=False)


_capabilities: dict[str, dict] = {}


def sanitizer_capabilities() -> dict:
    """What the sanitiser's libvips can do: ``{"heic": bool, "libvips": "x.y.z"}``.

    Asked of the sanitiser child, never decoded here: this runs from the boot
    checks, and Celery runs those in the prefork parent right before it forks
    the pool. A libvips decode in that parent leaves a worker-thread pool the
    children inherit without its threads, and their first threaded libvips call
    hangs forever. Cached per interpreter; raises :class:`LocationStripRefused`
    (usually :class:`LocationStripUnavailable`) when the child cannot answer.
    """
    key = _interpreter()
    if key not in _capabilities:
        out = _run_worker(["probe"], HEIC_PROBE)
        _capabilities[key] = json.loads(out.split(b"\n", 1)[0])
    return _capabilities[key]


def heic_decodes() -> bool:
    """Whether the sanitiser's libvips decodes HEVC HEIC (heifload plus a HEVC plugin)."""
    try:
        return bool(sanitizer_capabilities()["heic"])
    except LocationStripRefused:
        return False
