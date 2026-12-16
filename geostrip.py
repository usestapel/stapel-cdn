"""Remove location metadata from image bytes without re-encoding them.

``strip_location(data)`` returns the same image with every geographic and
shooting-place field blanked, or ``data`` itself (the identical object) when
there was nothing to remove. Pixels are never touched, so a JPEG keeps its
exact entropy-coded scan, a PNG its IDAT, a WebP/HEIC/AVIF its codec payload.
The EXIF ``Orientation`` tag is left alone: a viewer that honours it keeps
displaying the picture the way the camera meant.

What is removed
---------------
* the EXIF GPS IFD (``GPSInfo``, tag 0x8825) -- the pointer entry is deleted
  from its IFD and the target IFD plus its out-of-line values are zeroed;
* EXIF ``SubjectLocation`` and ``MakerNote`` (vendor blobs sometimes carry
  position) and the IFD1 embedded thumbnail (a nested JPEG with its own EXIF);
* XMP location properties (``exif:GPS*``, ``photoshop:City/State/Country``,
  ``Iptc4xmpCore:Location``/``CountryCode``, ``Iptc4xmpExt:Location*``/
  ``LocationShown``/``LocationCreated``/``Sublocation``) -- blanked with spaces,
  so the packet keeps its length and stays well-formed;
* IPTC-IIM place datasets (2:92 sublocation, 2:90 city, 2:95 state,
  2:100/2:101 country) inside a JPEG's Photoshop APP13.

Everything is size-preserving except PNG, where the chunk list is rebuilt
(CRCs recomputed) and ImageMagick-style ``Raw profile type ...`` text chunks
are dropped. Supported containers: JPEG, PNG, WebP, HEIC/HEIF/AVIF, TIFF.
Anything else (GIF, BMP, ...) carries no EXIF and is returned unchanged.

A file that sniffs as a supported container but cannot be parsed raises
``GeoStripError``: the caller decides between failing closed and a re-encode.
"""
from __future__ import annotations

import re
import struct
import zlib


class GeoStripError(ValueError):
    """The bytes look like a supported image but their metadata cannot be walked."""


_TYPE_SIZE = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8, 13: 4, 16: 8, 17: 8, 18: 8}

_TAG_EXIF_IFD = 0x8769
_TAG_GPS_IFD = 0x8825
# Removed from whatever IFD carries them (entry deleted, payload zeroed).
_REMOVE_TAGS = frozenset(
    {
        _TAG_GPS_IFD,
        0x0201,  # JPEGInterchangeFormat (embedded thumbnail)
        0x0202,  # JPEGInterchangeFormatLength
        0x927C,  # MakerNote
        0xA214,  # SubjectLocation
        0x83BB,  # IPTC-NAA
        0x8649,  # Photoshop image resources (TIFF)
    }
)
_TAG_XMP = 0x02BC

_XMP_PROPS = (
    r"exif:GPS\w+",
    r"photoshop:(?:City|State|Country|Location)",
    r"Iptc4xmpCore:(?:Location|CountryCode)",
    r"Iptc4xmpExt:(?:Location\w*|Sublocation|City|ProvinceState|CountryName|CountryCode|WorldRegion)",
    r"xmp:Location",
    r"dc:coverage",
    r"iptcExt:(?:Location\w*)",
    r"Iptc4xmp\w*:(?:LocationShown|LocationCreated)",
)
_XMP_ALT = "|".join(_XMP_PROPS)
_XMP_ATTR = re.compile(rb"\s(?:" + _XMP_ALT.encode() + rb')\s*=\s*(?:"[^"]*"|\'[^\']*\')')
_XMP_ELEM = re.compile(
    rb"<(" + _XMP_ALT.encode() + rb")(?:\s[^>]*)?>.*?</\1\s*>", re.DOTALL
)
_XMP_EMPTY = re.compile(rb"<(?:" + _XMP_ALT.encode() + rb")(?:\s[^>]*)?/>")


