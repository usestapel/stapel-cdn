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

import json
import logging
import os
from dataclasses import dataclass

from django.core.exceptions import ValidationError

from .conf import cdn_settings

logger = logging.getLogger(__name__)

#: Wall-clock ceiling for one decode + encode, seconds. The decode runs in a
#: child process (``_sanitize_worker``): fuzzing found libvips aborting the
#: interpreter on damaged input (glib "VIPS-WARNING (recursed)"), and libvips
#: offers no safe in-process interrupt, so a crash, hang or memory blow-up
#: costs one disposable process and refuses the upload. Hard bounds besides the
#: timeout: the pixel cap (``MAX_IMAGE_PIXELS``) and the upload size cap.
TIME_BUDGET = 30.0

_WORKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_sanitize_worker.py")


class LocationStripRefused(ValidationError):
    """The image could not be made metadata-free; it must not be stored."""

    def __init__(self, reason: str):
        super().__init__(f"Image refused: {reason}")
        self.reason = reason


@dataclass(frozen=True)
class Sanitized:
    data: bytes
    extension: str
    width: int
    height: int


def _run_worker(mode_args: list[str], data: bytes) -> bytes:
    """Run the child decoder; return its stdout or raise a refusal."""
    import subprocess
    import sys

    cmd = [sys.executable, "-I", _WORKER, *mode_args]
    try:
        done = subprocess.run(  # noqa: S603 -- fixed argv, no shell
            cmd, input=data, capture_output=True, timeout=TIME_BUDGET,
            env={**os.environ, "VIPS_WARNING": "0"},
        )
    except subprocess.TimeoutExpired as exc:
        raise LocationStripRefused(f"time budget of {TIME_BUDGET}s exceeded") from exc
    if done.returncode == 3:
        raise LocationStripRefused(done.stderr.decode("utf-8", "replace").strip()[:300])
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
    return Sanitized(body, meta["ext"], int(meta["w"]), int(meta["h"]))
