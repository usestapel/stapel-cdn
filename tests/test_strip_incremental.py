"""The strip command as a resumable, incremental sweep; generic files; reuse.

* Stopped at any step, the next normal run brings the group to the same end
  state (:class:`TestInterruption` kills it at every step).
* A judged group is marked and not visited again; ``--all``, ``--limit``,
  ``--time-budget``, ``--only``, ``--dry-run`` and the exit code.
* An image uploaded as a generic file is treated by its bytes.
* An upload that matches an unjudged stored original replaces it.
"""
import inspect
import os
import re
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import CommandError, call_command
from django.test import override_settings
from django.utils import timezone
from PIL import Image as PILImage

from stapel_cdn import geostrip, stripping
from stapel_cdn.geostrip import metadata_fields
from stapel_cdn.management.commands.cdn_strip_location_metadata import CLAIM_SECONDS, Command
from stapel_cdn.models import File, Image
from stapel_cdn.services import ImageProcessingService
from stapel_cdn.storage import OverwriteStorage
from stapel_cdn.tests.test_strip_location import (  # noqa: F401 -- fixture
    _exif,
    _legacy,
    _make,
    _media,
    assert_no_location,
    heic_decodes,
    jpeg_with_gps,
    png_with_gps,
)

pytestmark = pytest.mark.django_db

SMALL = {"size": (64, 48)}
SUMMARY = re.compile(
    r"^cdn_strip_location_metadata summary: groups=(\d+) stripped=(\d+) clean=(\d+) "
    r"repaired=(\d+) failed=(\d+) skipped=(\d+) remaining=(\d+) dry_run=([01])$"
)
NAMES = ("groups", "stripped", "clean", "repaired", "failed", "skipped", "remaining", "dry_run")


class Killed(BaseException):
    """Not an Exception: like SIGKILL, no error handling runs."""


def run(*args):
    out, err = StringIO(), StringIO()
    call_command("cdn_strip_location_metadata", *args, stdout=out, stderr=err)
    return out.getvalue(), err.getvalue()


def counts(*args) -> dict:
    out, err = run(*args)
    found = SUMMARY.match(out.splitlines()[-1])
    assert found, out
    return {**dict(zip(NAMES, map(int, found.groups()))), "err": err}


def content(row) -> bytes:
    with open(row.original.path, "rb") as handle:
        return handle.read()


def legacy(settings, data, name="p.jpg", processed=False):
    """A row stored before the sanitiser existed; settings re-announced after."""
    image = _legacy(data, name)
    settings.STAPEL_CDN = dict(settings.STAPEL_CDN)
    assert image.location_stripped_at is None
    if processed:
        ImageProcessingService.process_image(image)
    return image


def legacy_file(data, name, owner=None):
    """A File row an older release stored: the received bytes, no mark."""
    from django.conf import settings

    with override_settings(STAPEL_CDN={**settings.STAPEL_CDN, "STRIP_LOCATION_METADATA": False}):
        row = File.objects.create(
            original=ContentFile(data, name=name), original_size=len(data),
            mime_type="application/pdf", uploaded_by=owner,
        )
    assert content(row) == data and row.location_stripped_at is None
    return row


def expire_claims():
    """What an hour does to the claim of a run that was stopped."""
    past = timezone.now() - timedelta(seconds=CLAIM_SECONDS + 1)
    for model in (Image, File):
        model.objects.filter(location_strip_attempted_at__isnull=False).update(
            location_strip_attempted_at=past
        )


def move(row, name):
    """Point the row at a path of the host's choosing."""
    target = row.original.storage.path(name)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    os.replace(row.original.path, target)
    type(row).objects.filter(pk=row.pk).update(original=name)
    row.refresh_from_db()


def user(username="u"):
    from stapel_core.django.users.models import User

    return User.objects.get_or_create(username=username, defaults={"email": f"{username}@example.com"})[0]


def post(url, data, name="p.jpg", content_type="image/jpeg", who="u", **extra):
    from rest_framework.test import APIClient

    client = APIClient()
    client.force_authenticate(user(who))
    with patch("stapel_cdn.tasks.process_image_async"):
        return client.post(
            f"/cdn/api/v1/{url}",
            {"file": SimpleUploadedFile(name, data, content_type=content_type), **extra},
            format="multipart",
        )


def dirty_rendition(image, name="120.webp"):
    path = os.path.join(os.path.dirname(image.original.path), name)
    PILImage.new("RGB", (120, 90)).save(path, "WEBP", exif=_exif())
    return path


def assert_settled(image):
    """The one end state: everything clean, present, described and marked."""
    image.refresh_from_db()
    data = content(image)
    assert_no_location(data, "original")
    assert image.original_size == len(data)
    with PILImage.open(image.original.path) as opened:
        assert (image.original_width, image.original_height) == opened.size
    directory = os.path.dirname(image.original.path)
    listed = {e["url"].rsplit("/", 1)[1] for e in image.variants_meta}
    assert len(listed) in (10, 16)  # a square image has no h branch
    assert set(os.listdir(directory)) == listed | {os.path.basename(image.original.path)}
    for name in listed:
        with open(os.path.join(directory, name), "rb") as handle:
            assert_no_location(handle.read(), name)
        with PILImage.open(os.path.join(directory, name)) as opened:
            opened.load()  # whole, not half-written
    assert image.is_processed
    assert image.location_stripped_at is not None
    assert counts()["groups"] == 0


# -------------------------------------------------------------- interruption


def _before(real):
    def stop(*args, **kwargs):
        raise Killed
    return stop


def _after(real):
    def stop(*args, **kwargs):
        real(*args, **kwargs)
        raise Killed
    return stop