def _blank_xmp(data: bytes) -> bytes:
    """Blank location properties with spaces; the length never changes."""

    def blank(match: re.Match) -> bytes:
        return b" " * len(match.group(0))

    out = _XMP_ATTR.sub(blank, data)
    out = _XMP_ELEM.sub(blank, out)
    return _XMP_EMPTY.sub(blank, out)


def _blank_xmp_inplace(buf: bytearray, start: int, end: int) -> bool:
    before = bytes(buf[start:end])
    after = _blank_xmp(before)
    if after == before:
        return False
    buf[start:end] = after
    return True


# --------------------------------------------------------------------- TIFF/EXIF


def _strip_tiff(buf: bytearray, base: int, limit: int) -> bool:
    """Strip location from the TIFF structure at ``buf[base:limit]`` in place."""
    if limit - base < 8:
        raise GeoStripError("TIFF block too short")
    order = bytes(buf[base : base + 2])
    if order == b"II":
        e = "<"
    elif order == b"MM":
        e = ">"
    else:
        raise GeoStripError("bad TIFF byte order")
    if struct.unpack_from(e + "H", buf, base + 2)[0] != 42:
        raise GeoStripError("bad TIFF magic")

    changed = False
    seen: set[int] = set()

    def u16(off: int) -> int:
        return struct.unpack_from(e + "H", buf, off)[0]

    def u32(off: int) -> int:
        return struct.unpack_from(e + "I", buf, off)[0]

    def payload(entry: int) -> tuple[int, int] | None:
        """Absolute (start, length) of an entry's out-of-line value, else None."""
        typ, count = u16(entry + 2), u32(entry + 4)
        size = _TYPE_SIZE.get(typ, 1) * count
        if size <= 4:
            return None
        start = base + u32(entry + 8)
        if start < base or start + size > limit:
            return None
        return start, size

    def zero(start: int, length: int) -> None:
        buf[start : start + length] = bytes(length)

    def wipe_ifd(ifd: int) -> None:
        """Zero an IFD and every out-of-line value it owns (GPS IFD)."""
        if ifd in seen or ifd + 2 > limit:
            return
        seen.add(ifd)
        n = u16(ifd)
        if ifd + 2 + 12 * n + 4 > limit:
            raise GeoStripError("IFD overruns its block")
        for i in range(n):
            where = payload(ifd + 2 + 12 * i)
            if where:
                zero(*where)
        zero(ifd, 2 + 12 * n + 4)

    def walk(ifd: int) -> None:
        nonlocal changed
        while ifd:
            if ifd in seen or ifd + 2 > limit:
                return
            seen.add(ifd)
            n = u16(ifd)
            if ifd + 2 + 12 * n + 4 > limit:
                raise GeoStripError("IFD overruns its block")
            sub_exif = 0
            i = 0
            while i < n:
                entry = ifd + 2 + 12 * i
                tag = u16(entry)
                if tag in _REMOVE_TAGS:
                    if tag == _TAG_GPS_IFD:
                        target = base + u32(entry + 8)
                        wipe_ifd(target)
                    else:
                        where = payload(entry)
                        if where:
                            zero(*where)
                    # Delete the entry: pull the rest (and the next-IFD
                    # pointer) up 12 bytes, same total size.
                    tail = ifd + 2 + 12 * n + 4 - (entry + 12)
                    buf[entry : entry + tail] = bytes(buf[entry + 12 : entry + 12 + tail])
                    zero(ifd + 2 + 12 * n + 4 - 12, 12)
                    n -= 1
                    struct.pack_into(e + "H", buf, ifd, n)
                    changed = True
                    continue
                if tag == _TAG_EXIF_IFD:
                    sub_exif = base + u32(entry + 8)
                elif tag == _TAG_XMP:
                    where = payload(entry)
                    if where and _blank_xmp_inplace(buf, where[0], where[0] + where[1]):
                        changed = True
                i += 1
            if sub_exif:
                walk(sub_exif)
            nxt = u32(ifd + 2 + 12 * n)
            ifd = base + nxt if nxt else 0

    walk(base + u32(base + 4))
    return changed


