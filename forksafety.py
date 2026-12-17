"""libvips and ``fork()``: never hand a child a thread pool without its threads.

A libvips operation that runs a pipeline starts "libvips worker" threads and
keeps the idle ones for about 15 s. A process that forks inside that window
(a Celery prefork parent starting its pool, ``gunicorn --preload`` starting
workers) gives each child libvips' bookkeeping for threads that do not exist
there; the child's first threaded libvips call can then wait forever on a
futex. Whether it does depends on the CPU count (libvips concurrency) and on
how many idle threads were inherited; on a 2-CPU host it always does.

This library never runs libvips in such a parent (capability probes run in
the sanitiser child, see ``geostrip.sanitizer_capabilities``). For a host that
does, :func:`install` registers an ``os.register_at_fork`` hook that, in the
parent, logs an ERROR and holds the fork until libvips has retired its idle
threads (bounded by :data:`FORK_WAIT_S`). If they are still alive at the
deadline the child is marked, and :func:`ensure_usable` refuses libvips work
there instead of hanging. Detection reads ``/proc/self/task`` (Linux); other
platforms have no ``/proc`` and the hook does nothing there. On Linux an
unreadable ``/proc`` (a hardened container) is reported once, at
:func:`install`, with a WARNING: the hook cannot protect that process.

Detection relies on libvips naming its pool threads ``libvips worker``
(``comm`` is ``libvips worker``, truncated to 15 bytes by the kernel).
Verified on libvips 8.14 (Debian bookworm), 8.16 (Debian trixie) and 8.18
(the CI runner's Ubuntu package); see :data:`VERIFIED_LIBVIPS`.

A process that legitimately runs libvips and also forks (``os.fork``, a
``multiprocessing`` pool with the ``fork`` start method) pays for it: each
fork within ~15 s of its last libvips call waits up to :data:`FORK_WAIT_S`.
Use the ``spawn`` or ``forkserver`` start method there.
"""
from __future__ import annotations

import logging
import os
import sys
import time

logger = logging.getLogger(__name__)

#: libvips names its pool threads "libvips worker" (comm, 15 chars max).
THREAD_PREFIX = "libvips"
#: libvips releases whose pool-thread name this module was checked against.
VERIFIED_LIBVIPS = ("8.14", "8.16", "8.18")
#: Upper bound on how long a fork waits for idle libvips threads to retire.
#: libvips 8.15-8.17 retire them about 15 s after the last operation.
FORK_WAIT_S = 30.0
_POLL_S = 0.05
_TASKS = "/proc/self/task"

_installed = False
_inherited_threads = 0
_pending_inherit = 0


class LibvipsUnusableAfterFork(RuntimeError):
    """This process was forked while its parent held live libvips threads."""


def libvips_threads() -> int | None:
    """Live libvips pool threads in this process; ``None`` without ``/proc``."""
    try:
        tids = os.listdir(_TASKS)
    except OSError:
        return None
    count = 0
    for tid in tids:
        try:
            with open(f"{_TASKS}/{tid}/comm", "rb") as fh:
                if fh.read().startswith(THREAD_PREFIX.encode()):
                    count += 1
        except OSError:
            continue  # the thread exited while we looked
    return count


def _before_fork() -> None:
    global _pending_inherit
    _pending_inherit = 0
    live = libvips_threads()
    if not live:
        return
    logger.error(
        "pid %d is forking with %d live libvips worker thread(s): libvips ran in "
        "this process shortly before the fork. A child forked now can hang "
        "forever on its first libvips call, so the fork waits up to %.0fs for "
        "libvips to retire them. In a pool parent (Celery prefork, gunicorn "
        "--preload) look for libvips use at import or in AppConfig.ready; a "
        "process that both runs libvips and forks should use the spawn or "
        "forkserver start method.",
        os.getpid(), live, FORK_WAIT_S,
    )
    started = time.monotonic()
    deadline = started + FORK_WAIT_S
    while live and time.monotonic() < deadline:
        time.sleep(_POLL_S)
        live = libvips_threads()
    if live:
        _pending_inherit = live
        logger.critical(
            "pid %d forks with %d libvips worker thread(s) still alive after "
            "%.0fs; libvips work in the child is refused "
            "(LibvipsUnusableAfterFork) instead of hanging.",
            os.getpid(), live, FORK_WAIT_S,
        )
    else:
        logger.error(
            "libvips threads retired after %.1fs; forking pid %d now.",
            time.monotonic() - started, os.getpid(),
        )


def _after_in_child() -> None:
    global _inherited_threads
    _inherited_threads = _pending_inherit


def _after_in_parent() -> None:
    global _pending_inherit
    _pending_inherit = 0


def install() -> None:
    """Register the fork hooks once per process (idempotent).

    On Linux, an unreadable ``/proc/self/task`` makes the hook blind; that is
    logged once here at WARNING rather than discovered as a hung worker.
    """
    global _installed
    if _installed or not hasattr(os, "register_at_fork"):
        return
    if sys.platform.startswith("linux") and libvips_threads() is None:
        logger.warning(
            "stapel_cdn.forksafety cannot read %s: a fork with live libvips "
            "threads in this process will not be detected, and a forked child "
            "can hang on its first libvips call. Mount /proc readable, or keep "
            "libvips out of processes that fork.",
            _TASKS,
        )
    os.register_at_fork(
        before=_before_fork,
        after_in_child=_after_in_child,
        after_in_parent=_after_in_parent,
    )
    _installed = True


def ensure_usable() -> None:
    """Raise :class:`LibvipsUnusableAfterFork` in a child that inherited live
    libvips threads; a no-op everywhere else."""
    if _inherited_threads:
        raise LibvipsUnusableAfterFork(
            f"this process (pid {os.getpid()}) was forked while its parent held "
            f"{_inherited_threads} live libvips worker thread(s); libvips calls "
            "here can hang forever. Keep libvips out of the parent before it "
            "forks (or fork with spawn/forkserver) and restart the workers."
        )