def _half_written(real):
    """Killed while a rendition is being written."""
    def stop(*args, **kwargs):
        real(*args, **kwargs)
        image = Image.objects.get()
        path = os.path.join(os.path.dirname(image.original.path), "240w.webp")
        with open(path, "r+b") as handle:
            handle.truncate(20)
        raise Killed
    return stop


CMD = "stapel_cdn.management.commands.cdn_strip_location_metadata"
STEPS = [
    ("the capture", f"{CMD}.Command._lock", _before),
    ("the temporary file", "stapel_cdn.stripping.os.replace", _before),
    ("the replace, before the commit", "stapel_cdn.stripping.os.replace", _after),
    ("the rows' update, before the commit", "stapel_cdn.stripping.replace_original", _after),
    ("the commit", f"{CMD}.Command._replace", _after),
    ("the leftovers", f"{CMD}.Command._drop_leftovers", _after),
    ("before the render", "stapel_cdn.services.ImageProcessingService.process_image", _before),
    ("the thumbnails", "stapel_cdn.services.ImageProcessingService.generate_thumbnails_only", _after),
    ("inside the previews", "stapel_cdn.services.ImageProcessingService.generate_previews_only", _half_written),
    ("the render", "stapel_cdn.services.ImageProcessingService.process_image", _after),
    ("the stale renditions", f"{CMD}.Command._rerender", _after),
    ("before the mark", f"{CMD}.Command._mark", _before),
]


def _resolve(path):
    owner, name = path.rsplit(".", 1)
    from django.utils.module_loading import import_string

    try:
        target = import_string(owner)
    except ImportError:
        import importlib

        target = importlib.import_module(owner)
    return target, name


class TestInterruption:
    def _kill(self, step, how, *args):
        target, name = _resolve(step)
        stop = how(getattr(target, name))
        if isinstance(inspect.getattr_static(target, name), staticmethod):
            stop = staticmethod(stop)
        with patch.object(target, name, stop), pytest.raises(Killed):
            run(*args)
        assert counts(*args)["groups"] == 0  # still claimed
        expire_claims()

    @pytest.mark.parametrize("label,step,how", STEPS, ids=[s[0] for s in STEPS])
    def test_original_and_renditions(self, settings, label, step, how):
        image = legacy(settings, jpeg_with_gps(**SMALL), processed=True)
        dirty_rendition(image)
        dirty_rendition(image, "999w.webp")  # a tier no longer configured
        self._kill(step, how)
        assert counts()["failed"] == 0
        assert_settled(image)
        assert image.source_metadata["derived"] == {"camera": {"make": "AcmeCam"}}  # no gps

    @pytest.mark.parametrize("label,step,how", STEPS, ids=[s[0] for s in STEPS])
    def test_an_original_that_changes_its_extension(self, settings, tiny_heic_bytes, label, step, how):
        if not heic_decodes(tiny_heic_bytes):
            pytest.skip("this libvips build cannot decode HEVC")
        image = legacy(settings, tiny_heic_bytes, "p.heic")
        self._kill(step, how)
        assert counts()["failed"] == 0
        assert_settled(image)  # and the .heic is gone
        assert image.original.name.endswith(".jpg")

    @pytest.mark.parametrize(
        "label,step,how", [s for s in STEPS if "stripping" not in s[1]],
        ids=[s[0] for s in STEPS if "stripping" not in s[1]],
    )
    def test_a_full_pass_over_a_marked_group(self, settings, label, step, how):
        """Only a rendition is dirty: the case that lost every preview."""
        image = _make(jpeg_with_gps(**SMALL), "p.jpg")
        ImageProcessingService.process_image(image)
        dirty_rendition(image)
        assert image.location_stripped_at is not None
        self._kill(step, how, "--all")
        # A kill before the first write leaves the mark: a full pass finds it.
        assert counts("--all" if label == "the capture" else "--only=images")["failed"] == 0
        assert_settled(image)

    def test_renditions_answer_while_they_are_rendered(self, settings):
        image = legacy(settings, jpeg_with_gps(**SMALL), processed=True)
        dirty_rendition(image)
        directory = os.path.dirname(image.original.path)
        before = set(os.listdir(directory))
        seen = []
        real = ImageProcessingService.process_image

        def look(row):
            seen.append(set(os.listdir(directory)))
            return real(row)

        with patch.object(ImageProcessingService, "process_image", look):
            run()
        assert seen == [before]

    def test_missing_renditions_are_work(self, settings):
        image = legacy(settings, jpeg_with_gps(**SMALL), processed=True)
        run()
        image.refresh_from_db()
        directory = os.path.dirname(image.original.path)
        Image.objects.update(location_stripped_at=None)
        expire_claims()
        os.unlink(os.path.join(directory, "720w.webp"))
        assert counts("--dry-run")["repaired"] == 1
        result = counts()
        assert (result["repaired"], result["stripped"]) == (1, 0)
        assert_settled(image)

    def test_clean_renditions_are_not_rendered_again(self, settings):
        image = legacy(settings, jpeg_with_gps(**SMALL), processed=True)
        with patch.object(ImageProcessingService, "process_image", side_effect=AssertionError):
            assert counts()["stripped"] == 1
        assert_settled(image)

    def test_siblings_share_the_renditions_state(self, settings):
        first = legacy(settings, jpeg_with_gps(**SMALL), processed=True)
        Image.objects.filter(pk=first.pk).update(is_processed=False)
        other = Image.objects.create(
            file_hash=first.file_hash, type=first.type, original=first.original.name,
            original_filename="x.jpg", file_extension=".jpg", original_size=1,
            original_width=1, original_height=1, uploaded_by=user("other"), is_processed=True,
        )
        assert counts()["stripped"] == 1
        assert_settled(first)
        assert_settled(other)
        assert other.preview_b64

    def test_an_image_deleted_while_it_is_rendered_gets_no_files_back(self, settings):
        image = legacy(settings, jpeg_with_gps(**SMALL), processed=True)
        dirty_rendition(image)
        directory = os.path.dirname(image.original.path)

        def rendered_from_memory(row):
            Image.objects.all().delete()
            for name in ("120.webp", "64.webp"):
                PILImage.new("RGB", (4, 4)).save(os.path.join(directory, name))
            os.unlink(os.path.join(directory, "p.jpg"))
            raise RuntimeError("the row is gone")

        with patch.object(ImageProcessingService, "generate_thumbnails_only", rendered_from_memory):
            result = counts()
        assert (result["skipped"], result["failed"]) == (1, 0)
        assert os.listdir(directory) == []

    def test_an_original_that_changes_meanwhile_is_left_for_the_next_run(self, settings):
        image = legacy(settings, jpeg_with_gps(**SMALL))
        newer = jpeg_with_gps(size=(32, 24))
        real = Command._replace

        def swapped(self, *args):
            with open(image.original.path, "wb") as handle:
                handle.write(newer)
            return real(self, *args)

        with patch.object(Command, "_replace", swapped):
            result = counts()
        assert result["failed"] == 1 and result["remaining"] == 1
        assert content(image) == newer
        assert counts()["stripped"] == 1
        assert_settled(image)


