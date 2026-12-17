"""libvips in a parent that forks (Celery prefork, gunicorn --preload).

0.34.0's boot check W018 decoded a HEIC in-process. Celery runs the system
checks in the prefork parent right before it forks the pool, so the children
inherited libvips' idle worker-thread bookkeeping without the threads, and the
first ``generate_thumbnails`` hung forever. Whether a child hangs depends on
libvips' concurrency and the idle threads inherited; ``VIPS_CONCURRENCY=2``
(a 2-CPU host) makes it hang every time, so the probe runs with it.

Linux only: the thread census reads ``/proc``. The boot-check case needs a
libvips that decodes HEVC (``libheif-plugin-libde265``); CI installs it and
sets ``STAPEL_TEST_REQUIRE_HEVC=1``, which turns that skip into a failure.
"""
import json
import os
import subprocess
import sys

import pytest

pytestmark = [
    pytest.mark.skipif(not os.path.isdir("/proc/self/task"), reason="needs /proc (Linux)"),
]

CHILD_BUDGET_S = 10


def _probe(mode: str, timeout: float) -> dict:
    env = {**os.environ, "VIPS_CONCURRENCY": "2"}
    done = subprocess.run(
        [sys.executable, "-m", "stapel_cdn.tests.forkprobe", mode, str(CHILD_BUDGET_S)],
        capture_output=True, timeout=timeout, env=env,
    )
    assert done.returncode == 0, done.stderr.decode()[-2000:]
    return json.loads(done.stdout.decode().strip().splitlines()[-1]), done.stderr.decode()


def test_boot_checks_leave_no_libvips_threads_and_a_forked_child_works():
    from stapel_cdn import geostrip

    if not geostrip.heic_decodes():
        if os.environ.get("STAPEL_TEST_REQUIRE_HEVC"):
            pytest.fail("STAPEL_TEST_REQUIRE_HEVC is set but this libvips cannot decode HEVC")
        pytest.skip("this libvips cannot decode HEVC HEIC; nothing to reproduce")
    result, _ = _probe("checks", timeout=60)
    assert result == {"threads_at_boot": 0, "child": "ok"}


def test_host_libvips_use_before_fork_is_waited_out_and_logged():
    result, stderr = _probe("host-use", timeout=90)
    assert result["threads_at_boot"] > 0
    assert result["child"] == "ok"
    assert "live libvips worker thread(s)" in stderr


def test_a_child_that_inherited_live_threads_refuses_instead_of_hanging(monkeypatch):
    from stapel_cdn import forksafety

    monkeypatch.setattr(forksafety, "_pending_inherit", 3)
    forksafety._after_in_child()
    try:
        with pytest.raises(forksafety.LibvipsUnusableAfterFork):
            forksafety.ensure_usable()
    finally:
        monkeypatch.setattr(forksafety, "_pending_inherit", 0)
        forksafety._after_in_child()
    forksafety.ensure_usable()


def test_hook_is_installed_by_the_app():
    from stapel_cdn import forksafety

    assert forksafety._installed
