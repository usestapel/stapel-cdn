"""Every in-process libvips call passes the after-fork guard.

A process forked while its parent held live libvips threads hangs forever on
its first threaded libvips call (``forksafety``). The guard that refuses
instead (``forksafety.ensure_usable``) only helps where it runs, so there is
one entry: ``decoders.vips()`` / ``decoders.guarded_pyvips``. This file
enumerates the package's source and fails when any module other than that
entry (and the sanitiser child, a fresh interpreter) imports pyvips, then
walks each in-process call site with the guard tripped and requires a refusal.

Runs everywhere: no ``/proc`` needed (``tests/test_fork_safety.py`` is the
Linux end-to-end proof).
"""
import ast
import io
import pathlib
import re
from unittest.mock import patch

import pytest
from django.core.files.base import ContentFile
from PIL import Image as PILImage

from stapel_cdn import decoders, forksafety

PACKAGE = pathlib.Path(__file__).resolve().parent.parent

#: Modules allowed to import pyvips, and why.
ALLOWED = {
    "decoders.py": "the guarded entry point itself (_pyvips)",
    "_sanitize_worker.py": "the sanitiser child: a fresh interpreter, never forked from a pool parent",
}
#: Functions in decoders.py that may call the raw accessor. None of them runs
#: a pipeline: ``available`` imports, ``loadable_extensions`` only looks up
#: operation names.
RAW_ACCESSOR_CALLERS = {"vips", "available", "loadable_extensions"}


def _sources():
    for path in sorted(PACKAGE.rglob("*.py")):
        rel = path.relative_to(PACKAGE)
        if rel.parts[0] in ("tests", "migrations", "build", "dist", "conftest.py") or "egg-info" in rel.parts[0]:
            continue
        yield rel.as_posix(), path.read_text()


def _pyvips_imports(source: str) -> list[int]:
    lines = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import) and any(a.name.split(".")[0] == "pyvips" for a in node.names):
            lines.append(node.lineno)
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "pyvips":
            lines.append(node.lineno)
        elif isinstance(node, ast.Constant) and node.value == "pyvips":
            # importlib.import_module("pyvips"), __import__("pyvips")
            lines.append(node.lineno)
    return lines


def test_the_scanner_sees_every_import_form():
    for source in (
        "import pyvips\n",
        "import pyvips as v\n",
        "from pyvips import Image\n",
        "def f():\n    import pyvips\n",
        "import importlib\nv = importlib.import_module('pyvips')\n",
    ):
        assert _pyvips_imports(source), source
    assert not _pyvips_imports("from .decoders import guarded_pyvips as pyvips\n")


def test_only_the_guarded_entry_imports_pyvips():
    offenders = {}
    seen = set()
    for rel, source in _sources():
        seen.add(rel)
        lines = _pyvips_imports(source)
        if lines and rel not in ALLOWED:
            offenders[rel] = lines
    assert {"services.py", "watermarks.py", "metadata.py", "tasks.py", "models.py", "fetch.py"} <= seen
    assert not offenders, (
        f"pyvips imported outside the guarded entry: {offenders}. Use "
        "decoders.vips() or decoders.guarded_pyvips so a forked child refuses "
        "instead of hanging (forksafety)."
    )


def test_the_raw_accessor_has_only_pipeline_free_callers():
    tree = ast.parse((PACKAGE / "decoders.py").read_text())
    callers = set()
    for func in ast.walk(tree):
        if isinstance(func, ast.FunctionDef):
            for node in ast.walk(func):
                if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "_pyvips":
                    callers.add(func.name)
    assert callers == RAW_ACCESSOR_CALLERS
    for rel, source in _sources():
        if rel != "decoders.py":
            assert not re.search(r"(?<![\w])_pyvips\(", source), rel


# --------------------------------------------- each call site, guard tripped


@pytest.fixture
def forked_with_live_threads(monkeypatch):
    pytest.importorskip("pyvips")
    monkeypatch.setattr(forksafety, "_inherited_threads", 3)


def _png(size=(32, 24)) -> bytes:
    buf = io.BytesIO()
    PILImage.new("RGB", size, (200, 10, 10)).save(buf, "PNG")
    return buf.getvalue()


def test_the_entry_points_refuse(forked_with_live_threads):
    with pytest.raises(forksafety.LibvipsUnusableAfterFork):
        decoders.vips()
    with pytest.raises(forksafety.LibvipsUnusableAfterFork):
        decoders.guarded_pyvips.Image  # noqa: B018


def test_decode_dimensions_refuses(forked_with_live_threads):
    with pytest.raises(forksafety.LibvipsUnusableAfterFork):
        decoders.decode_dimensions(ContentFile(_png(), name="a.png"), ".png")


def test_import_from_url_decode_is_unavailable_not_a_bad_image(forked_with_live_threads):
    from stapel_cdn.fetch import ImageImportError, detect_image_extension

    with pytest.raises(ImageImportError) as err:
        detect_image_extension(_png())
    assert err.value.code == "image_decoder_unavailable"


def test_preview_encode_refuses(forked_with_live_threads):
    from stapel_cdn.metadata import encode_preview

    with pytest.raises(forksafety.LibvipsUnusableAfterFork):
        encode_preview(raw=_png())


def test_video_poster_refuses(forked_with_live_threads):
    from types import SimpleNamespace

    from stapel_cdn.services import VideoProcessingService

    video = SimpleNamespace(file_hash="ab" * 32, preview_b64="", has_poster=False)
    with pytest.raises(forksafety.LibvipsUnusableAfterFork):
        VideoProcessingService._write_poster(video, _png())


