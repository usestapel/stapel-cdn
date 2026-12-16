"""pytest plugin (entry point ``pytest11``): the session finalizer behind
``stapel_cdn.testing.assert_every_claim_proven``.

Importing this module touches neither Django nor the models.

Ini option ``cdn_claim_proof`` (or env ``STAPEL_CDN_CLAIM_PROOF``):

* ``auto`` (default) — enforced when at least one test of the session used
  ``sweep_survival``: then every claim model under the project root must have
  been proven, or the run turns red and names the models.
* ``require`` — enforced always; a library with claim models and no proof
  at all fails. Set it in a holder library's ``pyproject.toml``.
* ``off`` — never.

A session that failed already, or that selected a subset (``-k``, ``-m``,
deselected tests, a file or ``::node`` on the command line), is never judged:
a partial run cannot prove "every".
"""
from __future__ import annotations

import os

_DESELECTED = {"n": 0}


def pytest_addoption(parser):
    parser.addini(
        "cdn_claim_proof",
        "Fail the session when a claim model was never proven by a "
        "sweep-survival test: auto | require | off",
        default="auto",
    )


def pytest_deselected(items):
    _DESELECTED["n"] += len(items)


def _mode(config) -> str:
    return (os.environ.get("STAPEL_CDN_CLAIM_PROOF") or config.getini("cdn_claim_proof") or "auto").strip().lower()


def _partial_args(config) -> bool:
    from pathlib import Path

    for arg in getattr(config, "args", None) or ():
        path = str(arg).split("::", 1)
        if len(path) > 1 or (Path(config.invocation_params.dir, path[0]).is_file()):
            return True
    return False


def pytest_sessionfinish(session, exitstatus):
    import pytest

    config = session.config
    mode = _mode(config)
    if mode == "off" or int(exitstatus) != 0:
        return
    if config.getoption("keyword", default="") or config.getoption("markexpr", default="") or _DESELECTED["n"] or _partial_args(config):
        return
    try:
        from django.apps import apps
        from django.conf import settings

        if not settings.configured or not apps.ready:
            return
        from stapel_cdn import testing
    except Exception:
        return
    if mode == "auto" and not testing.harness_used():
        return
    missing = testing.unproven_models(root=config.rootpath)
    if not missing:
        return
    reporter = config.pluginmanager.get_plugin("terminalreporter")
    message = (
        "stapel-cdn: claim model(s) never proven by a sweep-survival test: "
        + ", ".join(missing)
    )
    if reporter is not None:
        reporter.write_line(message, red=True)
    session.exitstatus = pytest.ExitCode.TESTS_FAILED