def _strip_exif_blob(buf: bytearray, start: int, end: int) -> bool:
    """An ``Exif\\0\\0``-prefixed (or bare) EXIF payload."""
    if bytes(buf[start : start + 6]) == b"Exif\x00\x00":
        start += 6
    return _strip_tiff(buf, start, end)


# -------------------------------------------------------------------------- JPEG


_IPTC_PLACE = frozenset({90, 92, 95, 100, 101})


def _strip_photoshop(buf: bytearray, start: int, end: int) -> bool:
    """Blank place datasets of the IPTC-IIM resource (0x0404) in an APP13."""
    changed = False
    pos = start + len(b"Photoshop 3.0\x00")
    while pos + 12 <= end and bytes(buf[pos : pos + 4]) == b"8BIM":
        rid = struct.unpack_from(">H", buf, pos + 4)[0]
        nlen = buf[pos + 6]
        name_total = 1 + nlen
        if name_total % 2:
            name_total += 1
        size_at = pos + 6 + name_total
        size = struct.unpack_from(">I", buf, size_at)[0]
        data = size_at + 4
        if data + size > end:
            break
        if rid == 0x0404:
            p = data
            while p + 5 <= data + size and buf[p] == 0x1C:
                rec, ds = buf[p + 1], buf[p + 2]
                length = struct.unpack_from(">H", buf, p + 3)[0]
                if length & 0x8000:
                    break
                if rec == 2 and ds in _IPTC_PLACE and bytes(buf[p + 5 : p + 5 + length]).strip(b" "):
                    buf[p + 5 : p + 5 + length] = b" " * length
                    changed = True
                p += 5 + length
        pos = data + size + (size % 2)
    return changed


def _strip_jpeg(buf: bytearray) -> bool:
    if buf[:2] != b"\xff\xd8":
        raise GeoStripError("not a JPEG")
    changed = False
    pos = 2
    n = len(buf)
    while pos + 4 <= n:
        if buf[pos] != 0xFF:
            raise GeoStripError("JPEG marker expected")
        marker = buf[pos + 1]
        if marker == 0xFF:
            pos += 1
            continue
        if marker in (0x01,) or 0xD0 <= marker <= 0xD8:
            pos += 2
            continue
        if marker in (0xD9, 0xDA):  # EOI / SOS: the scan follows, no metadata after
            break
        length = struct.unpack_from(">H", buf, pos + 2)[0]
        start, end = pos + 4, pos + 2 + length
        if length < 2 or end > n:
            raise GeoStripError("JPEG segment overruns the file")
        if marker == 0xE1:
            head = bytes(buf[start : start + 35])
            if head.startswith(b"Exif\x00\x00"):
                changed |= _strip_exif_blob(buf, start, end)
            elif head.startswith(b"http://ns.adobe.com/xap/1.0/\x00"):
                changed |= _blank_xmp_inplace(buf, start, end)
            elif head.startswith(b"http://ns.adobe.com/xmp/extension/\x00"):
                changed |= _blank_xmp_inplace(buf, start, end)
        elif marker == 0xED and bytes(buf[start : start + 14]) == b"Photoshop 3.0\x00":
            changed |= _strip_photoshop(buf, start, end)
        pos = end
    return changed


# --------------------------------------------------------------------------- PNG

_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_PNG_DROP_KEYWORDS = (b"Raw profile type exif", b"Raw profile type APP1", b"Raw profile type iptc", b"Raw profile type xmp")