# --------------------------------------------------------------- incremental


class TestIncremental:
    def test_a_judged_group_is_not_visited_again(self, settings):
        legacy(settings, jpeg_with_gps(**SMALL), "a.jpg")
        legacy(settings, jpeg_with_gps(size=(40, 30)), "b.jpg")
        assert counts()["stripped"] == 2
        with patch("stapel_cdn.geostrip.metadata_fields", side_effect=AssertionError):
            assert counts()["groups"] == 0

    def test_new_uploads_arrive_marked(self):
        image = _make(jpeg_with_gps(**SMALL), "p.jpg")
        assert image.location_stripped_at is not None
        assert counts()["groups"] == 0

    def test_uploads_with_the_setting_off_do_not(self, settings):
        legacy(settings, jpeg_with_gps(**SMALL))
        assert counts()["stripped"] == 1

    def test_a_new_row_next_to_an_unjudged_one_keeps_the_group_queued(self, settings):
        """Even when the older row goes away: its renditions are shared."""
        old = legacy(settings, jpeg_with_gps(**SMALL), processed=True)
        path = dirty_rendition(old)
        response = post("upload/avatar/", jpeg_with_gps(**SMALL), name="q.jpg", who="second")
        assert response.status_code == 201, response.content
        Image.objects.filter(pk=old.pk).delete()
        assert counts()["stripped"] == 1
        with open(path, "rb") as handle:
            assert_no_location(handle.read())

    def test_limit_and_failures_do_not_starve_the_queue(self, settings):
        """A group that always fails goes to the back, not in front of the rest."""
        legacy(settings, b"\xff\xd8\xff" + b"garbage" * 50, "bad.jpg")
        for n in range(3):
            legacy(settings, jpeg_with_gps(size=(40 + n, 30)), f"{n}.jpg")
        results = [counts("--limit", "1") for _ in range(4)]
        assert [r["groups"] for r in results] == [1, 1, 1, 1]
        assert [r["failed"] for r in results] == [1, 0, 0, 0]
        assert [r["remaining"] for r in results] == [4, 3, 2, 1]

    def test_time_budget_stops_between_groups(self, settings):
        for n in range(3):
            legacy(settings, jpeg_with_gps(size=(40 + n, 30)), f"{n}.jpg")
        ticks = iter([0, 0, 5, 11, 11])
        with patch(f"{CMD}.time.monotonic", lambda: next(ticks)):
            out, _err = run("--time-budget", "10", "--only", "images")
        assert "stopped: time budget" in out and "groups=2" in out and "remaining=1" in out

    @pytest.mark.parametrize("args", [("--limit", "0"), ("--time-budget", "0")])
    def test_bounds_must_be_positive(self, args):
        with pytest.raises(CommandError):
            run(*args)

    def test_all_with_a_limit_rotates(self):
        for n in range(3):
            _make(jpeg_with_gps(size=(40 + n, 30)), f"{n}.jpg")
        for _ in range(3):
            assert counts("--all", "--limit", "1")["groups"] == 1
        assert not Image.objects.filter(location_strip_attempted_at__isnull=True).exists()

    def test_batches_cover_everything(self, settings):
        for n in range(5):
            legacy(settings, jpeg_with_gps(size=(40 + n, 30)), f"{n}.jpg")
        with patch(f"{CMD}.BATCH", 2):
            assert counts("--dry-run")["groups"] == 5
            assert counts("--dry-run", "--all")["groups"] == 5
            assert counts()["groups"] == 5
            assert counts("--all")["groups"] == 5

    def test_a_group_another_run_has_taken_is_left_to_it(self, settings):
        image = legacy(settings, jpeg_with_gps(**SMALL))

        def taken(self, model, started):
            keys = list(real(self, model, started))[:1] if model is File else [
                {"type": image.type, "file_hash": image.file_hash}
            ]
            Image.objects.update(location_strip_attempted_at=timezone.now())
            return iter(keys)

        real = Command._walk
        with patch.object(Command, "_claimable", taken):
            assert counts()["groups"] == 0
        assert metadata_fields(content(image))

    def test_a_run_started_later_leaves_a_group_in_work_alone(self, settings):
        image = legacy(settings, jpeg_with_gps(**SMALL))
        marked = _make(jpeg_with_gps(size=(40, 30)), "m.jpg")
        inner = []
        real = ImageProcessingService.process_image

        def meanwhile(row):
            inner.append([counts(), counts("--all")])
            return real(row)

        with patch.object(ImageProcessingService, "process_image", side_effect=meanwhile):
            assert counts("--only=images")["stripped"] == 1
        normal, full = inner[-1]  # the first render's; the full run renders too
        assert (normal["groups"], normal["remaining"]) == (0, 1)
        assert full["groups"] == 1  # the other image, not the one in work
        assert_settled(image)
        assert marked.pk

    def test_a_claim_expires_and_a_failure_releases_it(self, settings):
        image = legacy(settings, jpeg_with_gps(**SMALL))
        held = timezone.now() - timedelta(seconds=CLAIM_SECONDS - 60)
        Image.objects.update(location_strip_attempted_at=held)
        assert counts()["groups"] == counts("--all")["groups"] == 0
        expire_claims()
        with patch.object(Command, "_replace", side_effect=OSError(5, "x")):
            assert counts()["failed"] == 1
        assert counts()["stripped"] == 1
        assert_settled(image)

    def test_a_new_sibling_of_a_group_in_work_does_not_free_it(self, settings):
        image = legacy(settings, jpeg_with_gps(**SMALL))
        Image.objects.update(location_strip_attempted_at=timezone.now())
        post("upload/avatar/", jpeg_with_gps(**SMALL), who="other")
        assert Image.objects.filter(file_hash=image.file_hash).count() == 2
        assert counts()["groups"] == 0

    def test_only(self, settings):
        legacy(settings, jpeg_with_gps(**SMALL))
        legacy_file(jpeg_with_gps(size=(40, 30)), "scan.pdf")
        assert counts("--only", "files", "--dry-run")["groups"] == 1
        assert counts("--only", "images")["stripped"] == 1
        assert counts()["stripped"] == 1

    def test_dry_run_counts_and_writes_nothing(self, settings, tmp_path):
        image = legacy(settings, jpeg_with_gps(**SMALL))
        kept = legacy_file(jpeg_with_gps(size=(40, 30)), "scan.pdf")
        rows = [list(m.objects.values()) for m in (Image, File)]
        files = {p: os.path.getmtime(p) for p in map(str, tmp_path.rglob("*"))}
        result = counts("--dry-run")
        assert (result["groups"], result["stripped"], result["remaining"], result["dry_run"]) == (2, 2, 2, 1)
        assert rows == [list(m.objects.values()) for m in (Image, File)]
        assert files == {p: os.path.getmtime(p) for p in map(str, tmp_path.rglob("*"))}
        assert image.pk and kept.pk


