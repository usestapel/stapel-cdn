"""When a stored file goes: every combination of who uploaded it, what was
claimed and in whose name, and what happened then.

What is expected comes from :class:`Rule`, which knows people, uploads and claims
and nothing of the library: a row goes on a ground that is its own uploader's, a
claim without a proven owner holds every row and is never a ground, the bytes go
with the last row, and a closed account leaves nothing that names it.

``STAPEL_CDN_GRID=<directory>`` writes every outcome there, one JSON file each.
"""
import inspect
import itertools
import json
import os
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from rest_framework.test import APIClient

from stapel_cdn.collection import collect_released
from stapel_cdn.erasure import erase
from stapel_cdn.models import File
from stapel_cdn.services import apply_ref_sync, describe_refs, sweep_unclaimed
from stapel_cdn.tests.test_collection import files_under, media_root, user  # noqa: F401

pytestmark = pytest.mark.django_db

BYTES = b"%PDF-1.4 the same bytes for everybody"
ENTITY, SECOND = ("host", "recording", "1"), ("listings", "listing", "1")

#: Who uploads the bytes: "late" is after the claim was made.
UPLOADS = {"A, B": "AB", "A, claim, B": "A|B", "A only": "A"}
SCOPES = ("owner", "global")
HOLDERS = ("A", "B")
#: Of the holder's entity. "+ none": a second library claims too, without an owner.
CLAIMS = ("declared", "unproven", "none", "declared + none")
THEN = (
    ("wait",),
    ("close A",), ("close B",),
    ("wait", "close A"), ("wait", "close B"),
    ("close A", "close B"), ("close B", "close A"),
    ("erase",), ("erase", "wait"), ("erase", "close A"), ("erase", "close B"),
    ("release", "wait"),
    ("release", "wait", "close A"), ("release", "wait", "close B"),
    ("release", "close A"), ("release", "close B"),
    ("close A", "release"), ("close A", "erase"), ("close A", "wait"),
    ("close B", "release"), ("close B", "wait"),
    ("release", "release second", "wait"), ("release second", "release", "wait"),
    ("close A", "release", "release second"),
    ("take down",),
)
CASES = [
    case for case in itertools.product(UPLOADS, SCOPES, HOLDERS, CLAIMS, THEN)
    if "release second" not in case[4] or case[3] == "declared + none"
]


class Rule:
    """What has to happen, by the rule alone."""

    def __init__(self):
        self.rows = {}  # uploader -> "theirs" | "nameless"
        self.claims = {}  # claim -> its proven owner, or None
        self.used = set()  # uploaders whose row a claim was ever on
        self.let_go = {}  # uploader -> whether the last claim to go was their own
        self.not_deleted = 0

    def upload(self, who):
        self.rows[who] = "theirs"
        if None in self.claims.values():
            self.used.add(who)

    def claim(self, name, owner):
        proven = owner if owner in self.rows else None
        self.claims[name] = proven
        self.used |= {proven} if proven else set(self.rows)

    def _held(self, who=None):
        return any(owner is None or owner == who for owner in self.claims.values())

    def _end(self, name):
        owner = self.claims.pop(name, "gone")
        for who in list(self.rows) if owner is None else [owner]:
            if who in self.rows and not self._held(who):
                self.let_go[who] = owner is not None
                if self.rows[who] == "nameless":
                    del self.rows[who]
        return owner

    def release(self, name):
        self._end(name)

    def erase(self, name):
        owner = self._end(name)
        if owner in self.rows and not self._held(owner):
            del self.rows[owner]

    def wait(self):
        for who in list(self.rows):
            if not self._held(who) and (who not in self.used or self.let_go.get(who)):
                del self.rows[who]

    def close(self, who):
        self.not_deleted = 0
        if who not in self.rows:
            return
        for name in [n for n, owner in self.claims.items() if owner == who]:
            del self.claims[name]
        if self._held() and len(self.rows) == 1:
            self.rows[who] = "nameless"
            self.not_deleted = 1
        else:
            del self.rows[who]

    def take_down(self):
        self.rows.clear()


