"""What a location is in image metadata, and removing it from a stored copy.

:func:`names_location` is the one definition, by the name of a field and, where it
has one, the namespace URI. ``source_metadata.without_location``, which decides
what a new copy may keep, drops these fields and also whatever *could* hold a
position. For copies that exist already that is too much: it cannot be undone.
:func:`drop_location` removes only fields that are a position or name a place, and
leaves every other byte of the copy as it is:

* EXIF: the GPS directory (``ifd3-*``) and ``GPS*`` tags, when they hold a
  position; a GPS directory with nothing but a version or a time does not;
* XMP, as a packet or as a PNG text chunk: the properties in
  :data:`XMP_PLACES` and any property called after a position, cut out of the
  text, whatever prefix the packet uses;
* PNG and GIF text chunks that are one such field (``exif:GPSLatitude``,
  ``photoshop:City``);
* IPTC: the datasets in ``source_metadata.IPTC_LOCATION_DATASETS`` (city,
  sub-location, province or state, country code and name, content location);
* ``derived.gps``, which was computed from those.

Everything else stays, and where that is known to hold a location it is reported
(``left``): an XMP packet that cannot be edited, a raw EXIF, IPTC or XMP profile
with a location in a PNG text chunk or an EXIF tag, coordinates in the text of a
chunk or an IPTC field. **Not looked at:** the camera's maker note, and other free
text such as a caption or a user comment, which may name a place in words.
"""
from __future__ import annotations

import re
from xml.parsers import expat

#: GPS tags that say where; the rest of the directory is version, time and status.
_POSITION_TAGS = frozenset({
    "GPSLatitude", "GPSLongitude", "GPSAltitude", "GPSDestLatitude", "GPSDestLongitude",
    "GPSAreaInformation",
})
_NS = {
    "exif": "http://ns.adobe.com/exif/1.0/",
    "photoshop": "http://ns.adobe.com/photoshop/1.0/",
    "Iptc4xmpCore": "http://iptc.org/std/Iptc4xmpCore/1.0/xmlns/",
    "Iptc4xmpExt": "http://iptc.org/std/Iptc4xmpExt/2008-02-29/",
    "geo": "http://www.w3.org/2003/01/geo/wgs84_pos#",
    "georss": "http://www.georss.org/georss",
}
#: XMP properties that name a place.
XMP_PLACES = {
    _NS["photoshop"]: frozenset({"City", "State", "Country"}),
    _NS["Iptc4xmpCore"]: frozenset({"Location", "CountryCode"}),
    _NS["Iptc4xmpExt"]: frozenset({
        "LocationCreated", "LocationShown", "LocationName", "LocationId", "Sublocation",
        "City", "ProvinceState", "CountryName", "CountryCode", "WorldRegion",
    }),
    _NS["geo"]: frozenset({"lat", "long", "lat_long", "alt", "Point", "location"}),
    _NS["georss"]: frozenset({"point", "line", "polygon", "box", "where", "featurename"}),
}
#: In any namespace: ``exif:GPSLatitude``, a vendor's ``GpsLongitude``.
_POSITION_NAME = re.compile(r"^gps|latitude|longitude|geotag|geolocation|shotlocation", re.I)
#: Names of a place where a field has a name and no namespace.
_BARE_PLACES = frozenset({
    "city", "country", "countrycode", "countryname", "location", "sublocation", "sub-location",
    "province", "provincestate", "province/state",
})
#: What the metadata reader puts before the keyword of a text chunk.
_CHUNK = re.compile(r"^[a-z]+-comment-\d+-", re.I)
#: A pair of decimal degrees, as in ISO 6709 (``+52.5200+013.4050``) or
#: ``52.5200, 13.4050``.
DEGREES = re.compile(r"[+-]?\d{1,3}\.\d{3,}\s*[,; ]?\s*[+-]?\d{1,3}\.\d{3,}")
#: EXIF tags whose value is another metadata block (XMP, IPTC, Photoshop).
EXIF_EMBEDDED_BLOCKS = frozenset({"XMLPacket", "IPTC/NAA", "ImageResources"})
_ATTRIBUTE = re.compile(rb"\s+([^\s=/>\"']+)\s*=\s*(?:\"[^\"]*\"|'[^']*')")
_TAG = re.compile(rb"<(?:[^>\"']|\"[^\"]*\"|'[^']*')*>")
_HEX_PROFILE = re.compile(r"raw profile type (exif|app1|iptc|8bim|xmp)", re.I)
#: The pointer to a GPS directory in a TIFF header, either byte order.
_GPS_POINTERS = (b"\x88\x25\x00\x04\x00\x00\x00\x01", b"\x25\x88\x04\x00\x01\x00\x00\x00")
#: The start of an IPTC-IIM dataset, record 2; the next byte is its number.
_IPTC_RECORD = b"\x1c\x02"


