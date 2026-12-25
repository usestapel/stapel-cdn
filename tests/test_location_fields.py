"""``cdn_drop_source_location`` removes the location and not one byte more."""
import copy
import io
import json
from io import StringIO

import pytest
from django.core.management import call_command
from PIL import Image as PILImage
from PIL.PngImagePlugin import PngInfo

from stapel_cdn import location_fields
from stapel_cdn.location_fields import cut_xmp, drop_location
from stapel_cdn.models import Image
from stapel_cdn.source_metadata import without_location
from stapel_cdn.tests.test_source_metadata import _jpeg, _make, _media, _seg  # noqa: F401
from stapel_cdn.tests.test_strip_location import jpeg_with_gps, png_with_gps, webp_with_gps

pytestmark = pytest.mark.django_db

HEAD = (
    '<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>\n'
    '<x:xmpmeta xmlns:x="adobe:ns:meta/">\n <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">\n'
)
NAMESPACES = (
    'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:exif="http://ns.adobe.com/exif/1.0/" '
    'xmlns:photoshop="http://ns.adobe.com/photoshop/1.0/" xmlns:xmp="http://ns.adobe.com/xap/1.0/" '
    'xmlns:Iptc4xmpCore="http://iptc.org/std/Iptc4xmpCore/1.0/xmlns/" '
    'xmlns:Iptc4xmpExt="http://iptc.org/std/Iptc4xmpExt/2008-02-29/" xmlns:drone="http://example.com/drone/1.0/"'
)
TAIL = ' </rdf:RDF>\n</x:xmpmeta>\n' + " " * 60 + '\n<?xpacket end="w"?>'
KEPT = (
    "   <dc:title><rdf:Alt><rdf:li xml:lang='x-default'>Tom &amp; <![CDATA[<b>]]> Åse</rdf:li></rdf:Alt></dc:title>\n"
    "   <photoshop:Credit>A &lt; B</photoshop:Credit>\n   <!-- a comment -->\n"
)


def packet(attributes="", elements="", kept=KEPT):
    return (
        f'{HEAD}  <rdf:Description rdf:about=""  {NAMESPACES} xmp:CreatorTool="Acme > 1"{attributes}>\n'
        f"{kept}{elements}  </rdf:Description>\n{TAIL}"
    )


def stored(settings, data, name="p.jpg"):
    """The full copy the sanitiser child reads from a real file."""
    settings.STAPEL_CDN = {**settings.STAPEL_CDN, "PRESERVE_SOURCE_LOCATION": True}
    return _make(data, name)


def run(*args):
    out = StringIO()
    call_command("cdn_drop_source_location", *args, stdout=out)
    *named, last = out.getvalue().strip().splitlines()
    pairs = last.removeprefix("cdn_drop_source_location summary: ").split()
    return {k: int(v) for k, v in (p.split("=") for p in pairs)}, named