class TestReporting:
    def _broken(self, settings):
        return legacy(settings, b"\xff\xd8\xff" + b"garbage" * 50, "bad.jpg")

    def test_exit_code(self, settings):
        self._broken(settings)
        assert counts()["failed"] == 1  # exit 0
        with pytest.raises(CommandError, match=r"^1 group\(s\) failed$"):
            run("--fail-on-error")

    def test_fail_on_error_is_quiet_without_failures(self, settings):
        legacy(settings, jpeg_with_gps(**SMALL))
        assert counts("--fail-on-error")["stripped"] == 1

    def test_the_summary_is_printed_before_the_failure(self, settings):
        self._broken(settings)
        out = StringIO()
        with pytest.raises(CommandError):
            call_command("cdn_strip_location_metadata", "--fail-on-error", stdout=out, stderr=StringIO())
        assert SUMMARY.match(out.getvalue().splitlines()[-1])

    def test_output_names_no_file_owner_or_place(self, settings):
        legacy(settings, jpeg_with_gps(**SMALL), "holiday-at-home.jpg")
        gone = legacy(settings, jpeg_with_gps(size=(40, 30)), "holiday-gone.jpg")
        os.unlink(gone.original.path)
        failing = legacy(settings, jpeg_with_gps(size=(41, 30)), "holiday-failing.jpg")

        def broken(self, model, key, plan, report):
            if key["file_hash"] == failing.file_hash:
                raise FileNotFoundError(2, "No such file or directory", failing.original.path)
            return real(self, model, key, plan, report)

        real = Command._replace
        with patch.object(Command, "_replace", broken):
            out, err = run()
        assert "failed=1" in out and "skipped=1" in out and "No such file" in err
        for text in ("holiday", "u@example.com", "52.5", "Berlin", "GPS"):
            assert text not in out + err

    def test_no_image_stack_stops_the_run(self, settings):
        for n in range(3):
            legacy(settings, jpeg_with_gps(size=(40 + n, 30)), f"{n}.jpg")
        with patch(
            "stapel_cdn.geostrip.metadata_fields",
            side_effect=geostrip.LocationStripNoImageStack("no pyvips"),
        ):
            result = counts()
        assert (result["groups"], result["failed"], result["remaining"]) == (1, 1, 3)


# ------------------------------------------------------------- generic files