class NotEditable(ValueError):
    """An XMP packet that names a place and cannot be cut."""


def names_location(local: str, uri: str | None = None) -> bool:
    """Whether a field called ``local`` is a position or names a place.

    ``uri`` is its namespace, ``""`` for none; None where names have no
    namespaces at all, as the keyword of a text chunk.
    """
    if _POSITION_NAME.search(local):
        return True
    return local.lower() in _BARE_PLACES if uri is None else local in XMP_PLACES.get(uri, ())


def keyword_names_location(key: str) -> bool:
    """:func:`names_location` for a text chunk, ``png-comment-0-photoshop:City``. The
    prefix is resolved by convention: a chunk declares none."""
    prefix, _, local = _CHUNK.sub("", key).rpartition(":")
    return names_location(local.strip(), _NS.get(prefix.removeprefix("XMP-").strip()))


def _is_place(name: str, scope: dict, *, attribute: bool = False) -> bool:
    prefix, _, local = name.rpartition(":")
    if prefix == "xmlns" or name == "xmlns":
        return False
    if not prefix:  # the default namespace is for elements only
        return names_location(local, "" if attribute else scope.get("", ""))
    return names_location(local, scope.get(prefix) or _NS.get(prefix, ""))


def _spans(data: bytes) -> list[tuple[int, int]]:
    """Where the location properties are, as byte ranges; elements with all they
    contain, attributes with the space before them."""
    found: list = []
    scopes: list = [{}]
    removing: list = []  # start of the property element being skipped, and its depth
    depth = 0
    parser = expat.ParserCreate("utf-8")

    def refuse(*_args):
        raise NotEditable("a document type declaration")

    def start(name, attributes):
        nonlocal depth
        depth += 1
        at = parser.CurrentByteIndex
        scope = {**scopes[-1], **{
            key[6:]: value for key, value in attributes.items()
            if key == "xmlns" or key.startswith("xmlns:")
        }}
        scopes.append(scope)
        if removing:
            return
        if _is_place(name, scope):
            removing.append((at, depth))
            return
        if not any(_is_place(key, scope, attribute=True) for key in attributes):
            return
        tag = _TAG.match(data, at)
        if tag is None:
            raise NotEditable("a tag that cannot be located")
        for match in _ATTRIBUTE.finditer(tag.group()):
            if _is_place(match.group(1).decode("utf-8", "replace"), scope, attribute=True):
                found.append((at + match.start(), at + match.end()))

    def end(_name):
        nonlocal depth
        if removing and removing[0][1] == depth:
            at = removing.pop()[0]
            # An empty element (<a/>) has no end tag: its own tag is the last one.
            own = _TAG.match(data, at)
            last = own if own and own.group().endswith(b"/>") else _TAG.match(data, parser.CurrentByteIndex)
            if last is None:
                raise NotEditable("a tag that cannot be located")
            found.append((at, last.end()))
        scopes.pop()
        depth -= 1

    parser.StartDoctypeDeclHandler = refuse
    parser.StartElementHandler, parser.EndElementHandler = start, end
    parser.Parse(data, True)
    return sorted(found)


def _hints_at_place(text: str) -> bool:
    names = "|".join(sorted({n for places in XMP_PLACES.values() for n in places}))
    position = r"gps\w*|\w*latitude|\w*longitude|\w*geotag\w*|\w*geolocation|\w*shotlocation"
    return bool(
        re.search(rf"[:<](?:{position}|{names})\b", text, re.I)
        or re.search(rf"\s(?:{position})\s*=", text, re.I)
    )


def cut_xmp(text: str) -> str:
    """``text`` without its location properties; ``text`` itself when it has none.

    Raises :class:`NotEditable` when it seems to have some and is not well-formed,
    or would not be afterwards.
    """
    try:
        data = text.encode("utf-8")
        spans = _spans(data)
        if not spans:
            return text
        out, at = b"", 0
        for start, end in spans:
            out, at = out + data[at:start], end
        out += data[at:]
        if _spans(out):
            raise NotEditable("a property that stays")
        return out.decode("utf-8")
    except NotEditable:
        raise
    except (expat.ExpatError, UnicodeError, RecursionError) as exc:
        if _hints_at_place(text):
            raise NotEditable("not well-formed") from exc
        return text


def _exif_position(exif: dict) -> bool:
    return any(
        _is_position_tag(key.partition("-")[2]) and isinstance(value, str) and value.strip()
        for key, value in exif.items()
    )


