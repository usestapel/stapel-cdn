"""Source metadata: who may hold it, how long, and how hostile input is bounded.

* Only a row with an owner keeps what the file carried: the owner's erasure
  is what clears it. A service-owned row (an imported avatar) or a row whose
  owner was already erased keeps at most the import provenance; the strip
  command never captures into such rows.
* ``SOURCE_METADATA_RETENTION_DAYS`` (default ``None`` = keep while the image
  exists) clears it on older rows: task, beat entry, command, W021.
* The child never refuses an image because its metadata could not be read;
  it bounds the document in linear time; dates are real dates; text carries
  no bidi overrides or line separators; ``VALUE_CAP`` holds.
* A malformed child header is a refusal, never a 500.
"""
import io
import json
import sys
from datetime import timedelta
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone
from PIL import Image as PILImage

from stapel_cdn import _sanitize_worker as worker
from stapel_cdn import geostrip
from stapel_cdn.models import Image
from stapel_cdn.source_metadata import META_CAP, for_row, validate_source_metadata
from stapel_cdn.tests.test_source_metadata import (  # noqa: F401 -- fixture
    _iptc_segment,
    _jpeg,
    _legacy,
    _make,
    _media,
    _user,
)
from stapel_cdn.tests.test_strip_location import assert_no_location, jpeg_with_gps

pytestmark = pytest.mark.django_db


def _run(*args):
    out = StringIO()
    call_command("cdn_strip_location_metadata", *args, stdout=out, stderr=StringIO())
    return out.getvalue()


def _in_process_worker(patches=()):
    """A ``geostrip._run_worker`` stand-in running the child's code here, so
    a test can patch inside it. Same argv, same output bytes."""
    def run(mode_args, data, queue_wait=None, timeout=None):
        assert mode_args[0] == "sanitize"
        args = mode_args[1:]
        out = io.BytesIO()
        with patch.object(sys, "stdout", SimpleNamespace(buffer=out)):
            try:
                worker.sanitize(
                    data, args[0], int(args[1]), int(args[2]), int(args[3]), float(args[4]), args[5] == "1"
                )
            except SystemExit as exc:
                raise geostrip.LocationStripRefused(f"exit {exc.code}") from exc
        return out.getvalue()
    return run


# ------------------------------------------------------------ ownerless rows


class TestOnlyOwnedRowsKeepIt:
    def test_for_row(self):
        meta = {"v": 1, "derived": {"gps": {"lat": 1.0, "lon": 2.0}}, "import": {"host": "h"}}
        assert for_row(meta, owned=True) is meta
        assert for_row(meta, owned=False) == {"v": 1, "import": {"host": "h"}}
        assert for_row({"v": 1, "exif": {"a": "b"}}, owned=False) is None
        assert for_row(None, owned=False) is None

    def test_an_upload_without_an_owner_keeps_none_of_the_file(self):
        data = jpeg_with_gps(size=(32, 24))
        with patch("stapel_cdn.tasks.process_image_async"):
            image = Image.objects.create(
                file_hash=Image.calculate_file_hash(SimpleUploadedFile("s.jpg", data)),
                original=SimpleUploadedFile("s.jpg", data, content_type="image/jpeg"),
                original_filename="s.jpg", file_extension=".jpg", type="avatar", uploaded_by=None,
            )
        assert image.source_metadata is None
        assert image.reencode_report is not None
        assert_no_location(open(image.original.path, "rb").read(), "service upload")

    def test_the_strip_command_never_captures_into_rows_without_an_owner(self, django_capture_on_commit_callbacks):
        erased = _legacy(jpeg_with_gps(size=(64, 48)), "erased.jpg")
        Image.objects.filter(pk=erased.pk).update(uploaded_by=None)  # owner erased before the sweep
        with django_capture_on_commit_callbacks(execute=True):
            out = _run()
        assert "captured source metadata for 0 row(s)" in out
        assert "stripped 1 group(s)" in out
        erased.refresh_from_db()
        assert erased.source_metadata is None
        assert_no_location(open(erased.original.path, "rb").read(), "stripped")

    def test_dry_run_counts_owned_rows_only(self):
        owned = _legacy(jpeg_with_gps(size=(64, 48)), "a.jpg")
        other = _legacy(jpeg_with_gps(size=(40, 30)), "b.jpg")
        Image.objects.filter(pk=other.pk).update(uploaded_by=None)
        assert owned.uploaded_by_id is not None
        assert "would capture source metadata for 1 row(s)" in _run("--dry-run")


