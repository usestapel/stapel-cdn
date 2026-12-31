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
DELETE = ("--delete-rowless", "--sole-database")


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
    for i in range(10, 14):
        store(file_hash=f"{i:064d}")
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
    assert audit(*DELETE)["rowless_report"]["removed"] == 6
    assert set(files_under(media_root)) == before - set(names)
    assert all(os.path.exists(row.original.path) for row in rows.values())
    assert not os.path.exists(media_root / "avatar" / LEFT)
    assert audit()["rowless"] == 0


def test_a_recent_directory_is_left_alone(left, media_root):  # noqa: F811
    put(media_root, f"avatar/{'8' * 64}/new.jpg", days=0)
    report = audit(*DELETE)["rowless_report"]
    assert report["recent"] == 1 and os.path.exists(media_root / "avatar" / ("8" * 64) / "new.jpg")


def test_a_row_served_from_inside_keeps_the_directory(left, media_root):  # noqa: F811
    Audio.objects.update(original=f"avatar/{LEFT}/p.jpg")
    assert audit(*DELETE)["rowless_report"]["directories"] == 5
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
    audit(*DELETE)
    assert asked and os.path.exists(media_root / "private" / "file" / LEFT / "cv.pdf")


@pytest.fixture
def public_videos(settings):
    """The rows of ``left`` that prove the public tree is the right one."""
    settings.STAPEL_CDN = {**settings.STAPEL_CDN, "VIDEO_BEFORE_CLAIM": "public"}


def test_an_interrupted_deletion_is_finished_or_undone(public_videos, left, media_root):  # noqa: F811
    aside = f".{LEFT}.rowless"
    os.rename(media_root / "avatar" / LEFT, media_root / "avatar" / aside)
    os.rename(media_root / "video" / LEFT, media_root / "video" / aside)
    Image.objects.update(file_hash=LEFT, original=f"avatar/{LEFT}/p.jpg")
    before = files_under(media_root)
    audit()
    assert files_under(media_root) == before
    audit(*DELETE)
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
    assert report["strays"] == [f"{home}/other name.pdf"]
    audit(*DELETE)
    assert stray.exists() and rendition.exists() and clean.exists()
    assert os.path.exists(rows["file"].original.path) and (media_root / home / "fresh.pdf").exists()


def test_a_directory_of_an_unknown_kind_is_only_counted(left, media_root):  # noqa: F811
    put(media_root, f"thumbs/{LEFT}/x.bin")
    report = audit(*DELETE)["rowless_report"]
    assert report["foreign"] == 1 and os.path.exists(media_root / "thumbs" / LEFT / "x.bin")


def test_not_from_a_process_without_the_storage(left, media_root, settings, tmp_path):  # noqa: F811
    audit()
    settings.MEDIA_ROOT = str(tmp_path / "elsewhere")
    put(tmp_path / "elsewhere", f"avatar/{LEFT}/p.jpg")
    assert audit()["rowless"] == "unmeasured"
    with pytest.raises(CommandError, match="storage_not_verified"):
        audit(*DELETE)
    assert os.path.exists(tmp_path / "elsewhere" / "avatar" / LEFT / "p.jpg")


def test_nor_with_a_database_that_knows_no_file(media_root):  # noqa: F811
    put(media_root, f"avatar/{LEFT}/p.jpg")
    assert audit()["rowless"] == 1
    with pytest.raises(CommandError, match="storage_not_verified"):
        audit(*DELETE)


def test_bounds(left):
    report = audit("--limit", "2")["rowless_report"]
    assert (report["directories"], report["stopped"]) == (2, "limit")


def test_the_text_output(left):
    out = StringIO()
    call_command("cdn_audit_orphans", *SINCE, stdout=out)
    lines = out.getvalue().strip().splitlines()
    assert "dry_run=1" in lines[-1]
    assert f"no row: avatar/{LEFT}" in lines
    assert "rowless=6 rowless_files=7 rowless_bytes=35" in lines[-1]


