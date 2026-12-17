"""Boot like a Celery prefork parent, fork, and make variants in the child.

Run by ``test_fork_safety`` in a fresh interpreter (the pytest process has run
libvips already). Mirrors the order Celery's Django fixup uses: ``django.setup()``,
``run_checks()`` in the parent, then the pool is forked and a child takes the
first image task.

    python -m stapel_cdn.tests.forkprobe <checks|host-use> <child-timeout-s>

``host-use`` additionally runs a libvips pipeline in the parent after the
checks, as a host's own early libvips use would. Prints one JSON line:
``{"threads_at_boot": n, "child": "ok" | "hung" | "refused" | "error:<code>"}``.
"""
import json
import os
import signal
import sys

from django.conf import settings

settings.configure(
    SECRET_KEY="fork-probe",
    INSTALLED_APPS=[
        "django.contrib.contenttypes",
        "django.contrib.auth",
        "stapel_core.django.users",
        "rest_framework",
        "stapel_cdn",
    ],
    AUTH_USER_MODEL="users.User",
    DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
    STAPEL_BUS_BACKEND="stapel_core.bus.backends.memory.MemoryBus",
    MEDIA_ROOT="/tmp/stapel_cdn_forkprobe",
    # The shipped defaults (STRIP_LOCATION_METADATA on, .heic allowed): the
    # configuration whose boot checks decoded HEIC in the parent in 0.34.0.
    STAPEL_CDN={},
)

import django  # noqa: E402

django.setup()

from django.core.checks import run_checks  # noqa: E402

import pyvips  # noqa: E402



def libvips_threads():
    """Counted here, not via stapel_cdn.forksafety, so the probe runs on 0.34.0 too."""
    count = 0
    for tid in os.listdir("/proc/self/task"):
        try:
            with open(f"/proc/self/task/{tid}/comm", "rb") as fh:
                count += fh.read().startswith(b"libvips")
        except OSError:
            continue
    return count


def ensure_usable():
    try:
        from stapel_cdn.forksafety import ensure_usable as check
    except ImportError:  # 0.34.0: no guard
        return
    check()


mode, budget = sys.argv[1], int(sys.argv[2])
run_checks()
if mode == "host-use":
    pyvips.Image.black(640, 480).write_to_buffer(".jpg")
threads_at_boot = libvips_threads()

REFUSED = 7
pid = os.fork()
if pid == 0:
    signal.alarm(budget)
    try:
        ensure_usable()
    except RuntimeError:  # forksafety.LibvipsUnusableAfterFork
        os._exit(REFUSED)
    source = pyvips.Image.black(640, 480).write_to_buffer(".jpg")
    pyvips.Image.thumbnail_buffer(source, 256).webpsave_buffer()
    os._exit(0)
_, status = os.waitpid(pid, 0)
if os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGALRM:
    child = "hung"
elif os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0:
    child = "ok"
elif os.WIFEXITED(status) and os.WEXITSTATUS(status) == REFUSED:
    child = "refused"
else:
    child = f"error:{status}"
print(json.dumps({"threads_at_boot": threads_at_boot, "child": child}), flush=True)