def _is_position_tag(tag: str) -> bool:
    if tag.startswith("GPS"):
        return tag in _POSITION_TAGS
    return names_location(tag, "")


def _is_gps_tag(key: str) -> bool:
    ifd, _, tag = key.partition("-")
    return ifd == "ifd3" or tag.startswith("GPS") or names_location(tag, "")


def _profile_has_location(value: str) -> bool:
    """A profile in hexadecimal lines, as in a ``Raw profile type`` chunk."""
    digits = "".join(re.findall(r"(?:[0-9a-fA-F]{2}){8,}", value))
    return _block_has_location(bytes.fromhex(digits[: len(digits) // 2 * 2]))


def _dump_has_location(value: str) -> bool:
    """A block printed as numbers, ``60 63 120``, ``0x3c 0x3f`` or ``3c 3f``; it may be cut off."""
    numbers = re.findall(r"\b(?:0x)?([0-9a-fA-F]{1,3})\b", value)
    hexadecimal = "0x" in value or any(re.search(r"[a-fA-F]", n) for n in numbers)
    try:
        return _block_has_location(bytes(int(n, 16 if hexadecimal else 10) for n in numbers))
    except ValueError:
        return False


def _block_has_location(data: bytes) -> bool:
    from .source_metadata import IPTC_LOCATION_DATASETS

    if any(pointer in data for pointer in _GPS_POINTERS) or any(
        _IPTC_RECORD + bytes([number]) in data for number in IPTC_LOCATION_DATASETS
    ):
        return True
    return _packet_has_location(data.decode("utf-8", "replace"))


def _packet_has_location(text: str) -> bool:
    try:
        return cut_xmp(text) is not text
    except NotEditable:
        return True


def _is_packet(key: str, value) -> bool:
    """Whether a text chunk is an XMP packet, by its keyword or its content."""
    return isinstance(value, str) and "<" in value and (
        "xmp" in key.lower() or "x:xmpmeta" in value or "rdf:RDF" in value
    )


def _texts(value) -> list[str]:
    return [v for v in (value if isinstance(value, list) else [value]) if isinstance(v, str)]


def drop_location(meta) -> tuple:
    """``(copy, left)``: ``meta`` without its location fields, and the names of
    the sections that still hold a location.

    ``meta`` itself when nothing went. A copy with an XMP packet that cannot be
    edited is not changed at all.
    """
    from .source_metadata import IPTC_LOCATION_DATASETS

    if not isinstance(meta, dict):
        return meta, []
    out, left = dict(meta), []
    exif = meta.get("exif")
    if isinstance(exif, dict) and _exif_position(exif):
        out["exif"] = exif = {k: v for k, v in exif.items() if not _is_gps_tag(k)}
    if isinstance(exif, dict) and any(
        k.partition("-")[2] in EXIF_EMBEDDED_BLOCKS and isinstance(v, str)
        and (_packet_has_location(v) if "<" in v else _dump_has_location(v))
        for k, v in exif.items()
    ):
        left.append("exif")
    try:
        if isinstance(meta.get("xmp"), str):
            out["xmp"] = cut_xmp(meta["xmp"])
        comments = meta.get("comments")
        if isinstance(comments, dict):
            out["comments"] = {
                k: cut_xmp(v) if _is_packet(k, v) else v
                for k, v in comments.items() if not keyword_names_location(k)
            }
    except NotEditable:
        return meta, ["xmp"]
    if any(
        isinstance(v, str)
        and (_profile_has_location(v) if _HEX_PROFILE.search(k)
             else not _is_packet(k, v) and bool(DEGREES.search(v)))
        for k, v in (out.get("comments") or {}).items() if isinstance(out.get("comments"), dict)
    ):
        left.append("comments")
    iptc = meta.get("iptc")
    if isinstance(iptc, dict):
        places = {str(number) for number in IPTC_LOCATION_DATASETS}
        out["iptc"] = {k: v for k, v in iptc.items() if k.partition(":")[0] not in places}
        if any(DEGREES.search(text) for v in out["iptc"].values() for text in _texts(v)):
            left.append("iptc")
    derived = meta.get("derived")
    if isinstance(derived, dict) and "gps" in derived:
        out["derived"] = {k: v for k, v in derived.items() if k != "gps"}
    for section in ("exif", "iptc", "comments", "derived"):
        if out.get(section) == {} and meta.get(section):
            del out[section]
    return (meta if out == meta else out), left


__all__ = [
    "DEGREES",
    "EXIF_EMBEDDED_BLOCKS",
    "NotEditable",
    "XMP_PLACES",
    "cut_xmp",
    "drop_location",
    "keyword_names_location",
    "names_location",
]