# --------------------------------------------------- the strip command keeps size


class TestStripCommandKeepsResolution:
    def test_old_originals_keep_their_pixels_by_default(self, settings, django_capture_on_commit_callbacks):
        old = _legacy(jpeg_with_gps(size=(64, 48)), "old.jpg")
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "MAX_STORED_PIXELS": 1000, "MAX_STORED_IMAGE_SIZE": 500}
        with django_capture_on_commit_callbacks(execute=True):
            assert "stripped 1 group(s)" in _run()
        old.refresh_from_db()
        assert (old.original_width, old.original_height) == (48, 64)  # orientation 6 applied, not shrunk
        assert old.reencode_report["downscaled"] is False
        assert len(old.reencode_report["attempts"]) == 1
        assert_no_location(open(old.original.path, "rb").read(), "stripped")

    def test_the_flag_applies_the_stored_size_policy(self, settings, django_capture_on_commit_callbacks):
        old = _legacy(jpeg_with_gps(size=(64, 48)), "old.jpg")
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "MAX_STORED_PIXELS": 1000}
        with django_capture_on_commit_callbacks(execute=True):
            assert "stripped 1 group(s)" in _run("--apply-stored-size-policy")
        old.refresh_from_db()
        assert old.original_width * old.original_height <= 1000
        assert old.reencode_report["downscaled"] is True


# ----------------------------------------------------------------- retention


def _age(image, days):
    Image.objects.filter(pk=image.pk).update(created_at=timezone.now() - timedelta(days=days))


class TestRetention:
    def test_default_keeps_it_and_the_purge_is_a_no_op(self):
        from stapel_cdn.conf import DEFAULTS
        from stapel_cdn.source_metadata import purge_expired_source_metadata

        assert DEFAULTS["SOURCE_METADATA_RETENTION_DAYS"] is None
        image = _make(jpeg_with_gps(size=(32, 24)))
        _age(image, 10_000)
        assert purge_expired_source_metadata() == 0
        image.refresh_from_db()
        assert image.source_metadata["derived"]["camera"]

    def test_older_rows_lose_it_newer_keep_it_and_the_image_stays(self, settings):
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "SOURCE_METADATA_RETENTION_DAYS": 30}
        old = _make(jpeg_with_gps(size=(32, 24)), "old.jpg")
        new = _make(jpeg_with_gps(size=(40, 30)), "new.jpg")
        _age(old, 31)
        _age(new, 29)

        out = StringIO()
        call_command("cdn_purge_source_metadata", "--dry-run", stdout=out)
        assert "would clear source metadata on 1 image(s) older than 30 day(s)" in out.getvalue()
        old.refresh_from_db()
        assert old.source_metadata is not None

        from stapel_cdn.tasks import purge_source_metadata

        assert purge_source_metadata() == 1
        old.refresh_from_db()
        new.refresh_from_db()
        assert old.source_metadata is None and old.reencode_report is not None
        assert new.source_metadata["derived"]["camera"]["make"] == "AcmeCam"
        assert purge_source_metadata() == 0  # idempotent

    def test_the_command_without_the_setting_says_so(self):
        out = StringIO()
        call_command("cdn_purge_source_metadata", stdout=out)
        assert "is not set" in out.getvalue()

    def test_the_strip_command_does_not_capture_past_retention(self, settings):
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "SOURCE_METADATA_RETENTION_DAYS": 30}
        old = _legacy(jpeg_with_gps(size=(64, 48)), "old.jpg")
        _age(old, 31)
        assert "would capture source metadata for 0 row(s)" in _run("--dry-run")

    def test_beat_entry_only_with_a_retention(self, settings):
        pytest.importorskip("celery")
        from stapel_cdn.tasks import PURGE_SOURCE_METADATA_TASK_NAME, get_cdn_beat_schedule

        assert "cdn-purge-source-metadata" not in get_cdn_beat_schedule()
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "SOURCE_METADATA_RETENTION_DAYS": "90"}
        entry = get_cdn_beat_schedule()["cdn-purge-source-metadata"]
        assert entry["task"] == PURGE_SOURCE_METADATA_TASK_NAME

    def test_w020_when_beat_runs_without_the_purge(self, settings):
        from stapel_cdn.checks import (
            W021_SOURCE_METADATA_PURGE_NOT_SCHEDULED,
            check_source_metadata_purge_schedule,
        )
        from stapel_cdn.tasks import PURGE_SOURCE_METADATA_TASK_NAME

        other = {"x": {"task": "other.task", "schedule": 60}}
        with override_settings(CELERY_BEAT_SCHEDULE=other):
            assert check_source_metadata_purge_schedule() == []  # no retention: nothing promised
            settings.STAPEL_CDN = {**settings.STAPEL_CDN, "SOURCE_METADATA_RETENTION_DAYS": 30}
            assert [f.id for f in check_source_metadata_purge_schedule()] == [W021_SOURCE_METADATA_PURGE_NOT_SCHEDULED]
        with override_settings(CELERY_BEAT_SCHEDULE={**other, "p": {"task": PURGE_SOURCE_METADATA_TASK_NAME}}):
            assert check_source_metadata_purge_schedule() == []
        with override_settings(CELERY_BEAT_SCHEDULE={}):
            assert check_source_metadata_purge_schedule() == []

    @pytest.mark.parametrize("value,expected", [(None, None), (0, None), ("none", None), ("", None), (7, 7), ("30", 30)])
    def test_retention_parsing(self, settings, value, expected):
        from stapel_cdn.source_metadata import retention_days

        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "SOURCE_METADATA_RETENTION_DAYS": value}
        assert retention_days() == expected


