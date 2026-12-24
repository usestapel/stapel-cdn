"""What of the retained metadata says where a picture was taken, and that a
deployment does not keep it unless it asks to."""
import json
from io import StringIO

import pytest
from django.core.management import CommandError, call_command

from stapel_cdn.models import Image
from stapel_cdn.source_metadata import has_location, without_location
from stapel_cdn.tests.test_source_metadata import _iptc_segment, _make, _media, _seg, _jpeg  # noqa: F401
from stapel_cdn.tests.test_strip_location import jpeg_with_gps

pytestmark = pytest.mark.django_db

FULL = {
    "v": 1,
    "exif": {
        "ifd0-Make": "AcmeCam", "ifd0-XMLPacket": "<x/>", "ifd0-IPTC/NAA": "x",
        "ifd0-ImageResources": "x", "ifd0-GPSTag": "1234", "ifd2-DateTimeOriginal": "2024:05:01 12:34:56",
        "ifd2-OffsetTimeOriginal": "+02:00", "ifd2-UserComment": "lat 52.5200, 13.4050",
        "ifd3-GPSLatitude": "52 31 12", "ifd3-GPSDateStamp": "2024:05:01", "ifd3-0x9999": "vendor",
    },
    "xmp": "<x:xmpmeta photoshop:City='Berlin'/>",
    "iptc": {
        "26:ContentLocationCode": "DEU", "27:ContentLocationName": "Berlin", "90:City": "Berlin",
        "92:Sublocation": "Mitte", "95:ProvinceState": "Berlin", "100:CountryCode": "DEU",
        "101:Country": "Germany", "120:Caption": "a birthday", "80:Byline": "A. Author",
    },
    "comments": {
        "XML:com.adobe.xmp": "<x/>", "Raw profile type exif": "4578", "Location": "Berlin",
        "Software": "AcmeEdit",
    },
    "derived": {"camera": {"make": "AcmeCam"}, "gps": {"lat": 52.52, "lon": 13.4},
                "captured_at": "2024-05-01T12:34:56+02:00"},
}


def test_exactly_what_goes_and_what_stays():
    before = json.loads(json.dumps(FULL))
    clean = without_location(FULL)
    assert FULL == before  # the argument is not changed
    assert clean == {
        "v": 1,
        "exif": {"ifd0-Make": "AcmeCam", "ifd2-DateTimeOriginal": "2024:05:01 12:34:56",
                 "ifd2-OffsetTimeOriginal": "+02:00"},
        "xmp": {"omitted": f"{len(FULL['xmp'])} bytes"},
        "iptc": {"120:Caption": "a birthday", "80:Byline": "A. Author"},
        "comments": {"Software": "AcmeEdit"},
        "derived": {"camera": {"make": "AcmeCam"}, "captured_at": "2024-05-01T12:34:56+02:00"},
    }
    assert not has_location(clean)
    assert without_location(clean) is clean


@pytest.mark.parametrize("value", [None, {}, {"v": 1}, {"v": 1, "exif": None, "iptc": [], "derived": 3}])
def test_shapes_without_a_location_are_returned_as_they_are(value):
    assert without_location(value) is value


def test_a_section_with_nothing_else_in_it_goes():
    assert without_location(
        {"v": 1, "exif": {"ifd3-GPSLatitude": "1"}, "derived": {"gps": {"lat": 1, "lon": 2}}}
    ) == {"v": 1}


