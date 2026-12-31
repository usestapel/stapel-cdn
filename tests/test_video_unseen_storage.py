"""Real processes of one host: one sees every storage, ``far`` has another directory (or
bucket) in the place of the default storage. No process deletes the last whole file."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from .test_video_place import clip, tree  # noqa: F401 - fixtures

pytestmark = pytest.mark.skipif(
    subprocess.run(["which", "ffmpeg"], capture_output=True).returncode != 0, reason="no ffmpeg")
HELD = "the move of video"
MARK = ".stapel-cdn-storage"


class Host:
    def __init__(self, base, kind):
        self.base, self.kind = base, kind
        (base / "far").mkdir()

    def run(self, where, *steps):
        root = str(Path(__file__).resolve().parents[2])
        path = os.pathsep.join(filter(None, [root, os.environ.get("PYTHONPATH")]))
        env = {**os.environ, "PYTHONPATH": path, "BASE": str(self.base), "KIND": self.kind,
               "DEFAULT_AT": str(self.base / where)}
        env.pop("DJANGO_SETTINGS_MODULE", None)
        done = subprocess.run([sys.executable, "-m", "stapel_cdn.tests.unseenprocess", *steps],
                              cwd=str(self.base), env=env, capture_output=True, text=True, timeout=120)
        assert done.returncode == 0, done.stderr[-3000:]
        self.log = done.stderr
        out = json.loads(done.stdout.split("SAID ", 1)[1])
        self.rows = out["rows"]
        return out["said"]

    def files(self, where):
        root = self.base / where
        return [f for f in tree(root) if not f.endswith(("poster.webp", MARK))] if root.exists() else []

    def whole(self):
        """Every row has a whole file on a volume that is served."""
        for name, old, size in self.rows:
            at = [self.base / ("media" if n.startswith("private/") else "near") / n for n in (name, old) if n]
            assert any(p.is_file() and p.stat().st_size == size for p in at), (name, old)
        assert tree(self.base / "far") == []  # neither a file nor a marker

    def held(self):
        assert self.log.count(HELD) == 1, self.log[-2000:]
        assert "default storage: mismatch" in self.log and "cdn_probe_storage" in self.log


@pytest.fixture(params=["directory", "bucket"])
def host(request, tmp_path, clip):  # noqa: F811
    (tmp_path / "clip.mp4").write_bytes(clip)
    found = Host(tmp_path, request.param)
    found.run("near", "migrate", "upload1")
    return found


@pytest.mark.parametrize("said", ["claim", "claim-unproven"])
def test_far_publishes_and_the_other_deletes(host, said):
    assert host.run("far", said, "retry", "retry")[0]["withheld"]
    host.held()  # once, however often it is tried
    host.whole()
    assert all(name.startswith("private/") and not old for name, old, _size in host.rows)
    host.run("near", "retry")
    host.whole()
    assert len(host.files("near")) == 1 and HELD not in host.log


def test_far_deletes_what_the_other_published(host):
    host.run("near", "claim-stopped")
    assert host.rows[0][1].startswith("private/")
    host.run("far", "retry")
    host.held()
    host.whole()
    assert len(host.files("media")) == 1 and host.rows[0][1]
    host.run("near", "retry")
    host.whole()
    assert host.files("media") == [] and len(host.files("near")) == 1 and not host.rows[0][1]


def test_far_releases_and_what_is_public_goes_later(host):
    host.run("near", "claim")
    host.run("far", "release", "retry")
    host.held()
    host.whole()
    assert len(host.files("near")) == 1
    host.run("near", "retry")
    host.whole()
    assert host.files("near") == [] and len(host.files("media")) == 1


def test_far_does_not_forget_a_public_file_it_does_not_see(host):
    host.run("near", "claim", "release-stopped")
    name, old, _size = host.rows[0]
    assert name.startswith("private/") and old.startswith("video/")
    host.run("far", "retry", "collect")
    assert host.rows[0][:2] == [name, old] and len(host.files("near")) == 1
    host.held()
    host.run("near", "retry")
    host.whole()
    assert host.files("near") == [] and host.rows[0][1] is None


def test_an_erasure_waits_for_the_other_and_deletes_there(host):
    host.run("near", "claim-stopped")
    assert host.run("far", "release", "erase")[-1] is None  # no receipt
    host.whole()
    host.run("near", "collect")
    assert host.files("near") == host.files("media") == [] and host.rows == []


def test_a_storage_no_upload_has_marked_waits_for_the_operator(tmp_path, clip):  # noqa: F811
    """The first publication ever, where the trees were not marked by an upload."""
    (tmp_path / "clip.mp4").write_bytes(clip)
    host = Host(tmp_path, "directory")
    host.run("near", "migrate", "upload1")
    (tmp_path / "near" / MARK).unlink()
    import sqlite3

    with sqlite3.connect(tmp_path / "db") as db:
        db.execute("delete from cdn_storage_identity where key = 'default'")
    assert host.run("far", "claim")[0]["withheld"]
    assert "default storage: empty" in host.log and "--all-trees-mounted" in host.log
    host.whole()
    host.run("near", "mark", "retry")
    assert len(host.files("near")) == 1