def _strip_png(data: bytes) -> bytes:
    if data[:8] != _PNG_SIG:
        raise GeoStripError("not a PNG")
    out = [_PNG_SIG]
    changed = False
    pos = 8
    n = len(data)
    while pos + 12 <= n:
        length = struct.unpack_from(">I", data, pos)[0]
        ctype = data[pos + 4 : pos + 8]
        body_start, body_end = pos + 8, pos + 8 + length
        if body_end + 4 > n:
            raise GeoStripError("PNG chunk overruns the file")
        chunk = data[pos : body_end + 4]
        body = bytearray(data[body_start:body_end])
        if ctype == b"eXIf":
            if _strip_exif_blob(body, 0, len(body)):
                changed = True
                chunk = _png_chunk(ctype, bytes(body))
        elif ctype in (b"tEXt", b"zTXt"):
            keyword = bytes(body).split(b"\x00", 1)[0]
            if keyword in _PNG_DROP_KEYWORDS:
                changed = True
                chunk = b""
        elif ctype == b"iTXt":
            keyword, _, rest = bytes(body).partition(b"\x00")
            if keyword == b"XML:com.adobe.xmp" and len(rest) >= 2:
                flag = rest[0]
                tail = rest[2:]
                lang, _, tail = tail.partition(b"\x00")
                translated, _, text = tail.partition(b"\x00")
                raw = zlib.decompress(text) if flag else text
                blanked = _blank_xmp(raw)
                if blanked != raw:
                    new_text = zlib.compress(blanked) if flag else blanked
                    head = keyword + b"\x00" + rest[:2] + lang + b"\x00" + translated + b"\x00"
                    chunk = _png_chunk(ctype, head + new_text)
                    changed = True
        out.append(chunk)
        pos = body_end + 4
        if ctype == b"IEND":
            break
    out.append(data[pos:])
    return b"".join(out) if changed else data


def _png_chunk(ctype: bytes, body: bytes) -> bytes:
    crc = zlib.crc32(ctype + body) & 0xFFFFFFFF
    return struct.pack(">I", len(body)) + ctype + body + struct.pack(">I", crc)


# -------------------------------------------------------------------------- WebP


def _strip_webp(buf: bytearray) -> bool:
    if buf[:4] != b"RIFF" or buf[8:12] != b"WEBP":
        raise GeoStripError("not a WebP")
    changed = False
    pos = 12
    n = len(buf)
    while pos + 8 <= n:
        fourcc = bytes(buf[pos : pos + 4])
        size = struct.unpack_from("<I", buf, pos + 4)[0]
        start, end = pos + 8, pos + 8 + size
        if end > n:
            raise GeoStripError("WebP chunk overruns the file")
        if fourcc == b"EXIF":
            changed |= _strip_exif_blob(buf, start, end)
        elif fourcc == b"XMP ":
            changed |= _blank_xmp_inplace(buf, start, end)
        pos = end + (size % 2)
    return changed


# ------------------------------------------------------------------ HEIC / AVIF


def _boxes(buf, start: int, end: int):
    pos = start
    while pos + 8 <= end:
        size, typ = struct.unpack_from(">I4s", buf, pos)
        header = 8
        if size == 1:
            size = struct.unpack_from(">Q", buf, pos + 8)[0]
            header = 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            raise GeoStripError("ISO-BMFF box overruns its parent")
        yield typ, pos + header, pos + size
        pos += size