class TestGenericFiles:
    def _upload(self, data, name, content_type="application/pdf", **kw):
        return post("upload/file/", data, name=name, content_type=content_type, **kw)

    def test_an_image_under_another_name_is_re_encoded(self):
        data = jpeg_with_gps()
        response = self._upload(data, "scan.pdf")
        assert response.status_code == 201, response.content
        row = File.objects.get()
        stored = content(row)
        assert_no_location(stored, "file")
        assert PILImage.open(row.original.path).size == (480, 640)
        assert row.file_hash == File.calculate_file_hash(ContentFile(data))
        assert (row.original_filename, row.file_extension, row.mime_type, row.original_size) == (
            "scan.jpg", ".jpg", "image/jpeg", len(stored)
        )
        assert row.location_stripped_at is not None
        assert counts()["groups"] == 0

    def test_a_host_that_allows_images_as_files(self, settings, tiny_heic_bytes):
        settings.STAPEL_CDN = {
            **settings.STAPEL_CDN, "MAX_STORED_PIXELS": 1000,
            "ALLOWED_FILE_EXTENSIONS": (".jpeg", ".png", ".heic"),
            "ALLOWED_FILE_MIME_TYPES": ("image/jpeg", "image/png", "image/heic"),
        }
        assert self._upload(jpeg_with_gps(), "Holiday.JPEG", "image/jpeg").status_code == 201
        assert self._upload(png_with_gps(), "a.png", "image/png").status_code == 201
        jpeg, png = File.objects.order_by("pk")
        assert jpeg.original_filename == "Holiday.JPEG" and png.original_filename == "a.png"
        for row in (jpeg, png):
            assert_no_location(content(row))
            assert PILImage.open(row.original.path).size == (480, 640)  # never downscaled
        if heic_decodes(tiny_heic_bytes):
            assert self._upload(tiny_heic_bytes, "IMG_1.HEIC", "image/heic").status_code == 201
            row = File.objects.latest("pk")
            assert (row.original_filename, row.mime_type) == ("IMG_1.jpg", "image/jpeg")

    @pytest.mark.parametrize("data", [
        b"%PDF-1.7\n" + b"GPSLatitude 52,31.2N " * 9,
        b"BMW,Audi\n1,2\n",
        b"II*\x00" + b"\x08\x00\x00\x00" * 8,  # TIFF: not a format the sanitiser writes
    ])
    def test_everything_else_is_stored_as_received(self, data):
        with patch("stapel_cdn.geostrip.sanitize_image", side_effect=AssertionError):
            assert self._upload(data, "a.pdf").status_code == 201
        row = File.objects.get()
        assert content(row) == data
        assert (row.original_filename, row.mime_type) == ("a.pdf", "application/pdf")
        assert row.location_stripped_at is not None

    def test_an_image_that_cannot_be_re_encoded_is_refused(self):
        response = self._upload(b"\xff\xd8\xff" + b"garbage" * 50, "scan.pdf")
        assert response.status_code == 400 and b"image_not_sanitizable" in response.content
        assert not File.objects.exists()

    def test_the_setting_off_keeps_the_bytes(self, settings):
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "STRIP_LOCATION_METADATA": False}
        data = jpeg_with_gps(**SMALL)
        assert self._upload(data, "scan.pdf").status_code == 201
        row = File.objects.get()
        assert content(row) == data and row.location_stripped_at is None

    def test_the_model_is_the_backstop(self):
        """A host that creates rows itself gets the same treatment."""
        data = jpeg_with_gps(**SMALL)
        row = File.objects.create(
            original=ContentFile(data, name="scan.pdf"), original_size=len(data), uploaded_by=user(),
        )
        assert_no_location(content(row))
        assert row.original_filename == "scan.jpg" and row.location_stripped_at is not None

    def test_the_command_covers_stored_files(self):
        data = jpeg_with_gps(**SMALL)
        image = legacy_file(data, "scan.pdf", owner=user())
        other = legacy_file(data, "copy.pdf", owner=user("second"))
        document = legacy_file(b"%PDF-1.7 text", "a.pdf", owner=user())
        old_path = image.original.path
        assert counts("--dry-run")["stripped"] == 1
        result = counts()
        assert (result["stripped"], result["clean"], result["failed"]) == (1, 1, 0)
        for row, name in ((image, "scan.jpg"), (other, "copy.jpg")):
            row.refresh_from_db()
            assert_no_location(content(row))
            assert (row.original_filename, row.mime_type) == (name, "image/jpeg")
            assert row.original_size == len(content(row)) and row.location_stripped_at
        assert not os.path.exists(old_path)
        document.refresh_from_db()
        assert content(document) == b"%PDF-1.7 text" and document.location_stripped_at
        assert counts()["groups"] == 0


# ------------------------------------------------- reuse of a stored original


ROUTES = [
    ("upload/avatar/", {}),
    ("upload/image/", {"type": "avatar"}),
    ("images/avatar/upload/", {}),
]


