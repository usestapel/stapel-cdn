"""Out-of-process image sanitiser (run by ``geostrip``; not importable API).

Decoding hostile bytes happens here, in a child process with a wall-clock
timeout set by the parent, so a native crash (fuzzing found libvips aborting
the interpreter on damaged input), a hang or a memory blow-up costs one
disposable process and the upload is refused.

Protocol::

    python -I -m stapel_cdn._sanitize_worker sanitize <kind> <max_pixels> \
        <max_stored_pixels> <budget_bytes> <deadline_s> <want_meta 0|1>
    python -I -m stapel_cdn._sanitize_worker inspect
    python -I -m stapel_cdn._sanitize_worker probe

The image bytes arrive on stdin. Success writes one JSON header line, then
``meta_bytes`` bytes of source-metadata JSON (``sanitize`` only), then the
re-encoded image; exit 0. Exit codes (:data:`EXIT_CODES`): a refusal of the
input writes its reason to stderr and exits 3 (5 for the pixel cap); no image
stack in this interpreter exits 4. A signal is classified by the parent
(``geostrip``); any other exit is an infrastructure failure.

``probe`` is the capability check the boot checks need (can this libvips
decode the HEIC on stdin?). It runs here, never in the caller: a libvips
decode starts libvips worker threads, and a process that later forks (a
Celery prefork parent, ``gunicorn --preload``) hands its children a thread
pool whose threads do not exist there; the first threaded libvips call in the
child then waits forever.

Source metadata is read from the same decode, here, and never in the web
process: the EXIF/XMP/IPTC of an upload is attacker-written text. What
leaves this process is bounded (:data:`META_CAP` bytes of JSON), binary
values are replaced by ``{"omitted": "<n> bytes"}`` and every string is valid
UTF-8 without control characters. The parent validates it again.
"""
import datetime
import json
import math
import os
import re
import struct
import sys
import time

#: Worker exit codes. Every code has exactly one meaning; the parent maps
#: them in ``geostrip._run_worker`` and ``tests/test_strip_location.py``
#: pins the table, so a new code cannot reuse a taken number.
EXIT_OK = 0
EXIT_REFUSED = 3
EXIT_NO_IMAGE_STACK = 4
EXIT_TOO_MANY_PIXELS = 5
EXIT_CODES = {
    EXIT_OK: "ok",
    EXIT_REFUSED: "refused",
    EXIT_NO_IMAGE_STACK: "no_image_stack",
    EXIT_TOO_MANY_PIXELS: "too_many_pixels",
}

os.environ.setdefault("VIPS_WARNING", "0")

try:
    import pyvips
except Exception as exc:  # ImportError, or OSError when libvips itself is missing
    sys.stderr.write("image stack unavailable: cannot import pyvips (%s)\n" % exc)
    sys.exit(EXIT_NO_IMAGE_STACK)

#: Encoder quality ladder for lossy outputs, tried in order until the result
#: fits the stored-size budget; then the image is downscaled (at most
#: :data:`MAX_DOWNSCALE_STEPS` times) at the last quality.
QUALITY_LADDER = (95, 90, 85, 80)
MAX_DOWNSCALE_STEPS = 3
#: libpng row filters, all of them (``VIPS_FOREIGN_PNG_FILTER_ALL``): with
#: zlib level 9 the smallest lossless PNG libvips writes.
PNG_FILTER_ALL = 0xF8
FORBIDDEN_FIELDS = {"exif-data", "xmp-data", "iptc-data", "photoshop-data", "other-data"}
FORBIDDEN_PREFIXES = ("exif-", "gps", "png-comment")
MARKERS = (b"Exif\x00\x00", b"<x:xmpmeta", b"<?xpacket", b"Photoshop 3.0\x00", b"ns.adobe.com/xap")

#: Serialised size cap of the source-metadata JSON.
META_CAP = 64 * 1024
#: Per-value caps before the total cap is applied.
VALUE_CAP = 2048
XMP_CAP = 32 * 1024
#: An EXIF value of a byte type longer than this is a binary blob
#: (MakerNote, PrintIM, ...) and is replaced by a size marker.
UNDEFINED_CAP = 64
BINARY_FORMATS = ("Undefined", "Byte", "SByte")
MAX_ENTRIES = 1024
KEY_CAP = 96