def test_files_of_the_host_beside_a_row_are_named_and_stay(left, media_root):  # noqa: F811
    rows, _names = left
    home = os.path.dirname(rows["avatar"].original.name)
    names = [f"{home}/{n}" for n in ("300x300.webp", "64.avif", "crop-square.jpg")]
    paths = [put(media_root, name) for name in names]
    out = StringIO()
    call_command("cdn_audit_orphans", *SINCE, *DELETE, stdout=out)
    assert all(p.exists() for p in paths)
    assert [n for n in names if f"not named by a row, never deleted: {n}" in out.getvalue()] == names
    last = out.getvalue().strip().splitlines()[-1]
    assert "removed=6 " in last and "rowless_removed=6" in last and "dry_run=0" in last


class TestAnotherDatabase:
    """The volume carries the marker of a database that is not this one."""

    @pytest.fixture
    def shared(self, media_root):  # noqa: F811
        rows = [store(file_hash=f"{i:064d}") for i in range(5)]
        for name in (".stapel-cdn-storage", "private/.stapel-cdn-storage"):
            label = "media/private" if "/" in name else "media"
            (media_root / name).write_text(f"{'ab' * 16} {label}")
        theirs = put(media_root, f"private/file/{LEFT}/theirs.pdf")
        return rows, theirs

    def test_is_not_adopted_by_itself(self, shared, media_root):  # noqa: F811
        from stapel_cdn import storage_identity as identity
        from stapel_cdn.models import StorageIdentity

        assert set(identity.states().values()) == {"unadopted", "empty"}
        assert not StorageIdentity.objects.exists()
        with pytest.raises(CommandError, match="storage_not_verified"):
            audit(*DELETE)
        assert shared[1].exists()

    def test_an_adopted_marker_does_not_arm_the_deletion(self, shared, media_root):  # noqa: F811
        call_command("cdn_probe_storage", "--adopt", stdout=StringIO())
        assert "ab" * 16 in (media_root / ".stapel-cdn-storage").read_text()
        with pytest.raises(CommandError, match="--sole-database"):
            audit("--delete-rowless")
        assert shared[1].exists()
        assert audit(*DELETE)["rowless_report"]["removed"] == 1
        assert not shared[1].exists()

    def test_a_row_is_deleted_after_the_adoption(self, shared, media_root):  # noqa: F811
        from stapel_cdn.collection import collect_released
        from stapel_cdn.tests.test_collection import released

        row = released(file_hash="8" * 64)
        assert collect_released()["deferred"] == 1 and os.path.exists(row.original.path)
        call_command("cdn_probe_storage", "--adopt", stdout=StringIO())
        assert collect_released()["objects_removed"] == 1 and not os.path.exists(row.original.path)


def test_not_when_most_directories_have_no_row(media_root):  # noqa: F811
    """As in a database that was restored from an older backup."""
    store(file_hash="1" * 64)
    for i in range(2, 4):
        put(media_root, f"private/file/{str(i) * 64}/x.pdf")
    before = files_under(media_root)
    with pytest.raises(CommandError, match="2 directories have no row and 1 have one.*--allow-majority"):
        audit(*DELETE)
    with pytest.raises(CommandError, match="--allow-majority"):
        audit(*DELETE, "--limit", "1")
    assert files_under(media_root) == before
    out = StringIO()
    call_command("cdn_audit_orphans", *SINCE, stdout=out)
    assert "may be older than the volume" in out.getvalue()
    assert audit(*DELETE, "--allow-majority")["rowless_report"]["removed"] == 2


def test_nothing_is_deleted_before_everything_is_counted(left, media_root, monkeypatch):  # noqa: F811
    before = files_under(media_root)
    report = audit(*DELETE, "--time-budget", "0.000001")["rowless_report"]
    assert report["stopped"] == "time budget" and files_under(media_root) == before


def test_the_database_that_made_the_marker_has_to_state_it_too(left, media_root):  # noqa: F811
    from stapel_cdn import storage_identity as identity

    before = files_under(media_root)
    audit()
    assert "verified" in identity.states().values()
    with pytest.raises(CommandError, match="a clone of this one included.*--sole-database"):
        audit("--delete-rowless")
    with pytest.raises(CommandError, match="--sole-database"):
        audit("--delete-rowless", "--allow-majority")
    assert files_under(media_root) == before