class TestReuse:
    @pytest.mark.parametrize("url,extra", ROUTES)
    def test_an_unjudged_original_is_replaced_not_reused(
        self, settings, url, extra, django_capture_on_commit_callbacks
    ):
        data = jpeg_with_gps(**SMALL)
        image = legacy(settings, data, processed=True)
        with patch("stapel_cdn.models.enqueue_image_processing") as queued:
            with django_capture_on_commit_callbacks(execute=True):
                response = post(url, data, **extra)
        assert response.status_code == 200, response.content
        assert response.data["image"]["id"] == image.pk
        assert Image.objects.count() == 1
        assert_no_location(content(image))
        image.refresh_from_db()
        assert image.original_size == len(content(image))
        assert (image.original_width, image.original_height) == (48, 64)
        assert image.source_metadata["derived"] == {"camera": {"make": "AcmeCam"}}  # no gps
        queued.assert_called_once_with(image.pk)
        assert not image.is_processed
        # The renditions are not judged yet, so the group stays queued ...
        assert image.location_stripped_at is None
        assert counts()["failed"] == 0
        # ... and once it is judged the row is reused without any work.
        assert_settled(image)
        with patch("stapel_cdn.views.sanitize_upload", side_effect=AssertionError):
            assert post(url, data, **extra).status_code == 200

    def test_a_file_is_replaced_too(self, django_capture_on_commit_callbacks):
        data = jpeg_with_gps(**SMALL)
        row = legacy_file(data, "scan.pdf", owner=user())
        old_path = row.original.path
        with django_capture_on_commit_callbacks(execute=True):
            response = post("upload/file/", data, name="scan.pdf", content_type="application/pdf")
        assert response.status_code == 200, response.content
        assert File.objects.count() == 1
        row.refresh_from_db()
        assert_no_location(content(row))
        assert row.original_filename == "scan.jpg" and not os.path.exists(old_path)

    def test_an_unjudged_document_is_simply_reused(self):
        row = legacy_file(b"%PDF-1.7 text", "a.pdf", owner=user())
        response = post("upload/file/", b"%PDF-1.7 text", name="a.pdf", content_type="application/pdf")
        assert response.status_code == 200 and response.data["file"]["id"] == row.pk

    def test_an_upload_that_cannot_be_sanitised_is_not_answered_with_the_old_file(self, settings):
        data = jpeg_with_gps(**SMALL)
        legacy(settings, data)
        with patch("stapel_cdn.views.sanitize_upload", side_effect=geostrip.LocationStripBusy("busy")):
            assert post("upload/avatar/", data).status_code == 503

    def test_another_owners_upload_gets_a_clean_original(self, settings):
        data = jpeg_with_gps(**SMALL)
        legacy(settings, data, "old.jpg")
        assert post("upload/avatar/", data, name="new.jpg", who="second").status_code == 201
        assert_no_location(content(Image.objects.latest("pk")))

    def test_global_scope(self, settings):
        data = jpeg_with_gps(**SMALL)
        image = legacy(settings, data)
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "DEDUP_SCOPE": "global"}
        assert post("upload/avatar/", data, name="new.jpg", who="second").status_code == 201
        assert_no_location(content(Image.objects.exclude(pk=image.pk).get()))

    def test_the_lost_race_does_not_hand_back_an_unjudged_file(self, settings):
        """create_media's fallback after the unique constraint fired."""
        from stapel_cdn.ownership import create_media

        data = jpeg_with_gps(**SMALL)
        image = legacy(settings, data)
        upload = geostrip.sanitize_upload(SimpleUploadedFile("p.jpg", data))
        row = create_media(
            Image, file_hash=image.file_hash, type="avatar", original=upload,
            original_filename="p.jpg", file_extension=".jpg", original_size=upload.size,
            uploaded_by=image.uploaded_by,
        )
        assert row.pk == image.pk
        assert_no_location(content(image))

    def test_a_row_deleted_meanwhile_is_stored_anew(self, settings):
        data = jpeg_with_gps(**SMALL)
        image = legacy(settings, data)
        upload = geostrip.sanitize_upload(SimpleUploadedFile("p.jpg", data))
        Image.objects.all().delete()
        assert stripping.bind_upload(image, upload) is None

    def test_import_from_url(self, settings, monkeypatch):
        from stapel_cdn import fetch, functions
        from stapel_cdn.fetch import FetchedImage

        data = jpeg_with_gps(**SMALL)
        image = legacy(settings, data)
        Image.objects.filter(pk=image.pk).update(uploaded_by=None)
        fetched = FetchedImage(data, "image/jpeg", "h.example", "h.example", 0)
        monkeypatch.setattr(fetch, "fetch_image", lambda url, deadline=None: fetched)
        monkeypatch.setattr(fetch, "enforce_rate_limit", lambda caller: None)
        payload = {"url": "https://h.example/p.jpg", "image_type": "avatar", "caller": "c"}
        assert functions.import_from_url(payload) == {"ref": f"avatar/{image.file_hash}"}
        assert Image.objects.count() == 1
        assert_no_location(content(image))
        image.refresh_from_db()
        assert image.source_metadata is None

    @pytest.mark.parametrize("update_fields", [None, ["original"]])
    def test_a_replaced_original_is_sanitised(self, update_fields):
        """The admin change form can put a new file on an existing row."""
        image = _make(jpeg_with_gps(**SMALL), "p.jpg")
        image.original = SimpleUploadedFile("q.jpg", jpeg_with_gps(size=(32, 24)))
        image.save(update_fields=update_fields)
        image.refresh_from_db()
        assert_no_location(content(image))
        assert (image.original_width, image.original_height) == (24, 32)
        assert image.original_size == len(content(image)) and image.location_stripped_at

        row = File.objects.create(
            original=ContentFile(b"%PDF-1.7", name="a.pdf"), original_size=8, uploaded_by=user(),
        )
        row.original = ContentFile(jpeg_with_gps(**SMALL), name="b.pdf")
        row.save(update_fields=update_fields)
        row.refresh_from_db()
        assert_no_location(content(row))
        assert row.mime_type == "image/jpeg"


def test_every_original_the_library_writes_is_sanitised_or_unmarked(settings):
    """STRIP off, then on: no row ever claims a file that was not judged."""
    image = legacy(settings, jpeg_with_gps(**SMALL))
    image.original_filename = "renamed.jpg"
    image.save()
    image.refresh_from_db()
    assert image.location_stripped_at is None and metadata_fields(content(image))