#: IPTC-IIM record 2 datasets worth naming (others keep their number).
IPTC_NAMES = {
    5: "ObjectName", 25: "Keywords", 55: "DateCreated", 60: "TimeCreated",
    80: "Byline", 85: "BylineTitle", 90: "City", 92: "Sublocation",
    95: "ProvinceState", 100: "CountryCode", 101: "CountryName",
    105: "Headline", 110: "Credit", 115: "Source", 116: "CopyrightNotice",
    120: "Caption",
}
#: C0 controls (but tab/LF/CR), DEL, and the bidi overrides/isolates and
#: line/paragraph separators that make text render other than it reads.
_CONTROL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u061c\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069]")
_EXIF_TAIL = re.compile(r", ([A-Za-z]+), (\d+) components, (\d+) bytes\)$")


def refuse(reason, code=EXIT_REFUSED):
    sys.stderr.write(reason + "\n")
    sys.exit(code)


def probe(data):
    try:
        pyvips.Image.new_from_buffer(data, "").write_to_buffer(".png")
        heic = True
    except Exception:
        heic = False
    version = "%d.%d.%d" % tuple(pyvips.version(i) for i in range(3))
    sys.stdout.buffer.write(json.dumps({"heic": heic, "libvips": version}).encode() + b"\n")


def leftovers(data):
    found = [m.decode("latin-1") for m in MARKERS if m in data]
    image = pyvips.Image.new_from_buffer(data, "")
    for field in image.get_fields():
        if field in FORBIDDEN_FIELDS or field.startswith(FORBIDDEN_PREFIXES):
            found.append(field)
    return found


def keep_options():
    try:
        return {"keep": pyvips.enums.ForeignKeep.ICC}
    except AttributeError:  # libvips < 8.15
        return {"strip": True}


# ------------------------------------------------------------ source metadata


def clean_text(value, cap=VALUE_CAP):
    """Valid UTF-8 text without control characters, or an omitted marker."""
    if isinstance(value, (bytes, bytearray)):
        value = bytes(value).decode("utf-8", "replace")
    value = value.encode("utf-8", "replace").decode("utf-8")  # lone surrogates
    value = _CONTROL.sub("", value)
    if len(value) > cap:
        return {"omitted": "%d bytes" % len(value.encode("utf-8"))}
    return value


def _exif_value(raw):
    """A libvips ``exif-ifdN-*`` string, or a marker for binary payloads."""
    tail = _EXIF_TAIL.search(raw)
    if tail and tail.group(1) in BINARY_FORMATS and int(tail.group(3)) > UNDEFINED_CAP:
        return {"omitted": "%s bytes" % tail.group(3)}
    return clean_text(raw)


def _iptc(blob):
    """Parse IPTC-IIM datasets (``0x1C rec ds len value``) from a blob."""
    out = {}
    i, n = 0, len(blob)
    while i + 5 <= n and len(out) < 256:
        if blob[i] != 0x1C:
            i += 1
            continue
        record, dataset = blob[i + 1], blob[i + 2]
        (size,) = struct.unpack(">H", blob[i + 3:i + 5])
        if size & 0x8000:  # extended length: not used for text, skip
            break
        value = blob[i + 5:i + 5 + size]
        i += 5 + size
        if record != 2 or dataset == 0:
            continue
        key = "%d:%s" % (dataset, IPTC_NAMES.get(dataset, "%d" % dataset))
        text = clean_text(value)
        if key in out:
            prior = out[key] if isinstance(out[key], list) else [out[key]]
            if len(prior) < 64:
                out[key] = prior + [text]
        else:
            out[key] = text
    return out


def _rationals(raw):
    """``"52/1 31/1 12/1 (...)"`` -> [52.0, 31.0, 12.0]."""
    head = raw.split(" (", 1)[0]
    values = []
    for token in head.split()[:3]:
        num, _, den = token.partition("/")
        try:
            num, den = float(num), float(den or 1)
        except ValueError:
            return None
        if den == 0 or not math.isfinite(num):
            return None
        values.append(num / den)
    return values or None


def _first_word(raw):
    return raw.split(" (", 1)[0].strip()


def _coordinate(dms, ref, limit):
    if not dms:
        return None
    value = dms[0] + (dms[1] / 60 if len(dms) > 1 else 0) + (dms[2] / 3600 if len(dms) > 2 else 0)
    if ref.upper().startswith(("S", "W")):
        value = -value
    if not math.isfinite(value) or abs(value) > limit:
        return None
    return round(value, 7)


_XMP_GPS = re.compile(
    rb'exif:GPS(Latitude|Longitude)(?:="|>)\s*(\d{1,3}),(\d{1,2}(?:\.\d{1,8})?)([NSEW])'
)


