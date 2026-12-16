"""Out-of-process image sanitiser (run by ``geostrip``; not importable API).

Decoding hostile bytes happens here, in a child process with a wall-clock
timeout set by the parent, so a native crash (fuzzing found libvips aborting
the interpreter on damaged input), a hang or a memory blow-up costs one
disposable process and the upload is refused.

Protocol: ``python -I -m stapel_cdn._sanitize_worker sanitize <kind> <max_pixels>`` or
``... inspect``; the image bytes arrive on stdin. Success writes one JSON line
and then, for ``sanitize``, the re-encoded bytes; exit 0. A refusal writes its
reason to stderr and exits 3. Anything else (signal, abort) is the parent's
"worker crashed" refusal.
"""
import json
import os
import sys

os.environ.setdefault("VIPS_WARNING", "0")

import pyvips  # noqa: E402

JPEG_QUALITY = 95
FORBIDDEN_FIELDS = {"exif-data", "xmp-data", "iptc-data", "photoshop-data", "other-data"}
FORBIDDEN_PREFIXES = ("exif-", "gps", "png-comment")
MARKERS = (b"Exif\x00\x00", b"<x:xmpmeta", b"<?xpacket", b"Photoshop 3.0\x00", b"ns.adobe.com/xap")


def refuse(reason):
    sys.stderr.write(reason + "\n")
    sys.exit(3)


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


def encode(image, kind, animated, data, keep):
    if kind == "png":
        return image.pngsave_buffer(**keep), ".png"
    if kind == "webp":
        if b"VP8L" in data[:64]:
            return image.webpsave_buffer(lossless=True, **keep), ".webp"
        return image.webpsave_buffer(Q=JPEG_QUALITY, **keep), ".webp"
    if kind == "gif":
        try:
            return image.gifsave_buffer(**keep), ".gif"
        except pyvips.Error:
            first = image.crop(0, 0, image.width, image.get("page-height")) if animated else image
            return first.pngsave_buffer(**keep), ".png"
    if image.hasalpha():
        image = image.flatten(background=[255, 255, 255])
    return image.jpegsave_buffer(Q=JPEG_QUALITY, **keep), ".jpg"


def sanitize(data, kind, max_pixels):
    image = pyvips.Image.new_from_buffer(data, "")
    animated = False
    if kind in ("gif", "webp") and image.get_typeof("n-pages") and image.get("n-pages") > 1:
        image = pyvips.Image.new_from_buffer(data, "", n=-1)
        animated = True
    if image.width * image.height > max_pixels:
        refuse("image exceeds the %d pixel cap" % max_pixels)
    if not animated:
        image = image.autorot()
    out, ext = encode(image, kind, animated, data, keep_options())
    found = leftovers(out)
    if found:
        refuse("metadata survived the re-encode: %s" % found)
    result = pyvips.Image.new_from_buffer(out, "")
    height = result.get("page-height") if animated and result.get_typeof("page-height") else result.height
    sys.stdout.buffer.write(json.dumps({"ext": ext, "w": result.width, "h": height}).encode() + b"\n" + out)


def main():
    data = sys.stdin.buffer.read()
    try:
        if sys.argv[1] == "inspect":
            sys.stdout.buffer.write(json.dumps({"fields": leftovers(data)}).encode() + b"\n")
        else:
            sanitize(data, sys.argv[2], int(sys.argv[3]))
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