# ----------------------------------------------------------- the child, hostile


class TestChildBounds:
    def test_extraction_failure_never_refuses_the_image(self, caplog):
        def boom(image):
            raise RuntimeError("libvips said no")

        data = jpeg_with_gps(size=(32, 24))
        with patch.object(geostrip, "_run_worker", _in_process_worker()), \
                patch.object(worker, "extract_metadata", boom), \
                caplog.at_level("WARNING", logger="stapel_cdn.geostrip"):
            out = geostrip.sanitize_image(data)
        assert out.data and out.source_metadata is None and out.report is not None
        assert any("extraction failed (RuntimeError)" in r.getMessage() for r in caplog.records)
        assert_no_location(out.data, "stored")

    def test_shrink_to_cap_is_linear(self):
        n = 2000
        meta = {"v": 1, "exif": {f"k{i:05d}": "x" * (100 + i % 7) for i in range(n)}}
        calls = []
        real = json.dumps

        def counting(*a, **k):
            calls.append(1)
            return real(*a, **k)

        with patch.object(worker, "json", SimpleNamespace(dumps=counting)):
            out = worker._shrink_to_cap(meta)
        assert len(real(out, ensure_ascii=True)) <= META_CAP
        assert out["truncated"] is True
        assert len(calls) <= 3 * n + 20, len(calls)  # the quadratic loop made millions

    def test_shrink_keeps_what_fits_and_marks_the_largest(self):
        meta = {"v": 1, "exif": {"small": "s", "big": "B" * 70_000}}
        out = worker._shrink_to_cap(meta)
        assert out["exif"] == {"small": "s", "big": {"omitted": "70002 bytes"}}  # JSON quotes counted
        assert out["truncated"] is True

    @pytest.mark.parametrize("stamp,offset,expected", [
        ("2024:05:01 12:34:56", "+02:00", "2024-05-01T12:34:56+02:00"),
        ("2024:05:01 12:34:56", "", "2024-05-01T12:34:56"),
        ("2024:05:01 12:34:56", "+25:00", "2024-05-01T12:34:56"),
        ("2024:02:30 12:00:00", "", None),
        ("9999:99:99 99:99:99", "+02:00", None),
        ("0000:00:00 00:00:00", "", None),
        ("2024:05:01", "", None),
    ])
    def test_captured_at_is_a_real_date(self, stamp, offset, expected):
        assert worker._captured_at(stamp, offset) == expected

    def test_an_impossible_capture_date_from_a_real_file_is_dropped(self):
        exif = PILImage.Exif()
        exif[0x010F] = "AcmeCam"
        exif.get_ifd(0x8769)[0x9003] = "9999:99:99 99:99:99"
        meta = _make(_jpeg(exif=exif.tobytes())).source_metadata
        assert "captured_at" not in (meta.get("derived") or {})
        assert meta["derived"]["camera"] == {"make": "AcmeCam"}

    BIDI = "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\u2028\u2029"

    def test_bidi_and_line_separators_never_reach_the_row(self):
        exif = PILImage.Exif()
        exif[0x010F] = "Acme\u202eCam\u2028X".encode()  # UTF-8 in an ASCII tag, as phones write
        exif[0x0110] = "Mo\u2066del\u2069".encode()
        segments = _iptc_segment((120, "Ber\u202elin".encode()))
        meta = _make(_jpeg(exif=exif.tobytes(), segments=segments)).source_metadata
        assert meta["iptc"]["120:Caption"] == "Berlin"
        text = json.dumps(meta, ensure_ascii=False)
        assert not any(c in text for c in self.BIDI), meta
        assert meta["derived"]["camera"] == {"make": "AcmeCamX", "model": "Model"}

    def test_the_parent_strips_them_too(self):
        raw = json.dumps({"v": 1, "exif": {"k\u202e": "a" + self.BIDI + "b"}, "comments": {"c": "x\u2029y"}})
        assert validate_source_metadata(raw) == {"v": 1, "exif": {"k": "ab"}, "comments": {"c": "xy"}}

    def test_value_cap_holds(self):
        assert worker.VALUE_CAP == 2048
        exif = PILImage.Exif()
        exif[0x010F] = "M" * 3000  # Make, over VALUE_CAP
        exif[0x0110] = "m" * 1000  # Model, under it
        meta = _make(_jpeg(exif=exif.tobytes())).source_metadata
        assert set(meta["exif"]["ifd0-Make"]) == {"omitted"}
        assert meta["exif"]["ifd0-Model"].startswith("m" * 1000)


