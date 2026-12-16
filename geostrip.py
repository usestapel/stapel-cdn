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

Larger than ``MAX_STORED_PIXELS`` -> downscaled first (orientation applied);
over the stored-size budget -> the quality ladder, then bounded downscales
(``_sanitize_worker``). The same child reads the source metadata it is about
to drop (``stapel_cdn.source_metadata``), so EXIF is never parsed here.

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
#: (``MAX_IMAGE_PIXELS``), ``MAX_STORED_PIXELS`` and the stored-size budget
#: (``MAX_STORED_IMAGE_SIZE``, default ``MAX_IMAGE_SIZE``).
#: Environment variables the child may see: no application secrets.
_ENV_ALLOW = ("PATH", "HOME", "TMPDIR", "TEMP", "TMP", "LANG", "LD_LIBRARY_PATH", "SYSTEMROOT")
_ENV_ALLOW_PREFIXES = ("LC_", "VIPS_", "DYLD_", "MAGICK_", "G_", "COVERAGE_")

_slots_lock = threading.Lock()
_slots: threading.BoundedSemaphore | None = None


#: A real 16x16 HEIC (HEVC) for the boot check: can this libvips decode what an
#: iPhone uploads? Trusted bytes, decoded in-process.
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


def _run_worker(mode_args: list[str], data: bytes, queue_wait: float | None = None) -> bytes:
    """Run the child decoder; return its stdout or raise a refusal."""
    import subprocess

    timeout = float(cdn_settings.SANITIZE_TIMEOUT_S)
    slots = _acquire_slot(queue_wait)
    try:
        try:
            done = subprocess.run(  # noqa: S603 -- fixed argv, no shell
                [_interpreter(), "-I", "-m", "stapel_cdn._sanitize_worker", *mode_args],
                input=data, capture_output=True, timeout=timeout, env=_child_env(),
            )
        except subprocess.TimeoutExpired as exc:
            raise LocationStripRefused(f"time budget of {timeout}s exceeded") from exc
        except OSError as exc:
            raise LocationStripRefused(f"cannot start the image decoder: {exc}") from exc
    finally:
        slots.release()
    if done.returncode == 3:
        raise LocationStripRefused(done.stderr.decode("utf-8", "replace").strip()[:300])
    if done.returncode == 4:
        raise LocationStripTooManyPixels(done.stderr.decode("utf-8", "replace").strip()[:300])
    if done.returncode != 0:
        raise LocationStripRefused(f"image decoder failed (exit {done.returncode})")
    return done.stdout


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


def sanitize_image(data: bytes, *, queue_wait: float | None = None) -> Sanitized:
    """A metadata-free re-encode of ``data``; raises :class:`LocationStripRefused`.

    Larger than ``MAX_STORED_PIXELS`` -> downscaled (orientation applied
    first). Over the stored-size budget -> JPEG/WebP quality steps down
    through ``_sanitize_worker.QUALITY_LADDER``, then the image is downscaled
    in bounded steps. Only when all of that still does not fit (in practice:
    lossless or animated formats) is it refused, logged with the attempts.
    The source metadata is extracted by the same child when
    ``PRESERVE_SOURCE_METADATA`` is on.
    """
    from .source_metadata import validate_report, validate_source_metadata

    kind = _kind(data)
    budget = stored_size_budget()
    timeout = float(cdn_settings.SANITIZE_TIMEOUT_S)
    want_meta = preserve_source_metadata()
    out = _run_worker(
        [
            "sanitize", kind, str(int(cdn_settings.MAX_IMAGE_PIXELS)),
            str(max_stored_pixels() or 0), str(budget),
            str(max(0.5, timeout * 0.6)), "1" if want_meta else "0",
        ],
        data,
        queue_wait,
    )
    header, _, rest = out.partition(b"\n")
    try:
        meta = json.loads(header)
        meta_bytes = int(meta.get("meta_bytes", 0))
        if meta_bytes < 0:
            raise ValueError("negative meta_bytes")
    except (ValueError, TypeError, AttributeError) as exc:
        raise LocationStripRefused("image decoder returned garbage") from exc
    raw_meta, body = rest[:meta_bytes], rest[meta_bytes:]
    if not body:
        raise LocationStripRefused("image decoder returned no image")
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
        body, meta["ext"], int(meta["w"]), int(meta["h"]),
        source_metadata=validate_source_metadata(raw_meta) if want_meta else None,
        report=validate_report(report) if report is not None else None,
    )


def sanitize_upload(uploaded, *, provenance: dict | None = None, queue_wait: float | None = None):
    """``uploaded`` replaced by its sanitised twin (a ``ContentFile``), or itself.

    Called by the upload routes BEFORE the quota check and before the sibling
    group lock is taken, so a slow decode never holds the lock and quota is
    accounted on the stored size. The result carries ``_stapel_sanitized`` so
    ``Image.save`` does not do the work twice; it also carries ``name`` with
    the stored extension (HEIC/AVIF -> ``.jpg``).

    ``provenance`` (server-side imports) is recorded in the source metadata
    under ``import``; ``queue_wait`` overrides ``SANITIZE_QUEUE_WAIT_S``.
    """
    if not cdn_settings.STRIP_LOCATION_METADATA or getattr(uploaded, "_stapel_sanitized", False):
        return uploaded
    from django.core.files.base import ContentFile

    uploaded.seek(0)
    raw = uploaded.read()
    uploaded.seek(0)
    clean = sanitize_image(raw, queue_wait=queue_wait)
    if provenance is not None and preserve_source_metadata():
        from dataclasses import replace

        from .source_metadata import with_import_provenance

        clean = replace(clean, source_metadata=with_import_provenance(clean.source_metadata, provenance))
    stem = os.path.splitext(os.path.basename(uploaded.name))[0]
    out = ContentFile(clean.data, name=stem + clean.extension)
    out._stapel_sanitized = True
    out.client_name = os.path.basename(uploaded.name)  # what the client called it
    out.sanitized = clean
    return out


def heic_decodes() -> bool:
    """Whether this libvips decodes HEVC HEIC (heifload plus a HEVC plugin)."""
    try:
        import pyvips

        pyvips.Image.new_from_buffer(HEIC_PROBE, "").write_to_buffer(".png")
    except Exception:
        return False
    return True