def _xmp_gps(xmp):
    """XMP ``exif:GPSLatitude="52,31.2N"`` (attribute or element form)."""
    found = {}
    for match in _XMP_GPS.finditer(xmp[:XMP_CAP * 4]):
        axis, deg, minutes, ref = match.groups()
        found[axis.decode()] = _coordinate([float(deg), float(minutes)], ref.decode(), 90 if axis == b"Latitude" else 180)
        if len(found) == 2:
            break
    if found.get("Latitude") is not None and found.get("Longitude") is not None:
        return {"lat": found["Latitude"], "lon": found["Longitude"]}
    return None


def _captured_at(stamp, offset):
    """EXIF ``YYYY:MM:DD HH:MM:SS`` (+ ``OffsetTime``) as ISO 8601, or ``None``
    for anything that is not a real calendar date and time."""
    try:
        moment = datetime.datetime.strptime(stamp, "%Y:%m:%d %H:%M:%S")
    except ValueError:
        return None
    iso = moment.isoformat()
    if re.fullmatch(r"[+-]\d{2}:\d{2}", offset):
        try:
            datetime.datetime.strptime(offset, "%z")
        except ValueError:
            return iso
        iso += offset
    return iso


def _derived(raw_exif, xmp):
    derived = {}
    lat = _coordinate(_rationals(raw_exif.get("ifd3-GPSLatitude", "")), _first_word(raw_exif.get("ifd3-GPSLatitudeRef", "")), 90)
    lon = _coordinate(_rationals(raw_exif.get("ifd3-GPSLongitude", "")), _first_word(raw_exif.get("ifd3-GPSLongitudeRef", "")), 180)
    if lat is not None and lon is not None:
        gps = {"lat": lat, "lon": lon}
        alt = _rationals(raw_exif.get("ifd3-GPSAltitude", ""))
        if alt and abs(alt[0]) < 100000:
            below = _first_word(raw_exif.get("ifd3-GPSAltitudeRef", "")) == "1"
            gps["alt"] = round(-alt[0] if below else alt[0], 2)
        derived["gps"] = gps
    elif xmp:
        gps = _xmp_gps(xmp)
        if gps:
            derived["gps"] = gps
    taken = raw_exif.get("ifd2-DateTimeOriginal") or raw_exif.get("ifd0-DateTime")
    if taken:
        iso = _captured_at(_first_word(taken), _first_word(raw_exif.get("ifd2-OffsetTimeOriginal", "")))
        if iso:
            derived["captured_at"] = iso
    camera = {}
    for key, name in (("make", "ifd0-Make"), ("model", "ifd0-Model")):
        if raw_exif.get(name):
            text = clean_text(_first_word(raw_exif[name]), 128)
            if isinstance(text, str) and text:
                camera[key] = text
    if camera:
        derived["camera"] = camera
    return derived


def _size(value):
    return len(json.dumps(value, ensure_ascii=True))


def _shrink_to_cap(meta):
    """Replace the largest values by markers until the JSON fits META_CAP.

    One sort, then a running total: a value's share of the document is its
    own serialisation (default separators), so swapping it for a marker
    changes the total by exactly the difference. Linear in the entries.
    """
    total = _size(meta)
    if total <= META_CAP:
        return meta
    candidates = []
    for section in ("exif", "iptc", "comments"):
        for key, value in meta.get(section, {}).items():
            if not (isinstance(value, dict) and "omitted" in value):
                candidates.append((_size(value), section, key))
    if isinstance(meta.get("xmp"), str):
        candidates.append((_size(meta["xmp"]), "xmp", None))
    candidates.sort(key=lambda c: c[0], reverse=True)
    if "truncated" not in meta:
        meta["truncated"] = True
        total += len(', "truncated": true')
    for old, section, key in candidates:
        if total <= META_CAP:
            break
        if section == "xmp":
            marker = {"omitted": "%d bytes" % len(meta["xmp"].encode("utf-8"))}
            meta["xmp"] = marker
        else:
            value = meta[section][key]
            marker = {"omitted": "%d bytes" % len(json.dumps(value).encode("utf-8"))}
            meta[section][key] = marker
        total += _size(marker) - old
    # Only keys and markers left: drop whole sections.
    for section in ("comments", "iptc", "exif", "blobs"):
        if _size(meta) <= META_CAP:
            return meta
        if meta.get(section):
            meta[section] = {}
    return meta if _size(meta) <= META_CAP else {"v": 1, "truncated": True}