def test_variant_pipelines_refuse(forked_with_live_threads):
    from types import SimpleNamespace

    from stapel_cdn import services, watermarks
    from stapel_cdn.services import ImageProcessingService

    assert services.pyvips is decoders.guarded_pyvips
    assert watermarks.pyvips is decoders.guarded_pyvips
    image = SimpleNamespace(file_hash="ab" * 32, original=SimpleNamespace(path="/nonexistent.jpg"))
    for pipeline in (ImageProcessingService.generate_thumbnails_only, ImageProcessingService.generate_previews_only):
        with pytest.raises(forksafety.LibvipsUnusableAfterFork):
            pipeline(image)


@pytest.mark.django_db
def test_header_read_in_process_image_async_fails_the_task(forked_with_live_threads):
    from stapel_cdn import tasks
    from stapel_cdn.models import Image

    image = Image.objects.create(
        file_hash="cd" * 32, original_filename="p.jpg", file_extension=".jpg",
        original_width=1, original_height=1, original_size=10,
    )
    with patch.object(tasks.generate_thumbnails, "apply_async") as queued, \
            pytest.raises(forksafety.LibvipsUnusableAfterFork):
        tasks.process_image_async(image.id)
    queued.assert_not_called()


@pytest.mark.django_db
def test_image_save_refuses_instead_of_storing_a_placeholder(forked_with_live_threads, settings, tmp_path):
    from django.core.files.uploadedfile import SimpleUploadedFile

    from stapel_cdn.models import Image

    settings.MEDIA_ROOT = str(tmp_path)
    settings.STAPEL_CDN = {**getattr(settings, "STAPEL_CDN", {}), "STRIP_LOCATION_METADATA": False}
    data = _png()
    with patch("stapel_cdn.tasks.process_image_async"), \
            pytest.raises(forksafety.LibvipsUnusableAfterFork):
        Image.objects.create(
            file_hash="ef" * 32, original=SimpleUploadedFile("p.png", data),
            original_filename="p.png", file_extension=".png", type="avatar",
        )
    assert not Image.objects.exists()


@pytest.mark.django_db
def test_upload_answers_503(forked_with_live_threads, settings, tmp_path):
    from django.core.files.uploadedfile import SimpleUploadedFile
    from rest_framework.test import APIClient
    from stapel_core.django.users.models import User

    settings.MEDIA_ROOT = str(tmp_path)
    user = User.objects.create(username="forked", email="forked@example.com")
    client = APIClient()
    client.force_authenticate(user)
    response = client.post(
        "/cdn/api/v1/upload/avatar/",
        {"file": SimpleUploadedFile("p.png", _png(), content_type="image/png")},
        format="multipart",
    )
    assert response.status_code == 503, response.content
    assert b"image_decoder_unavailable" in response.content


# ------------------------------------------------------- operator messages


def test_install_warns_once_when_proc_is_unreadable_on_linux(monkeypatch, caplog):
    import logging

    monkeypatch.setattr(forksafety, "_installed", False)
    monkeypatch.setattr(forksafety.sys, "platform", "linux")
    monkeypatch.setattr(forksafety, "libvips_threads", lambda: None)
    registered = []
    monkeypatch.setattr(forksafety.os, "register_at_fork", lambda **hooks: registered.append(hooks), raising=False)
    with caplog.at_level(logging.WARNING, logger="stapel_cdn.forksafety"):
        forksafety.install()
        forksafety.install()
    warnings = [r for r in caplog.records if r.name == "stapel_cdn.forksafety"]
    assert len(warnings) == 1 and "cannot read /proc/self/task" in warnings[0].getMessage()
    assert len(registered) == 1


def test_install_is_quiet_where_there_is_no_proc_by_design(monkeypatch, caplog):
    monkeypatch.setattr(forksafety, "_installed", False)
    monkeypatch.setattr(forksafety.sys, "platform", "darwin")
    monkeypatch.setattr(forksafety, "libvips_threads", lambda: None)
    monkeypatch.setattr(forksafety.os, "register_at_fork", lambda **hooks: None, raising=False)
    forksafety.install()
    assert not [r for r in caplog.records if r.name == "stapel_cdn.forksafety"]


def test_the_verified_versions_are_stated():
    assert forksafety.VERIFIED_LIBVIPS
    assert all(v in (forksafety.__doc__ or "") for v in forksafety.VERIFIED_LIBVIPS)


@pytest.mark.django_db(transaction=True)
def test_a_failed_enqueue_names_commands_that_exist(settings, tmp_path, caplog):
    import logging

    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.core.management import get_commands

    from stapel_cdn import tasks
    from stapel_cdn.models import Image

    settings.MEDIA_ROOT = str(tmp_path)
    with patch.object(tasks.process_image_async, "delay", side_effect=RuntimeError("broker down")), \
            caplog.at_level(logging.ERROR, logger="stapel_cdn.models"):
        image = Image.objects.create(
            file_hash="aa" * 32, original=SimpleUploadedFile("p.png", _png()),
            original_filename="p.png", file_extension=".png", type="avatar",
        )
    (line,) = [r.getMessage() for r in caplog.records if "Could not enqueue" in r.getMessage()]
    named = set(re.findall(r"manage\.py (\w+)", line))
    assert named == {"regenerate_media"} and f"--ids {image.id}" in line
    assert named <= set(get_commands())
    assert "retry_unprocessed" in line and hasattr(tasks, "retry_unprocessed")
