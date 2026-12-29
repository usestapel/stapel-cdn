"""The erasure of one content for everybody (subject ``file``) is reached by its
own request and by nothing else in this library, and it is logged."""
import ast
import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone
from stapel_core.comm.registry import function_registry

import stapel_cdn
from stapel_cdn import erasure
from stapel_cdn.collection import collect_released
from stapel_cdn.models import File
from stapel_cdn.services import apply_ref_sync, sweep_unclaimed
from stapel_cdn.tests.test_collection import HASH, media_root, store, user  # noqa: F401
from stapel_cdn.tests.test_erasure import deliver
from stapel_cdn.tests.test_marks import commit, receipts  # noqa: F401

pytestmark = pytest.mark.django_db

REF = f"file/{HASH}"


def ask(subject_type, key, **more):
    deliver(MagicMock(event_id="evt", event_type="gdpr.erasure.requested", payload={
        "request_id": 1, "correlation_id": "corr-1", "subject_type": subject_type,
        "subject_key": str(key), **more,
    }))


@pytest.fixture
def never():
    with patch.object(erasure, "erase_file", side_effect=AssertionError("reached")) as spy:
        yield
    assert not spy.called


@pytest.mark.parametrize("subject_type", ["account", "recording", "workspace"])
@pytest.mark.parametrize("key", ["own", REF, f"file:{REF}", "file"])
def test_not_by_another_erasure(subject_type, key, commit, receipts, never):  # noqa: F811
    """Not with the ref of a file as the key either."""
    owner, other = user("a"), user("b")
    store(owner=owner, name="a.pdf")
    theirs = store(owner=other, name="b.pdf")
    entity = "7" if key == "own" else key
    if subject_type != "account" and "/" not in entity:
        apply_ref_sync("rec", subject_type, entity, [], [REF], owner.pk)
    commit(ask, subject_type, owner.pk if key == "own" and subject_type == "account" else entity)
    theirs.refresh_from_db()
    assert theirs.original.storage.exists(theirs.original.name)


def test_not_by_claims_releases_and_jobs(commit, never):  # noqa: F811
    store(owner=user("a"))
    for kind in ("file", "recording"):
        apply_ref_sync("other", kind, REF, [], [REF], user("a").pk)
        apply_ref_sync("other", kind, REF, [REF], [])
    later = timezone.now() + timezone.timedelta(days=4000)
    commit(collect_released, now=later)
    commit(sweep_unclaimed, now=later)
    assert not File.objects.exists()


def test_no_function_of_this_library_deletes():
    """What another library can call here reads, imports or claims."""
    ours = {name for name in function_registry._providers if name.startswith("cdn.")}
    assert ours and not [n for n in ours if any(word in n for word in ("eras", "delet", "purge", "remove"))]


def test_one_way_in():
    """``erase_file`` is called by ``erase`` alone, and nothing here calls
    ``erase`` with a ``file``: only core's subscriber of the request does."""
    root = Path(stapel_cdn.__file__).parent
    found = []
    for path in root.rglob("*.py"):
        if path.relative_to(root).parts[0] in ("tests", "migrations"):
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.FunctionDef):
                found += [
                    (path.name, node.name, called)
                    for call in ast.walk(node) if isinstance(call, ast.Call)
                    for called in [getattr(call.func, "id", getattr(call.func, "attr", ""))]
                    if called in ("erase", "erase_file")
                ]
    assert found == [("erasure.py", "erase", "erase_file")]


def test_who_ordered_it_and_how_many_went_is_logged(commit, receipts, caplog):  # noqa: F811
    caplog.set_level(logging.INFO, logger="stapel_cdn")
    for name in "abc":
        store(owner=user(name), name=f"{name}.pdf")
    apply_ref_sync("shop", "item", "1", [], [REF])
    commit(ask, "file", REF, requested_by="staff-42", origin="admin")
    assert not File.objects.exists() and len(receipts()) == 1
    (line,) = [r for r in caplog.records if "ordered by" in r.getMessage()]
    assert line.levelno == logging.WARNING
    said = line.getMessage()
    assert REF in said and "'staff-42'" in said and "'admin'" in said and "'corr-1'" in said
    assert "3 upload(s) deleted, 0 left" in said

    caplog.clear()
    commit(ask, "file", REF)  # by nobody it names, and nothing is there
    (line,) = [r.getMessage() for r in caplog.records if "ordered by" in r.getMessage()]
    assert "'unknown'" in line and "0 upload(s) deleted, 0 left" in line