class TestCapture:
    def test_by_default_no_location_is_stored(self):
        meta = _make(jpeg_with_gps(size=(64, 48))).source_metadata
        text = json.dumps(meta)
        assert meta["derived"]["camera"] == {"make": "AcmeCam"}
        assert "GPS" not in text and "Berlin" not in text and "52.52" not in text
        assert not has_location(meta)

    def test_a_maker_note_is_not_stored(self, settings):
        """A camera's own copy of the position, printed as a dump of bytes."""
        from PIL import Image as PILImage

        exif = PILImage.Exif()
        exif[0x010F] = "AcmeCam"
        note = b"GPS 52.5200,13.4050"
        exif.get_ifd(0x8769)[0x927C] = note
        meta = _make(_jpeg(exif=exif.tobytes())).source_metadata
        text = json.dumps(meta)
        assert "MakerNote" not in text and note.hex(" ") not in text and "52.52" not in text
        assert meta["derived"]["camera"] == {"make": "AcmeCam"}
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "PRESERVE_SOURCE_LOCATION": True}
        kept = _make(_jpeg(size=(30, 20), exif=exif.tobytes()), "k.jpg").source_metadata
        assert "ifd2-MakerNote" in kept["exif"]

    @pytest.mark.parametrize("value", ["47 50 53 20 35 32 (47 50 53, Undefined, 6 components, 6 bytes)",
                                       "40 bytes undefined data (x, Undefined, 40 components, 40 bytes)"])
    def test_no_dump_of_bytes_is_kept(self, value):
        assert without_location({"v": 1, "exif": {"ifd2-0xa999": value, "ifd0-Make": "A"}}) == {
            "v": 1, "exif": {"ifd0-Make": "A"},
        }

    def test_an_explicit_setting_keeps_the_full_copy(self, settings):
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "PRESERVE_SOURCE_LOCATION": True}
        meta = _make(jpeg_with_gps(size=(64, 48))).source_metadata
        assert has_location(meta) and meta["iptc"]["90:City"] == "Berlin"


class TestCommand:
    @pytest.fixture
    def located(self, settings):
        """Copies stored with the location, as before 0.36, and one without."""
        plain = settings.STAPEL_CDN
        settings.STAPEL_CDN = {**plain, "PRESERVE_SOURCE_LOCATION": True}
        rows = [_make(jpeg_with_gps(size=(32 + i, 24)), f"{i}.jpg") for i in range(3)]
        settings.STAPEL_CDN = plain
        rows.append(_make(_jpeg(size=(20, 20)), "plain.jpg"))
        return rows

    def _run(self, *args):
        out = StringIO()
        call_command("cdn_drop_source_location", *args, stdout=out)
        line = out.getvalue().strip().splitlines()[-1].removeprefix("cdn_drop_source_location summary: ")
        return {k: int(v) for k, v in (pair.split("=") for pair in line.split())}

    def _with_location(self):
        return sum(has_location(m) for m in Image.objects.values_list("source_metadata", flat=True))

    def test_dry_run_apply_and_again(self, located):
        report = self._run()
        assert (report["located"], report["cleaned"], report["finished"]) == (3, 0, 1)
        assert self._with_location() == 3
        report = self._run("--apply")
        assert (report["located"], report["cleaned"]) == (3, 3)
        assert self._with_location() == 0
        image = located[0]
        image.refresh_from_db()
        assert image.source_metadata["derived"]["camera"] == {"make": "AcmeCam"}
        again = self._run("--apply")
        # Their IPTC place names are no GPS and no XMP field: named, not removed.
        assert (again["located"], again["not_removed"]) == (0, 3)

    def test_bounded_and_resumed(self, located):
        first = self._run("--apply", "--limit", "2")
        assert (first["cleaned"], first["finished"], first["last_id"]) == (2, 0, located[1].pk)
        rest = self._run("--apply", "--after", str(first["last_id"]))
        assert (rest["cleaned"], rest["finished"]) == (1, 1)
        assert self._with_location() == 0

    def test_a_copy_cleared_meanwhile_is_not_written_back(self, located):
        from stapel_cdn.management.commands.cdn_drop_source_location import Command

        Image.objects.update(source_metadata=None)
        assert Command._clean(located[0].pk) is False
        located[0].refresh_from_db()
        assert located[0].source_metadata is None

    def test_bad_bounds(self):
        with pytest.raises(CommandError):
            call_command("cdn_drop_source_location", "--limit", "0")