class TestXmp:
    @pytest.mark.parametrize("attributes,elements", [
        (' exif:GPSLatitude="52,31.2N" exif:GPSLongitude=\'13,24.3E\'', ""),
        (' photoshop:City="Berlin" photoshop:State="Berlin" photoshop:Country="DE"', ""),
        (' Iptc4xmpCore:Location="Mitte" Iptc4xmpCore:CountryCode="DE"', ""),
        ("", "<exif:GPSLatitude>52,31.2N</exif:GPSLatitude><exif:GPSAltitude/>"),
        ("", "<photoshop:City>Berlin</photoshop:City >"),
        ("", "<Iptc4xmpExt:LocationCreated><rdf:Bag><rdf:li rdf:parseType='Resource'><Iptc4xmpExt:City>"
             "Berlin</Iptc4xmpExt:City></rdf:li></rdf:Bag></Iptc4xmpExt:LocationCreated>"),
        ("", '<Iptc4xmpExt:LocationShown rdf:resource="a>b"/>'),
        (' drone:GpsLatitude="52.52"', "<drone:GpsLongitude>13.4</drone:GpsLongitude>"),
    ])
    def test_only_the_location_goes(self, attributes, elements):
        assert cut_xmp(packet(attributes, elements)) == packet()

    def test_another_prefix_for_the_same_namespace(self):
        text = '<a xmlns:p="http://ns.adobe.com/photoshop/1.0/" p:City="Berlin" p:Credit="C"><p:State>x</p:State></a>'
        assert cut_xmp(text) == '<a xmlns:p="http://ns.adobe.com/photoshop/1.0/" p:Credit="C"></a>'

    def test_the_same_name_in_another_namespace_stays(self):
        text = '<a xmlns:p="http://example.com/x/" p:City="Berlin" City="x"><p:Location>x</p:Location></a>'
        assert cut_xmp(text) is text

    @pytest.mark.parametrize("text", [packet(), "", "no xml", "<a", '<a b="1"/>', "<a>\ud800</a>"])
    def test_without_a_location_it_is_the_same_object(self, text):
        assert cut_xmp(text) is text

    @pytest.mark.parametrize("text", [
        packet(' photoshop:City="Berlin"')[:-120], '<a exif:GPSLatitude="1"',
        '<!DOCTYPE a [<!ENTITY e "x">]><a exif:GPSLatitude="1">&e;</a>',
    ])
    def test_what_cannot_be_cut_is_refused(self, text):
        with pytest.raises(location_fields.NotEditable):
            cut_xmp(text)


    @pytest.mark.parametrize("field", [
        '<GPSLatitude xmlns="http://ns.adobe.com/exif/1.0/">52,31.2N</GPSLatitude>',
        '<City xmlns="http://ns.adobe.com/photoshop/1.0/">Berlin</City>',
        '<Location xmlns="http://iptc.org/std/Iptc4xmpCore/1.0/xmlns/">Mitte</Location>',
        '<q:lat xmlns:q="http://www.w3.org/2003/01/geo/wgs84_pos#">52.5</q:lat>',
        '<Iptc4xmpExt:City>Berlin</Iptc4xmpExt:City>',
    ])
    def test_a_field_counts_by_its_namespace_and_not_its_prefix(self, field):
        assert cut_xmp(packet("", field)) == packet()

    def test_a_default_namespace_is_inherited(self):
        text = '<a xmlns="http://ns.adobe.com/photoshop/1.0/"><City>B</City><Credit>C</Credit><b xmlns=""><City>x</City></b></a>'
        assert cut_xmp(text) == text.replace("<City>B</City>", "")

    def test_without_a_prefix_and_malformed(self):
        with pytest.raises(location_fields.NotEditable):
            cut_xmp('<City xmlns="http://ns.adobe.com/photoshop/1.0/">Berlin')