def extract_metadata(image):
    """Every EXIF/GPS/XMP/IPTC field libvips exposes on ``image``, bounded."""
    exif, raw_exif, comments, blobs = {}, {}, {}, {}
    iptc, xmp_text, xmp_raw = {}, None, b""
    entries = 0
    truncated = False
    for field in image.get_fields():
        if entries >= MAX_ENTRIES:
            truncated = True
            break
        is_meta = (
            field.startswith(("exif-", "png-comment", "gif-comment"))
            or field in ("xmp-data", "iptc-data", "photoshop-data", "comment")
        )
        if not is_meta:
            continue
        entries += 1
        key = clean_text(field, KEY_CAP)
        if not isinstance(key, str):
            truncated = True
            continue
        try:
            value = image.get(field)
        except Exception:
            if field.startswith("exif-ifd"):
                exif[key[5:]] = {"omitted": "undecodable"}
            continue
        if field == "xmp-data":
            xmp_raw = bytes(value or b"")
            text = clean_text(xmp_raw, XMP_CAP)
            xmp_text = text
        elif field == "iptc-data":
            iptc = _iptc(bytes(value or b""))
            blobs[key] = {"omitted": "%d bytes" % len(value or b"")}
        elif isinstance(value, (bytes, bytearray)):
            blobs[key] = {"omitted": "%d bytes" % len(value)}
        elif field.startswith("exif-ifd") and isinstance(value, str):
            raw_exif[field[5:]] = value
            exif[key[5:]] = _exif_value(value)
        elif isinstance(value, str):
            comments[key] = clean_text(value)
        # numbers and enums of libvips itself are not source metadata
    meta = {"v": 1}
    for name, section in (("exif", exif), ("iptc", iptc), ("comments", comments), ("blobs", blobs)):
        if section:
            meta[name] = section
    if xmp_text is not None:
        meta["xmp"] = xmp_text
    derived = _derived(raw_exif, xmp_raw)
    if derived:
        meta["derived"] = derived
    if truncated:
        meta["truncated"] = True
    return _shrink_to_cap(meta)


# ------------------------------------------------------------------ encoding


def webp_lossless(data):
    """Whether a WebP (still or animated) is lossless: every image chunk,
    top-level or inside an ``ANMF`` frame, is ``VP8L``. One lossy frame
    makes the file lossy. Bounded walk over the RIFF chunks."""
    lossless = lossy = False
    stack = [(12, len(data))]
    walked = 0
    while stack and walked < 65536:
        i, end = stack.pop()
        while i + 8 <= end and walked < 65536:
            walked += 1
            fourcc = data[i:i + 4]
            (size,) = struct.unpack("<I", data[i + 4:i + 8])
            body = i + 8
            if fourcc == b"VP8L":
                lossless = True
            elif fourcc == b"VP8 ":
                lossy = True
            elif fourcc == b"ANMF":
                stack.append((body + 16, min(body + size, end)))
            i = body + size + (size & 1)
    return lossless and not lossy


def encode(image, kind, animated, keep, step):
    """One encode of ``image``; ``step`` is ``{"q": int|None, "max": bool}``."""
    quality, squeeze = step["q"], step["max"]
    if kind == "png":
        if squeeze:
            return image.pngsave_buffer(compression=9, filter=PNG_FILTER_ALL, **keep), ".png"
        return image.pngsave_buffer(**keep), ".png"
    if kind == "webp":
        if quality is None:
            if squeeze:
                return image.webpsave_buffer(lossless=True, effort=6, **keep), ".webp"
            return image.webpsave_buffer(lossless=True, **keep), ".webp"
        return image.webpsave_buffer(Q=quality, **keep), ".webp"
    if kind == "gif":
        try:
            return image.gifsave_buffer(**keep), ".gif"
        except pyvips.Error:
            first = image.crop(0, 0, image.width, image.get("page-height")) if animated else image
            return first.pngsave_buffer(**keep), ".png"
    if image.hasalpha():
        image = image.flatten(background=[255, 255, 255])
    return image.jpegsave_buffer(Q=quality, **keep), ".jpg"


def encode_steps(kind, data):
    """The encodes tried, in order, while the result is over the budget.

    Lossy (JPEG, HEIF -> JPEG, lossy WebP still or animated): the quality
    ladder. Lossless PNG: the default encode, then the maximum compression of
    the same pixels. Lossless WebP (still or animated): the same two, then the
    lossy quality ladder, so a file that fit as quality 95 before lossless
    WebP was recognised still fits. GIF: one encode (palette, no knob).
    """
    lossy = [{"q": q, "max": False} for q in QUALITY_LADDER]
    if kind in ("jpeg", "heif") or (kind == "webp" and not webp_lossless(data)):
        return lossy
    lossless = [{"q": None, "max": False}, {"q": None, "max": True}]
    if kind == "webp":
        return lossless + lossy
    if kind == "png":
        return lossless
    return [{"q": None, "max": False}]


