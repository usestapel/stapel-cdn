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
* WebP -> WebP, lossless when the source is, else quality 95
* GIF  -> GIF with all frames when this libvips can write GIF, else a PNG of
  the first frame
* HEIC / HEIF / AVIF -> JPEG, quality 95 (alpha flattened on white); not every
  libvips can write HEIF, and a JPEG is what every browser shows

The result is read back and refused when any metadata field or marker is
still there. Anything that cannot be decoded, exceeds the pixel cap or the
time budget raises :class:`LocationStripRefused`; the caller must not store
the input.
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
#: and ``MAX_IMAGE_SIZE`` (applied to the output as well).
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
    """The re-encoded image exceeds ``MAX_IMAGE_SIZE``."""


class LocationStripUnavailable(LocationStripRefused):
    """The sanitiser cannot run in this deployment; the file was never judged.

    No image stack in the sanitiser's interpreter, the child cannot be started,
    or it failed before reading the image. An operator's problem: callers
    answer ``503 error.503.image_decoder_unavailable``, never "bad file".
    """


class LocationStripNoImageStack(LocationStripUnavailable):
    """pyvips/libvips is not importable where the sanitiser runs."""


#: Exit codes of ``_sanitize_worker`` (kept in step with the worker).
_EXIT_REFUSED = 3
_EXIT_NO_IMAGE_STACK = 4


@dataclass(frozen=True)
class Sanitized:
    data: bytes
    extension: str
    width: int
    height: int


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


def _acquire_slot() -> threading.BoundedSemaphore:
    global _slots
    with _slots_lock:
        if _slots is None:
            _slots = threading.BoundedSemaphore(max(1, int(cdn_settings.SANITIZE_MAX_CONCURRENCY)))
        slots = _slots
    if not slots.acquire(timeout=float(cdn_settings.SANITIZE_QUEUE_WAIT_S)):
        raise LocationStripBusy("all image sanitiser slots are busy; retry shortly")
    return slots


def _unavailable(reason: str, cls=LocationStripUnavailable) -> LocationStripUnavailable:
    logger.error(
        "image sanitiser unavailable, uploads are refused with 503 until an "
        "operator fixes it: %s (interpreter %s)", reason, _interpreter(),
    )
    return cls(reason)


def _run_worker(mode_args: list[str], data: bytes) -> bytes:
    """Run the child decoder; return its stdout or raise a refusal.

    Only exit 3 (the worker judged the input) and a signal (libvips aborting on
    damaged input) blame the file. Everything else means the sanitiser could
    not run and raises :class:`LocationStripUnavailable`.
    """
    import subprocess

    from . import decoders

    if not cdn_settings.SANITIZE_PYTHON and not decoders.available():
        raise _unavailable("pyvips is not importable in this interpreter", LocationStripNoImageStack)
    timeout = float(cdn_settings.SANITIZE_TIMEOUT_S)
    slots = _acquire_slot()
    try:
        try:
            done = subprocess.run(  # noqa: S603 -- fixed argv, no shell
                [_interpreter(), "-I", "-m", "stapel_cdn._sanitize_worker", *mode_args],
                input=data, capture_output=True, timeout=timeout, env=_child_env(),
            )
        except subprocess.TimeoutExpired as exc:
            raise LocationStripRefused(f"time budget of {timeout}s exceeded") from exc
        except OSError as exc:
            raise _unavailable(f"cannot start the image decoder: {exc}") from exc
    finally:
        slots.release()
    if done.returncode == 0:
        return done.stdout
    stderr = done.stderr.decode("utf-8", "replace").strip()
    if done.returncode == _EXIT_REFUSED:
        raise LocationStripRefused(stderr[:300])
    if done.returncode < 0:
        raise LocationStripRefused(f"image decoder crashed (signal {-done.returncode})")
    if done.returncode == _EXIT_NO_IMAGE_STACK:
        raise _unavailable(
            stderr[:300] or "no image stack in the sanitiser's interpreter",
            LocationStripNoImageStack,
        )
    raise _unavailable(f"image decoder failed (exit {done.returncode}): {stderr[-300:]}")


def metadata_fields(data: bytes) -> list[str]:
    """Names of metadata a libvips read-back (and a marker scan) finds in ``data``.

    Empty list means clean. Used by the backfill command to judge originals
    and variants, and by tests. Decodes out of process like
    :func:`sanitize_image`.
    """
    out = _run_worker(["inspect"], data)
    return json.loads(out.split(b"\n", 1)[0])["fields"]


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


def sanitize_image(data: bytes) -> Sanitized:
    """A metadata-free re-encode of ``data``; raises :class:`LocationStripRefused`."""
    kind = _kind(data)
    out = _run_worker(["sanitize", kind, str(int(cdn_settings.MAX_IMAGE_PIXELS))], data)
    header, _, body = out.partition(b"\n")
    try:
        meta = json.loads(header)
    except ValueError as exc:
        raise LocationStripRefused("image decoder returned garbage") from exc
    if not body:
        raise LocationStripRefused("image decoder returned no image")
    limit = int(cdn_settings.MAX_IMAGE_SIZE)
    if len(body) > limit:
        raise LocationStripTooLarge(f"re-encoded image is {len(body)} bytes, over the {limit} cap")
    return Sanitized(body, meta["ext"], int(meta["w"]), int(meta["h"]))


def sanitize_upload(uploaded):
    """``uploaded`` replaced by its sanitised twin (a ``ContentFile``), or itself.

    Called by the upload routes BEFORE the quota check and before the sibling
    group lock is taken, so a slow decode never holds the lock and quota is
    accounted on the stored size. The result carries ``_stapel_sanitized`` so
    ``Image.save`` does not do the work twice; it also carries ``name`` with
    the stored extension (HEIC/AVIF -> ``.jpg``).
    """
    if not cdn_settings.STRIP_LOCATION_METADATA or getattr(uploaded, "_stapel_sanitized", False):
        return uploaded
    from django.core.files.base import ContentFile

    uploaded.seek(0)
    raw = uploaded.read()
    uploaded.seek(0)
    try:
        clean = sanitize_image(raw)
    except LocationStripUnavailable as exc:
        exc.extension = os.path.splitext(uploaded.name or "")[1].lower()
        raise
    stem = os.path.splitext(os.path.basename(uploaded.name))[0]
    out = ContentFile(clean.data, name=stem + clean.extension)
    out._stapel_sanitized = True
    out.client_name = os.path.basename(uploaded.name)  # what the client called it
    out.sanitized = clean
    return out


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
