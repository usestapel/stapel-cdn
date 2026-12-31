"""How the signed route answers: whole, or one byte range.

A player asks for a range to start and to seek; some play nothing without a
``206``. One range is served (:func:`parse_range`). Several in one request, or
a header that is not a byte range, get the whole file, as RFC 9110 allows.
``HEAD`` answers with the headers of the whole file: ranges are defined for
``GET`` only.

The bytes are streamed in blocks, never held whole: from an open file, or from
a storage without local paths by a ranged request where its files offer one
(an S3 object).
"""
from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass

from asgiref.sync import sync_to_async
from django.core.handlers.asgi import ASGIRequest
from django.http import FileResponse, HttpResponse, StreamingHttpResponse

BLOCK = 64 * 1024

#: A range that starts after the end of the file.
UNSATISFIABLE = object()
_RANGE = re.compile(r"\s*bytes\s*=\s*([0-9]*)\s*-\s*([0-9]*)\s*", re.IGNORECASE)


@dataclass(frozen=True)
class StoredFile:
    """A stored file a valid token names. ``local``: it can be opened at
    ``path``; on a storage without local paths that is only its place."""

    name: str
    path: str
    local: bool
    size: int
    #: What tells one content under ``name`` from the next.
    version: str
    #: The name it is given to the reader under, where that is not its own.
    shown_as: str | None = None

    @property
    def etag(self) -> str:
        """Strong, opaque: neither the path nor a time is readable from it."""
        facts = f"{self.name}\0{self.size}\0{self.version}"
        return f'"{hashlib.sha256(facts.encode()).hexdigest()[:32]}"'


def parse_range(header: str, size: int):
    """``(first, last)``, :data:`UNSATISFIABLE`, or None for the whole file."""
    match = _RANGE.fullmatch(header or "")
    if match is None or match.groups() == ("", ""):
        return None
    try:
        first, last = (int(part) if part else None for part in match.groups())
    except ValueError:  # more digits than int() reads
        return None
    if first is None:
        if last == 0:
            return UNSATISFIABLE
        return (max(size - last, 0), size - 1) if size else None
    if last is not None and last < first:
        return None
    if first >= size:
        return UNSATISFIABLE
    return first, size - 1 if last is None else min(last, size - 1)


def _requested_range(request, stored: StoredFile):
    header = request.headers.get("Range")
    if request.method != "GET" or not header:
        return None
    condition = request.headers.get("If-Range")
    if condition is not None and condition.strip() != stored.etag:
        return None  # another content than the client has a part of
    return parse_range(header, stored.size)


def _blocks(stored: StoredFile, first: int, length: int):
    if not length:
        return
    if stored.local:
        source = open(stored.path, "rb")
    else:
        from . import storage

        source = storage.video_storage.open(stored.name, "rb")
    with source:
        remote = getattr(source, "obj", None)
        if remote is not None:
            part = remote.get(Range=f"bytes={first}-{first + length - 1}")["Body"]
            try:
                yield from part.iter_chunks(BLOCK)
            finally:
                part.close()
            return
        source.seek(first)
        while length:
            block = source.read(min(BLOCK, length))
            if not block:
                return
            length -= len(block)
            yield block


async def _async(blocks):
    """The same blocks for an ASGI server, where a plain iterator would be
    collected in memory before the first byte is sent."""
    step = sync_to_async(lambda: next(blocks, None), thread_sensitive=False)
    try:
        while (block := await step()) is not None:
            yield block
    finally:
        await sync_to_async(blocks.close, thread_sensitive=False)()


def respond(request, stored: StoredFile, *, content_type: str, download: str | None = None):
    """The answer to a ``GET`` or ``HEAD`` of ``stored``. With ``download`` it
    is saved under that name, without it it renders in place."""
    from django.utils.http import content_disposition_header

    from .protected import accel_path

    handed_over = accel_path(stored.path) if stored.local else None
    django_request = getattr(request, "_request", request)
    streamed_async = isinstance(django_request, ASGIRequest)
    part = None if handed_over else _requested_range(request, stored)
    if handed_over:
        # nginx adds the length, the validator and the range itself.
        response = HttpResponse(content_type=content_type)
        response["X-Accel-Redirect"] = handed_over
    elif part is UNSATISFIABLE:
        response = HttpResponse(status=416)
        response["Content-Range"] = f"bytes */{stored.size}"
    elif request.method == "HEAD":
        response = HttpResponse(content_type=content_type)
        response["Content-Length"] = stored.size
    elif part is None and stored.local and not streamed_async:
        # The server may hand an open file to the kernel (wsgi.file_wrapper).
        response = FileResponse(open(stored.path, "rb"), content_type=content_type)  # noqa: SIM115
    else:
        first, last = part or (0, stored.size - 1)
        blocks = _blocks(stored, first, last - first + 1)
        response = StreamingHttpResponse(
            _async(blocks) if streamed_async else blocks,
            status=206 if part else 200, content_type=content_type,
        )
        response["Content-Length"] = last - first + 1
        if part:
            response["Content-Range"] = f"bytes {first}-{last}/{stored.size}"
            # GZipMiddleware reads this after the view: a compressed part is
            # not the part Content-Range names.
            django_request.META["HTTP_ACCEPT_ENCODING"] = "identity"
    if response.status_code != 416:
        response["Content-Disposition"] = content_disposition_header(
            download is not None, stored.shown_as or download or os.path.basename(stored.name)
        )
    if not handed_over:
        response["Accept-Ranges"] = "bytes"
        if response.status_code != 416:
            response["ETag"] = stored.etag
    response["Cache-Control"] = "private, no-store"
    response["X-Robots-Tag"] = "noindex"
    return response


def stored_file(name: str, path: str) -> StoredFile | None:
    """The file ``name``: at ``path``, or, on a storage without local paths,
    asked of the storage. None when there is none."""
    from . import storage
    from .storage_identity import has_paths

    # A video that was published since its link was signed is in the default storage.
    held_in = storage.video_storage.holder(name)
    if has_paths(held_in):
        if not os.path.isfile(path):
            return None
        facts = os.stat(path)
        return StoredFile(name, path, True, facts.st_size, str(facts.st_mtime_ns))
    if not held_in.exists(name):
        return None
    return StoredFile(
        name, path, False, held_in.size(name),
        held_in.get_modified_time(name).isoformat(),
    )