class TestMarksOfSiblings:
    def test_with_the_setting_off_a_second_owner_takes_the_mark_away(self, settings):
        data = jpeg_with_gps(**SMALL)
        first = _make(data, "p.jpg")
        other = _make(jpeg_with_gps(size=(40, 30)), "p.jpg")
        assert first.location_stripped_at is not None
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "STRIP_LOCATION_METADATA": False}
        with patch("stapel_cdn.tasks.process_image_async"):
            second = Image.objects.create(
                original=ContentFile(data, name="p.jpg"), type=first.type,
                original_filename="p.jpg", original_size=len(data), uploaded_by=user("second"),
            )
        assert second.original.name == first.original.name
        second.delete()
        first.refresh_from_db()
        other.refresh_from_db()
        assert first.location_stripped_at is None and other.location_stripped_at is not None
        assert counts()["stripped"] == 1
        assert_no_location(content(first))

    def test_the_same_for_a_file(self, settings):
        data = jpeg_with_gps(size=(40, 30))
        first = File.objects.create(original=ContentFile(data, name="p.jpg"), original_size=len(data))
        assert first.location_stripped_at is not None
        legacy_file(data, "p.jpg", owner=user())
        first.refresh_from_db()
        assert first.location_stripped_at is None

    def test_a_retyped_unjudged_image_takes_the_marks_of_its_new_group(self, settings):
        data = jpeg_with_gps(**SMALL)
        moving = legacy(settings, data)
        with patch("stapel_cdn.tasks.process_image_async"):
            there = Image.objects.create(
                original=ContentFile(data, name="p.jpg"), type="product", original_filename="p.jpg",
                original_size=len(data), uploaded_by=user("another"),
            )
        Image.objects.filter(pk=moving.pk).update(refs=["shop/1"])
        assert there.location_stripped_at is not None
        call_command(
            "retype_images", "--from", moving.type, "--to", "product", "--claimed-by", "shop",
            stdout=StringIO(),
        )
        there.refresh_from_db()
        moving.refresh_from_db()
        assert moving.type == "product"
        assert there.location_stripped_at is None


class TestSharedDirectories:
    """Rows over paths a host chose, several groups to a directory."""

    @pytest.mark.parametrize("model", [Image, File])
    def test_neighbours_are_kept_until_their_own_turn(self, settings, model):
        rows = []
        for n, letter in enumerate("abc"):
            data = jpeg_with_gps(size=(40 + n, 30))
            row = legacy(settings, data) if model is Image else legacy_file(data, "p.jpg")
            move(row, f"legacy/{letter}.jpg")
            rows.append(row)
        for left in (2, 1, 0):
            result = counts("--limit", "1")
            assert (result["stripped"], result["failed"], result["remaining"]) == (1, 0, left)
            assert all(os.path.exists(r.original.path) for r in rows)
        for n, row in enumerate(rows):
            row.refresh_from_db()
            assert_no_location(content(row))
            with PILImage.open(row.original.path) as opened:
                assert opened.size == (30, 40 + n)  # upright, and its own picture

    def test_files_no_row_owns_are_kept(self, settings):
        row = legacy_file(jpeg_with_gps(size=(40, 30)), "p.jpg")
        move(row, "legacy/a.jpg")
        others = [os.path.join(os.path.dirname(row.original.path), n) for n in ("banner.jpg", "x.geostrip")]
        for path in others:
            with open(path, "wb") as handle:
                handle.write(jpeg_with_gps(size=(50, 30)))
        assert counts()["stripped"] == 1
        assert all(os.path.exists(p) for p in others)

    def test_another_groups_file_in_the_groups_own_directory_is_kept(self, settings):
        image = legacy(settings, jpeg_with_gps(**SMALL))
        guest = legacy_file(jpeg_with_gps(size=(40, 30)), "g.jpg")
        move(guest, f"{image.type}/{image.file_hash}/g.jpg")
        assert counts("--only", "images")["stripped"] == 1
        assert os.path.exists(guest.original.path)
        assert counts()["stripped"] == 1

    @pytest.mark.parametrize("owned", [True, False])
    def test_a_conversion_never_writes_over_another_file(self, settings, tiny_heic_bytes, owned):
        if not heic_decodes(tiny_heic_bytes):
            pytest.skip("this libvips build cannot decode HEVC")
        image = legacy(settings, tiny_heic_bytes, "a.heic")
        move(image, "legacy/a.heic")
        taken = jpeg_with_gps(size=(80, 30))
        if owned:
            move(legacy_file(taken, "a.jpg"), "legacy/a.jpg")
        else:
            with open(image.original.storage.path("legacy/a.jpg"), "wb") as handle:
                handle.write(taken)
        result = counts("--only", "images")
        assert (result["failed"], result["stripped"], result["remaining"]) == (1, 0, 1)
        image.refresh_from_db()
        assert image.original.name == "legacy/a.heic" and content(image) == tiny_heic_bytes
        with open(image.original.storage.path("legacy/a.jpg"), "rb") as handle:
            assert handle.read() == taken

    def test_an_upload_does_not_either(self, settings, tiny_heic_bytes):
        if not heic_decodes(tiny_heic_bytes):
            pytest.skip("this libvips build cannot decode HEVC")
        row = legacy_file(tiny_heic_bytes, "a.heic", owner=user())
        move(row, "legacy/a.heic")
        taken = legacy_file(jpeg_with_gps(size=(80, 30)), "a.jpg")
        move(taken, "legacy/a.jpg")
        before = content(taken)
        response = post("upload/file/", tiny_heic_bytes, "a.pdf", "application/pdf")
        assert response.status_code == 400
        assert content(taken) == before and content(row) == tiny_heic_bytes

    def test_a_conversion_removes_its_own_previous_file(self, settings, tiny_heic_bytes):
        if not heic_decodes(tiny_heic_bytes):
            pytest.skip("this libvips build cannot decode HEVC")
        image = legacy(settings, tiny_heic_bytes, "a.heic")
        move(image, "legacy/a.heic")
        real = os.replace
        with patch("stapel_cdn.stripping.os.replace", _after(real)), pytest.raises(Killed):
            run()
        expire_claims()  # legacy/a.jpg is there, and no row names it
        assert counts()["stripped"] == 1
        image.refresh_from_db()
        assert image.original.name == "legacy/a.jpg"
        assert os.listdir(os.path.dirname(image.original.path)) == ["a.jpg"]

    def test_a_previous_file_another_row_names_is_kept(self, settings, tiny_heic_bytes):
        if not heic_decodes(tiny_heic_bytes):
            pytest.skip("this libvips build cannot decode HEVC")
        image = legacy(settings, tiny_heic_bytes, "a.heic")
        move(image, "legacy/a.heic")
        File.objects.bulk_create([File(
            file_hash="0" * 64, original="legacy/a.heic", original_filename="a.heic",
            file_extension=".heic", original_size=1,
        )])
        assert counts("--only", "images")["stripped"] == 1
        assert os.path.exists(image.original.storage.path("legacy/a.heic"))