class World:
    """The same moves on the library."""

    def __init__(self, commit):
        self.commit = commit
        self.people = {name: user(name) for name in "ABC"}
        self.uploaded = {}
        self.ref = self.answer = None

    def upload(self, who):
        client = APIClient()
        client.force_authenticate(self.people[who])
        sent = SimpleUploadedFile(f"{who}-private-name.pdf", BYTES, "application/pdf")
        response = self.commit(client.post, "/cdn/api/v1/upload/file/", {"file": sent})
        assert response.status_code in (200, 201), response.content
        self.ref = f"file/{File.objects.values_list('file_hash', flat=True).first()}"
        mine = File.objects.filter(uploaded_by=self.people[who]).first()
        self.uploaded[who] = mine and mine.pk

    def claim(self, name, owner):
        known = "owner_id" in inspect.signature(apply_ref_sync).parameters
        said = {"owner_id": self.people[owner].pk} if owner and known else {}
        self.commit(apply_ref_sync, *name, [], [self.ref], **said)

    def release(self, name):
        self.commit(apply_ref_sync, *name, [self.ref], [])

    def erase(self, name):
        self.commit(erase, name[1], name[2])

    def wait(self):
        for _ in range(2):
            for job in (collect_released, sweep_unclaimed):
                self.commit(job, now=timezone.now() + timedelta(days=400))

    def close(self, who):
        self.answer = self.commit(erase, "account", self.people[who].pk)

    def take_down(self):
        self.commit(erase, "file", self.ref)

    def rows(self):
        found = {}
        for who, pk in self.uploaded.items():
            row = File.objects.filter(pk=pk).first() if pk else None
            if row is not None:
                found[who] = "theirs" if row.uploaded_by_id else "nameless"
        return found


def play(target, uploads, holder, claims, then):
    first, _, late = UPLOADS[uploads].partition("|")
    for who in first:
        target.upload(who)
    named = {"declared": holder, "unproven": "C", "none": None, "declared + none": holder}
    target.claim(ENTITY, named[claims])
    if claims == "declared + none":
        target.claim(SECOND, None)
    for who in late:
        target.upload(who)
    for step in then:
        move, _, what = step.partition(" ")
        if move == "close":
            target.close(what)
        elif move == "take":
            target.take_down()
        elif move == "wait":
            target.wait()
        else:
            getattr(target, move)(SECOND if what else ENTITY)


def name_of(case):
    return "; ".join([case[0], case[1], f"{case[2]}'s", case[3], " > ".join(case[4])])


@pytest.mark.parametrize("case", CASES, ids=name_of)
def test_the_rule(case, settings, media_root, django_capture_on_commit_callbacks):  # noqa: F811
    uploads, scope, holder, claims, then = case
    settings.STAPEL_CDN = {**settings.STAPEL_CDN, "DEDUP_SCOPE": scope}

    def commit(fn, *args, **kwargs):
        with django_capture_on_commit_callbacks(execute=True):
            return fn(*args, **kwargs)

    rule, world = Rule(), World(commit)
    play(rule, uploads, holder, claims, then)
    with patch("stapel_core.comm.emit"):
        play(world, uploads, holder, claims, then)

    rows, files = world.rows(), files_under(media_root)
    answer = world.answer if world.answer is None else dict(world.answer)
    if os.environ.get("STAPEL_CDN_GRID"):
        with open(os.path.join(os.environ["STAPEL_CDN_GRID"], f"{CASES.index(case):04}.json"), "w") as out:
            json.dump({
                "case": case, "rule": rule.rows, "got": rows, "files": bool(files),
                "resolves": not describe_refs([world.ref])["missing"], "answer": answer,
                "uploaded": sorted(w for w, pk in world.uploaded.items() if pk),
            }, out, default=str)

    assert rows == rule.rows
    assert bool(files) is bool(rule.rows)  # the bytes: with the last row, not before
    assert (describe_refs([world.ref])["missing"] == []) is bool(rule.rows)
    closed = [step for step in then if step.startswith("close")]
    if closed:
        assert answer is not None, "the erasure did not finish"
        if then[-1] == closed[-1]:
            left = answer.get("not_deleted", [])
            assert len(left) == answer["objects_retained"] == rule.not_deleted
            assert all(item["ref"] == world.ref and item["reason"] for item in left)
    for who, state in rows.items():
        if state == "nameless":  # nothing of the account, in the row or on disk
            stored = File.objects.filter(pk=world.uploaded[who]).values_list(
                "original", "original_filename", "uploaded_by"
            ).get()
            assert "private-name" not in f"{stored}" and stored[2] is None
            assert not any(f"{who}-private-name" in name for name in files)
