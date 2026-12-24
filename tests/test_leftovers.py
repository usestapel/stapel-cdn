"""Files in the storage that no row accounts for (``cdn_audit_orphans``)."""
import json
import os
import time
from io import StringIO

import pytest
from django.core.management import CommandError, call_command

from stapel_cdn.models import Audio, File, Image
from stapel_cdn.tests.test_collection import MODELS, files_under, media_root, store  # noqa: F401

pytestmark = pytest.mark.django_db
SINCE = ("--claims-since", "2020-01-01T00:00:00Z")
LEFT = "9" * 64


def put(root, name, data=b"12345", days=7):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    when = time.time() - days * 86400
    for p in (path, path.parent, path.parent.parent):
        os.utime(p, (when, when))
    return path


def audit(*args):
    out = StringIO()
    call_command("cdn_audit_orphans", *SINCE, "--json", *args, stdout=out)
    return json.loads(out.getvalue())


@pytest.fixture
def left(media_root):  # noqa: F811
    """Directories of deleted rows in every tree, beside rows with their files."""
    rows = {prefix: store(prefix, file_hash=f"{i:064d}") for i, prefix in enumerate(MODELS)}
    names = [
        f"avatar/{LEFT}/p.jpg", f"avatar/{LEFT}/64.webp", f"protected/avatar/{LEFT}/clean/480w.webp",
        f"video/{LEFT}/poster.webp", f"private/file/{LEFT}/cv.pdf", f"private/audio/{LEFT}/a.m4a",
        f"file/{LEFT}/flat.pdf",
    ]
    for name in names:
        put(media_root, name)
    return rows, names


def test_every_run_counts_them_and_deletes_nothing(left, media_root):  # noqa: F811
    before = files_under(media_root)
    report = audit()
    assert report["rowless"] == 6
    found = report["rowless_report"]
    assert (found["files"], found["bytes"], found["removed"]) == (7, 35, 0)
    assert f"avatar/{LEFT}" in found["shown"]
    audit("--apply", "--created-at-is-upload-time")
    assert files_under(media_root) == before


def test_the_flag_deletes_exactly_them(left, media_root):  # noqa: F811
    rows, names = left
    before = set(files_under(media_root))
    assert audit("--delete-rowless")["rowless_report"]["removed"] == 6
    assert set(files_under(media_root)) == before - set(names)
    assert all(os.path.exists(row.original.path) for row in rows.values())
    assert not os.path.exists(media_root / "avatar" / LEFT)
    assert audit()["rowless"] == 0


def test_a_recent_directory_is_left_alone(left, media_root):  # noqa: F811
    put(media_root, f"avatar/{'8' * 64}/new.jpg", days=0)
    report = audit("--delete-rowless")["rowless_report"]
    assert report["recent"] == 1 and os.path.exists(media_root / "avatar" / ("8" * 64) / "new.jpg")


def test_a_row_served_from_inside_keeps_the_directory(left, media_root):  # noqa: F811
    Audio.objects.update(original=f"avatar/{LEFT}/p.jpg")
    assert audit("--delete-rowless")["rowless_report"]["directories"] == 5
    assert os.path.exists(media_root / "avatar" / LEFT / "p.jpg")


def test_a_row_that_appears_before_the_delete_keeps_the_files(left, media_root, monkeypatch):  # noqa: F811
    from stapel_cdn import leftovers

    real, asked = leftovers._has_row, []

    def late(model, type_, digest, tree):
        found = real(model, type_, digest, tree)
        if (tree, digest) == ("private/file", LEFT) and not asked:
            asked.append(1)
            File.objects.filter(file_hash=f"{2:064d}").update(file_hash=LEFT)
        return found

    monkeypatch.setattr(leftovers, "_has_row", late)
    audit("--delete-rowless")
    assert asked and os.path.exists(media_root / "private" / "file" / LEFT / "cv.pdf")


def test_an_interrupted_deletion_is_finished_or_undone(left, media_root):  # noqa: F811
    aside = f".{LEFT}.rowless"
    os.rename(media_root / "avatar" / LEFT, media_root / "avatar" / aside)
    os.rename(media_root / "video" / LEFT, media_root / "video" / aside)
    Image.objects.update(file_hash=LEFT, original=f"avatar/{LEFT}/p.jpg")
    before = files_under(media_root)
    audit()
    assert files_under(media_root) == before
    audit("--delete-rowless")
    assert os.path.exists(media_root / "avatar" / LEFT / "p.jpg")
    assert not os.path.exists(media_root / "video" / aside)


def test_strays_beside_a_row(left, media_root):  # noqa: F811
    rows, _names = left
    home = os.path.dirname(rows["file"].original.name)
    stray = put(media_root, f"{home}/other name.pdf")
    image_home = os.path.dirname(rows["avatar"].original.name)
    rendition, clean = put(media_root, f"{image_home}/64.webp"), put(media_root, f"{image_home}/clean/480h.webp")
    put(media_root, f"{home}/fresh.pdf", days=0)
    old = time.time() - 7 * 86400
    os.utime(rows["file"].original.path, (old, old))
    report = audit()["rowless_report"]
    assert (report["stray_files"], report["stray_bytes"]) == (1, 5)
    assert stray.exists()
    audit("--delete-rowless")
    assert not stray.exists() and rendition.exists() and clean.exists()
    assert os.path.exists(rows["file"].original.path) and (media_root / home / "fresh.pdf").exists()


def test_a_directory_of_an_unknown_kind_is_only_counted(left, media_root):  # noqa: F811
    put(media_root, f"thumbs/{LEFT}/x.bin")
    report = audit("--delete-rowless")["rowless_report"]
    assert report["foreign"] == 1 and os.path.exists(media_root / "thumbs" / LEFT / "x.bin")


def test_not_from_a_process_without_the_storage(left, media_root, settings, tmp_path):  # noqa: F811
    audit()
    settings.MEDIA_ROOT = str(tmp_path / "elsewhere")
    put(tmp_path / "elsewhere", f"avatar/{LEFT}/p.jpg")
    assert audit()["rowless"] == "unmeasured"
    with pytest.raises(CommandError, match="storage_not_verified"):
        audit("--delete-rowless")
    assert os.path.exists(tmp_path / "elsewhere" / "avatar" / LEFT / "p.jpg")


def test_nor_with_a_database_that_knows_no_file(media_root):  # noqa: F811
    put(media_root, f"avatar/{LEFT}/p.jpg")
    assert audit()["rowless"] == 1
    with pytest.raises(CommandError, match="storage_not_verified"):
        audit("--delete-rowless")


def test_bounds(left):
    report = audit("--limit", "2")["rowless_report"]
    assert (report["directories"], report["stopped"]) == (2, "limit")


def test_the_text_output(left):
    out = StringIO()
    call_command("cdn_audit_orphans", *SINCE, stdout=out)
    lines = out.getvalue().strip().splitlines()
    assert f"no row: avatar/{LEFT}" in lines
    assert "rowless=6 rowless_files=7 rowless_bytes=35" in lines[-1]