@pytest.fixture(params=["folding storage", "native"])
def case_insensitive(request, tmp_path):
    """``IMG.JPG`` and ``IMG.jpg`` are one file: on the volume itself where it
    is so, and everywhere through a storage that folds the case of file names."""
    if request.param == "native":
        (tmp_path / "Case").touch()
        if not (tmp_path / "cASE").exists():
            pytest.skip("this volume is case-sensitive")
        yield
        return
    real = OverwriteStorage.path

    def folded(self, name):
        directory, base = os.path.split(real(self, name))
        return os.path.join(directory, base.lower())

    with patch.object(OverwriteStorage, "path", folded):
        yield


@pytest.mark.usefixtures("case_insensitive")
class TestCaseInsensitiveVolumes:
    def _stored_as(self, row, name="IMG.JPG"):
        """The row's spelling, which the folding storage lowers on a save."""
        name = f"{os.path.dirname(row.original.name)}/{name}"
        type(row).objects.filter(pk=row.pk).update(original=name)
        row.refresh_from_db()
        assert os.path.exists(row.original.path)
        return row

    def _check(self, row, name="IMG.jpg"):
        row.refresh_from_db()
        assert os.path.basename(row.original.name) == name
        assert os.path.exists(row.original.path)
        assert_no_location(content(row))

    def test_the_command_on_a_file(self):
        row = self._stored_as(legacy_file(jpeg_with_gps(**SMALL), "IMG.JPG"))
        result = counts()
        assert (result["stripped"], result["failed"], result["remaining"]) == (1, 0, 0)
        self._check(row)

    def test_the_command_on_an_image(self, settings):
        image = self._stored_as(legacy(settings, jpeg_with_gps(**SMALL), "IMG.JPG"))
        result = counts()
        assert (result["stripped"], result["failed"], result["remaining"]) == (1, 0, 0)
        self._check(image)
        assert counts("--all")["clean"] == 1
        self._check(image)

    @pytest.mark.parametrize("model", [Image, File])
    def test_an_upload_of_the_same_bytes(self, settings, model, django_capture_on_commit_callbacks):
        data = jpeg_with_gps(**SMALL)
        row = legacy(settings, data, "IMG.JPG") if model is Image else legacy_file(data, "IMG.JPG")
        self._stored_as(row)
        model.objects.filter(pk=row.pk).update(uploaded_by=user())
        with django_capture_on_commit_callbacks(execute=True):
            response = (
                post("upload/avatar/", data, "IMG.JPG") if model is Image
                else post("upload/file/", data, "scan.pdf", "application/pdf")
            )
        assert response.status_code == 200
        self._check(row)

    def test_in_a_shared_directory_the_name_is_free(self):
        row = legacy_file(jpeg_with_gps(**SMALL), "x.jpg")
        move(row, "legacy/IMG.JPG")
        result = counts()
        assert (result["stripped"], result["failed"]) == (1, 0)
        self._check(row)

    def test_a_failure_after_the_write_keeps_the_file(self):
        """The rows go back to the old spelling, which is the file just written."""
        row = self._stored_as(legacy_file(jpeg_with_gps(**SMALL), "IMG.JPG"))
        real = stripping.replace_original

        def failing(*args):
            real(*args)
            raise OSError(5, "x")

        with patch("stapel_cdn.stripping.replace_original", failing):
            assert counts()["failed"] == 1
        self._check(row, "IMG.JPG")
        assert counts()["failed"] == 0
        self._check(row, "IMG.JPG")

    def test_another_rows_spelling_protects_a_file(self):
        """Same directory, another group, another spelling."""
        image = _make(jpeg_with_gps(**SMALL), "p.jpg")
        guest = legacy_file(jpeg_with_gps(size=(40, 30)), "g.jpg")
        directory = f"{image.type}/{image.file_hash}"
        move(guest, f"{directory}/g.jpg")
        File.objects.filter(pk=guest.pk).update(original=f"{directory}/G.JPG")
        Image.objects.update(location_stripped_at=None)
        assert counts("--only", "images")["failed"] == 0
        guest.refresh_from_db()
        assert os.path.exists(guest.original.path)


def test_same_file_without_local_paths():
    from django.core.files.storage import Storage

    storage = Storage()  # path() raises NotImplementedError
    assert stripping.same_file(storage, "a/IMG.JPG", "a/IMG.jpg")
    assert not stripping.same_file(storage, "a/IMG.JPG", "a/IMG2.jpg")