class TestCopy:
    CHUNKS = {
        "exif:GPSLatitude": "52/1, 31/1, 12/1", "exif:GPSLongitude": "13/1, 24/1, 18/1",
        "photoshop:City": "Berlin", "Iptc4xmpExt:LocationCreated": "Berlin", "Location": "Berlin",
        "XMP-photoshop:State": "Berlin",
    }

    @pytest.mark.parametrize("name", list(CHUNKS))
    def test_a_text_chunk_that_is_a_location_goes(self, name):
        rest = {"png-comment-1-Software": "x", "png-comment-2-exif:Make": "Acme", "png-comment-3-State": "idle"}
        meta = {"v": 1, "comments": {**rest, f"png-comment-0-{name}": self.CHUNKS[name]}}
        assert drop_location(meta) == ({"v": 1, "comments": rest}, [])
        assert name not in str(without_location(meta))
        assert drop_location({"v": 1, "comments": {f"png-comment-0-{name}": "x"}})[0] == {"v": 1}

    @pytest.mark.parametrize("meta,left", [
        ({"comments": {"png-comment-0-Comment": "+52.5200+013.4050/"}}, "comments"),
        ({"iptc": {"120:Caption/Abstract": "52.5200, 13.4050"}}, "iptc"),
        ({"exif": {"ifd0-XMLPacket": " ".join(str(b) for b in packet(' photoshop:City="B"').encode())}}, "exif"),
        ({"exif": {"ifd0-IPTC/NAA": "0x1c 0x02 0x5a 0x00 0x06 0x42"}}, "exif"),
    ])
    def test_a_location_in_a_text_or_a_dump_is_reported(self, meta, left):
        clean, found = drop_location(meta)
        assert clean is meta and found == [left]
        assert without_location(meta) != meta

    @pytest.mark.parametrize("name,uri", [
        (n, u) for u, names in location_fields.XMP_PLACES.items() for n in sorted(names)
    ])
    def test_a_new_copy_never_keeps_what_the_command_removes(self, name, uri):
        prefix = next(k for k, v in location_fields._NS.items() if v == uri)
        meta = {"v": 1, "comments": {f"png-comment-0-{prefix}:{name}": "x"}}
        assert drop_location(meta)[0] == without_location(meta) == {"v": 1}

    def test_everything_but_the_location_stays(self):
        meta = {
            "v": 1,
            "exif": {
                "ifd0-Make": "AcmeCam", "ifd0-GPSTag": "1234", "ifd0-XMLPacket": "60 63 120 112",
                "ifd2-MakerNote": "47 50 53 20 (dump)", "ifd2-UserComment": "at the location",
                "ifd3-GPSLatitude": "52 31 12", "ifd3-GPSVersionID": "2 3 0 0",
            },
            "xmp": packet(' photoshop:City="Berlin"'),
            "comments": {"png-comment-0-XML:com.adobe.xmp": packet(' exif:GPSLatitude="52,31.2N"'),
                         "png-comment-1-Software": "AcmeEdit", "png-comment-2-Comment": "kept"},
            "iptc": {"5:Object Name": "Title", "26:x": "DEU", "27:x": "Berlin", "90:City": "Berlin",
                     "92:Sub-location": "Mitte", "95:Province/State": "Berlin", "100:Country Code": "DEU",
                     "101:Country Name": "Germany", "120:Caption/Abstract": "in Berlin"},
            "blobs": {"exif-data": {"omitted": "166 bytes"}},
            "derived": {"gps": {"lat": 1.0, "lon": 2.0}, "camera": {"make": "AcmeCam"}},
        }
        before = copy.deepcopy(meta)
        clean, left = drop_location(meta)
        assert meta == before and left == []
        expected = copy.deepcopy(meta)
        for tag in ("ifd0-GPSTag", "ifd3-GPSLatitude", "ifd3-GPSVersionID"):
            del expected["exif"][tag]
        expected["xmp"] = expected["comments"]["png-comment-0-XML:com.adobe.xmp"] = packet()
        expected["iptc"] = {"5:Object Name": "Title", "120:Caption/Abstract": "in Berlin"}
        del expected["derived"]["gps"]
        assert clean == expected
        assert drop_location(clean) == (clean, []) and drop_location(clean)[0] is clean

    @pytest.mark.parametrize("meta", [
        None, {}, {"v": 1}, {"v": 1, "exif": None, "xmp": {"omitted": "9 bytes"}, "comments": []},
        {"v": 1, "exif": {"ifd3-GPSVersionID": "2 3 0 0", "ifd3-GPSDateStamp": "2024:05:01", "ifd0-GPSTag": "9"}},
        {"v": 1, "exif": {"ifd2-MakerNote": "47 50 53 20", "ifd2-UserComment": "gps off"}, "xmp": packet(),
         "comments": {"png-comment-0-Raw profile type exif": "exif\n 8\n" + "4578" * 8}},
    ])
    def test_without_a_location_it_is_the_same_object(self, meta):
        clean, left = drop_location(meta)
        assert clean is meta and left == []

    def test_a_packet_that_cannot_be_edited_leaves_the_copy_alone(self):
        meta = {"v": 1, "exif": {"ifd3-GPSLatitude": "52"}, "iptc": {"90:City": "Berlin"},
                "xmp": '<a exif:GPSLatitude="1"'}
        clean, left = drop_location(meta)
        assert clean is meta and left == ["xmp"]

    def test_a_raw_exif_profile_with_a_position_is_reported(self):
        block = b"Exif\x00\x00II*\x00\x08\x00\x00\x00\x01\x00\x25\x88\x04\x00\x01\x00\x00\x00\x1a\x00\x00\x00"
        meta = {"v": 1, "comments": {"png-comment-0-Raw profile type exif": f"\nexif\n  {len(block)}\n{block.hex()}\n"}}
        clean, left = drop_location(meta)
        assert clean is meta and left == ["comments"]

    @pytest.mark.parametrize("kind,block,holds", [
        ("iptc", b"8BIM\x04\x04\x00\x00\x00\x00\x00\x0c\x1c\x02\x5a\x00\x06Berlin", True),
        ("iptc", b"8BIM\x04\x04\x00\x00\x00\x00\x00\x0c\x1c\x02\x05\x00\x06A name", False),
        ("xmp", packet(' photoshop:City="Berlin"').encode(), True),
        ("xmp", packet().encode(), False),
    ])
    def test_a_raw_iptc_or_xmp_profile_is_reported(self, kind, block, holds):
        meta = {"v": 1, "comments": {f"png-comment-0-Raw profile type {kind}": f"\n{kind}\n  {len(block)}\n{block.hex()}\n"}}
        clean, left = drop_location(meta)
        assert clean is meta and left == (["comments"] if holds else [])