def _strip_isobmff(buf: bytearray) -> bool:
    n = len(buf)
    meta = next(((s, e) for t, s, e in _boxes(buf, 0, n) if t == b"meta"), None)
    if meta is None:
        return False
    children = list(_boxes(buf, meta[0] + 4, meta[1]))  # meta is a full box

    items: dict[int, tuple[bytes, bytes]] = {}
    for typ, s, e in children:
        if typ != b"iinf":
            continue
        version = buf[s]
        pos = s + 4 + (2 if version == 0 else 4)
        for ityp, es, ee in _boxes(buf, pos, e):
            if ityp != b"infe":
                continue
            ver = buf[es]
            if ver < 2:
                continue
            p = es + 4
            if ver == 2:
                item_id = struct.unpack_from(">H", buf, p)[0]
                p += 2
            else:
                item_id = struct.unpack_from(">I", buf, p)[0]
                p += 4
            p += 2  # protection index
            item_type = bytes(buf[p : p + 4])
            p += 4
            content_type = b""
            if item_type == b"mime":
                rest = bytes(buf[p:ee])
                name, _, rest = rest.partition(b"\x00")
                content_type = rest.split(b"\x00", 1)[0]
            items[item_id] = (item_type, content_type)

    wanted = {
        i for i, (t, ct) in items.items() if t == b"Exif" or (t == b"mime" and b"xmp" in ct.lower()) or ct == b"application/rdf+xml"
    }
    if not wanted:
        return False

    changed = False
    for typ, s, e in children:
        if typ != b"iloc":
            continue
        version = buf[s]
        p = s + 4
        offset_size, length_size = buf[p] >> 4, buf[p] & 15
        base_size, index_size = buf[p + 1] >> 4, buf[p + 1] & 15
        p += 2
        if version < 2:
            count = struct.unpack_from(">H", buf, p)[0]
            p += 2
        else:
            count = struct.unpack_from(">I", buf, p)[0]
            p += 4

        def rd(size: int) -> int:
            nonlocal p
            value = int.from_bytes(buf[p : p + size], "big") if size else 0
            p += size
            return value

        for _ in range(count):
            item_id = rd(2) if version < 2 else rd(4)
            method = 0
            if version in (1, 2):
                method = rd(2) & 0xF
            rd(2)  # data reference index
            base = rd(base_size)
            for _ in range(rd(2)):
                if version in (1, 2) and index_size:
                    rd(index_size)
                off, length = rd(offset_size), rd(length_size)
                if item_id not in wanted or method != 0:
                    continue
                start = base + off
                end = start + length
                if start < 0 or end > n:
                    raise GeoStripError("iloc extent overruns the file")
                if items[item_id][0] == b"Exif":
                    if length < 8:
                        continue
                    tiff_off = struct.unpack_from(">I", buf, start)[0]
                    changed |= _strip_tiff(buf, start + 4 + tiff_off, end)
                else:
                    changed |= _blank_xmp_inplace(buf, start, end)
    return changed


# ------------------------------------------------------------------------ entry


def sniff_container(data: bytes) -> str | None:
    if data[:2] == b"\xff\xd8":
        return "jpeg"
    if data[:8] == _PNG_SIG:
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[4:8] == b"ftyp":
        return "isobmff"
    if data[:4] in (b"II*\x00", b"MM\x00*"):
        return "tiff"
    return None


def strip_location(data: bytes) -> bytes:
    """``data`` without location metadata; ``data`` itself when none was found."""
    kind = sniff_container(data)
    if kind is None:
        return data
    if kind == "png":
        return _strip_png(data)
    buf = bytearray(data)
    try:
        if kind == "jpeg":
            changed = _strip_jpeg(buf)
        elif kind == "webp":
            changed = _strip_webp(buf)
        elif kind == "isobmff":
            changed = _strip_isobmff(buf)
        else:
            changed = _strip_tiff(buf, 0, len(buf))
    except (struct.error, IndexError, zlib.error) as exc:
        raise GeoStripError(f"cannot walk {kind} metadata: {exc}") from exc
    return bytes(buf) if changed else data


def _reencode(data: bytes, kind: str) -> bytes:
    """Last resort for bytes the walker cannot parse: decode and save bare.

    Lossy for JPEG/WebP (quality 95) and slower; the rotation is baked into
    the pixels because the Orientation tag goes with the rest of the EXIF.
    Only ICC is carried over.
    """
    try:
        import pyvips
    except ImportError as exc:
        raise GeoStripError("cannot parse the metadata and libvips is not installed") from exc
    keep = pyvips.enums.ForeignKeep.ICC
    image = pyvips.Image.new_from_buffer(data, "").autorot()
    if kind == "jpeg":
        return image.jpegsave_buffer(Q=95, keep=keep)
    if kind == "png":
        return image.pngsave_buffer(keep=keep)
    if kind == "webp":
        return image.webpsave_buffer(Q=95, keep=keep)
    raise GeoStripError(f"cannot parse {kind} metadata and cannot re-encode it")


def strip_location_or_reencode(data: bytes, extension: str = "") -> bytes:
    """:func:`strip_location`, with a bare re-encode when the walk fails.

    A parse failure falls back to :func:`_reencode`; when that is impossible
    too, the error propagates and the caller decides what to store.
    """
    try:
        return strip_location(data)
    except GeoStripError:
        kind = sniff_container(data)
        return _reencode(data, kind or "")