# --------------------------------------------------------- the child's header


class TestMalformedHeader:
    @pytest.mark.parametrize("header", [
        b'{"w": 8, "h": 8}',
        b'{"ext": ".jpg", "h": 8}',
        b'{"ext": ".jpg", "w": "eight", "h": 8}',
        b'{"ext": ".exe", "w": 8, "h": 8}',
        b'{"ext": ".jpg", "w": 0, "h": 8}',
        b'{"ext": ".jpg", "w": 1e400, "h": 8}',
        b'[]',
        b'"x"',
    ])
    def test_is_a_refusal_not_a_crash(self, header):
        with patch.object(geostrip, "_run_worker", return_value=header + b"\n" + b"\xff\xd8body"):
            with pytest.raises(geostrip.LocationStripRefused, match="garbage"):
                geostrip.sanitize_image(_jpeg())

    def test_the_upload_route_answers_400_not_500(self):
        from rest_framework.test import APIClient

        client = APIClient()
        client.force_authenticate(_user())
        with patch.object(geostrip, "_run_worker", return_value=b'{"w": 8}\n\xff\xd8'), \
                patch("stapel_cdn.tasks.process_image_async"):
            response = client.post(
                "/cdn/api/v1/upload/avatar/",
                {"file": SimpleUploadedFile("a.jpg", _jpeg(), content_type="image/jpeg")},
                format="multipart",
            )
        assert response.status_code == 400, response.content
        assert response.json()["localizable_error"] == "error.400.image_not_sanitizable"
        assert Image.objects.count() == 0