class TestFromFiles:
    def test_a_file_without_a_location_is_untouched_and_not_counted(self, settings):
        exif = PILImage.Exif()
        exif[0x010F] = "AcmeCam"
        exif.get_ifd(0x8769)[0x927C] = b"GPS 52.5200,13.4050"  # maker note
        jpeg = _jpeg(exif=exif.tobytes(), segments=_seg(0xE1, b"http://ns.adobe.com/xap/1.0/\x00" + packet().encode()))
        text = PngInfo()
        text.add_text("Software", "AcmeEdit")
        text.add_text("Comment", "geotag me")
        png = io.BytesIO()
        PILImage.new("RGB", (30, 20)).save(png, "PNG", pnginfo=text)
        rows = [stored(settings, jpeg), stored(settings, png.getvalue(), "p.png")]
        assert rows[0].source_metadata["xmp"] == packet()
        assert "AcmeEdit" in json.dumps(rows[1].source_metadata)
        files = {r.pk: open(r.original.path, "rb").read() for r in rows}
        report, named = run("--apply")
        assert (report["scanned"], report["located"], report["cleaned"], report["not_removed"]) == (2, 0, 0, 0)
        assert named == []
        for row in rows:
            before = row.source_metadata
            row.refresh_from_db()
            assert json.dumps(row.source_metadata, sort_keys=True) == json.dumps(before, sort_keys=True)
            assert open(row.original.path, "rb").read() == files[row.pk]

    @pytest.mark.parametrize("data,name", [
        (lambda: jpeg_with_gps(size=(64, 48)), "p.jpg"), (png_with_gps, "p.png"), (webp_with_gps, "p.webp"),
    ])
    def test_a_file_with_one_loses_only_it(self, settings, data, name):
        row = stored(settings, data(), name)
        before = row.source_metadata
        assert "gps" in before["derived"]
        report, _named = run("--apply")
        assert (report["located"], report["cleaned"]) == (1, 1)
        row.refresh_from_db()
        after = row.source_metadata
        assert "gps" not in after["derived"]
        gone = set(before["exif"]) - set(after["exif"])
        assert gone and all(k.startswith("ifd3-") or "-GPS" in k for k in gone)
        assert {k: v for k, v in before["exif"].items() if k not in gone} == after["exif"]
        assert before.get("blobs") == after.get("blobs")
        places = {k for k in before.get("iptc") or {} if k.partition(":")[0] in ("90", "101")}
        assert bool(places) is (name == "p.jpg")
        assert {k: v for k, v in (before.get("iptc") or {}).items() if k not in places} == (after.get("iptc") or {})
        for key, value in (before.get("comments") or {}).items():
            if "xmp" not in key.lower():
                assert after["comments"][key] == value
        assert run("--apply")[0]["located"] == 0

    def test_a_png_text_chunk_keeps_the_rest_of_its_packet(self, settings):
        located = packet(' exif:GPSLatitude="52,31.2N" exif:GPSLongitude="13,24.3E"')
        text = PngInfo()
        text.add_itxt("XML:com.adobe.xmp", located)
        text.add_text("Software", "AcmeEdit")
        png = io.BytesIO()
        PILImage.new("RGB", (30, 20)).save(png, "PNG", pnginfo=text)
        row = stored(settings, png.getvalue(), "p.png")
        assert located in self._texts(row)
        run("--apply")
        row.refresh_from_db()
        assert packet() in self._texts(row) and "AcmeEdit" in self._texts(row)

    @staticmethod
    def _texts(row):
        meta = row.source_metadata
        return [meta.get("xmp"), *(meta.get("comments") or {}).values()]

    def test_what_stays_is_named(self):
        row = _make(_jpeg(size=(20, 20)))
        meta = {"v": 1, "iptc": {"90:City": "Berlin"}, "xmp": '<a exif:GPSLatitude="1"'}
        Image.objects.update(source_metadata=meta)
        report, named = run("--apply")
        assert (report["located"], report["not_removed"]) == (0, 1)
        assert named == [f"image {row.pk}: location present, not removed (xmp)"]
        row.refresh_from_db()
        assert row.source_metadata == meta

    def test_a_copy_with_only_an_iptc_city_loses_only_it(self):
        row = _make(_jpeg(size=(20, 20)))
        rest = {"v": 1, "exif": {"ifd0-Make": "AcmeCam"}}
        Image.objects.update(source_metadata={**rest, "iptc": {"90:City": "Berlin", "80:By-line": "A"}})
        report, named = run()
        assert (report["located"], report["cleaned"], report["not_removed"], named) == (1, 0, 0, [])
        report, _named = run("--apply")
        assert (report["located"], report["cleaned"], report["not_removed"]) == (1, 1, 0)
        row.refresh_from_db()
        assert row.source_metadata == {**rest, "iptc": {"80:By-line": "A"}}
        assert run("--apply")[0]["located"] == 0