def _height(image, animated):
    if animated and image.get_typeof("page-height"):
        return image.get("page-height")
    return image.height


def sanitize(data, kind, max_pixels, max_stored_pixels, budget, deadline_s, want_meta):
    started = time.monotonic()
    head = pyvips.Image.new_from_buffer(data, "")
    animated = False
    image = head
    if kind in ("gif", "webp") and head.get_typeof("n-pages") and head.get("n-pages") > 1:
        image = pyvips.Image.new_from_buffer(data, "", n=-1)
        animated = True
    if image.width * image.height > max_pixels:
        refuse("image exceeds the %d pixel cap (%dx%d)" % (max_pixels, image.width, image.height), EXIT_TOO_MANY_PIXELS)
    meta, meta_error = None, None
    if want_meta:
        # Metadata is for operators; failing to read it never refuses the image.
        try:
            meta = extract_metadata(head)
        except Exception as exc:
            meta_error = type(exc).__name__
    source = {"format": kind, "width": head.width, "height": _height(image, animated), "bytes": len(data)}

    downscaled = False
    if not animated:
        pixels = head.width * head.height
        if max_stored_pixels and pixels > max_stored_pixels:
            # thumbnail applies the EXIF orientation itself and shrinks on
            # load where the format allows (JPEG), then reduces with lanczos3.
            box = max(1, int(max(head.width, head.height) * math.sqrt(max_stored_pixels / pixels)))
            image = pyvips.Image.thumbnail_buffer(data, box, height=box, size="down")
            downscaled = True
        else:
            image = head.autorot()

    keep = keep_options()
    steps = encode_steps(kind, data)
    attempts = []
    step = 0
    scale_steps = 0
    in_memory = False
    while True:
        current = steps[min(step, len(steps) - 1)]
        out, ext = encode(image, kind, animated, keep, current)
        attempt = {"q": current["q"], "w": image.width, "h": _height(image, animated), "bytes": len(out)}
        if current["max"]:
            attempt["max_compression"] = True
        attempts.append(attempt)
        if len(out) <= budget:
            break
        if time.monotonic() - started > deadline_s:
            break  # the parent refuses an oversize result with the attempts logged
        if step + 1 < len(steps):
            step += 1
        elif animated or scale_steps >= MAX_DOWNSCALE_STEPS:
            break  # frames are never resized: what is left is the parent's 413
        else:
            factor = max(0.5, min(0.9, math.sqrt(budget / len(out)) * 0.95))
            image = image.resize(factor, kernel="lanczos3")
            in_memory = False
            scale_steps += 1
            downscaled = True
        if not in_memory:
            # A second encode of the same pixels: decode once, not per step.
            image = image.copy_memory()
            in_memory = True
    found = leftovers(out)
    if found:
        refuse("metadata survived the re-encode: %s" % found)
    result = pyvips.Image.new_from_buffer(out, "")
    height = result.get("page-height") if animated and result.get_typeof("page-height") else result.height
    meta_json = json.dumps(meta, ensure_ascii=True).encode() if meta is not None else b""
    header = {
        "ext": ext, "w": result.width, "h": height,
        "report": {
            "source": source,
            "stored": {"format": ext.lstrip("."), "width": result.width, "height": height, "bytes": len(out), "quality": attempts[-1]["q"]},
            "downscaled": downscaled,
            "attempts": attempts,
        },
        "meta_bytes": len(meta_json),
    }
    if meta_error:
        header["meta_error"] = meta_error
    sys.stdout.buffer.write(json.dumps(header).encode() + b"\n" + meta_json + out)


def main():
    data = sys.stdin.buffer.read()
    try:
        if sys.argv[1] == "inspect":
            sys.stdout.buffer.write(json.dumps({"fields": leftovers(data)}).encode() + b"\n")
        elif sys.argv[1] == "probe":
            probe(data)
        else:
            args = sys.argv[2:]
            sanitize(
                data, args[0], int(args[1]),
                int(args[2]) if len(args) > 2 else 0,
                int(args[3]) if len(args) > 3 else 2 ** 62,
                float(args[4]) if len(args) > 4 else 3600.0,
                len(args) > 5 and args[5] == "1",
            )
    except SystemExit:
        raise
    except BaseException as exc:  # incl. UnicodeDecodeError on non-UTF-8 libvips messages
        try:
            detail = str(exc).strip().replace("\n", " ")[:200]
        except Exception:
            detail = type(exc).__name__
        refuse("cannot decode or re-encode: %s" % detail)
    sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
