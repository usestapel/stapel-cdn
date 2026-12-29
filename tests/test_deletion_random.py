"""The rule of ``test_deletion_grid`` over random stories: five people who may
upload, one who never does, and five entities, checked after every move.

``STAPEL_CDN_SEED`` and ``STAPEL_CDN_STORIES`` choose others than the default; a
failure names its seed and every move up to it."""
import os
import random

import pytest
from unittest.mock import patch

from stapel_cdn.models import File
from stapel_cdn.services import describe_refs
from stapel_cdn.tests.test_collection import files_under, media_root, user  # noqa: F401
from stapel_cdn.tests.test_deletion_grid import World

pytestmark = pytest.mark.django_db

SEED = int(os.environ.get("STAPEL_CDN_SEED", "370"))
STORIES = int(os.environ.get("STAPEL_CDN_STORIES", "150"))
PEOPLE, STRANGER = "ABCDE", "Z"
ERASABLE = [("host", "recording", "1"), ("host", "recording", "2"), ("team", "workspace", "1")]
ENTITIES = [*ERASABLE, ("listings", "listing", "1"), ("chat", "message", "1")]
MOVES = 16


class Rule:
    """A row goes on a ground of its own uploader's. A claim is a proven owner's
    and holds that one row, or nobody's and holds every row. A row left without
    its uploader is there for the claims it was left for."""

    def __init__(self):
        self.rows, self.claims = {}, {}  # who -> state; entity -> owner or None
        self.left_for = {}  # who, nameless -> entities
        self.used, self.let_go, self.closed = set(), {}, set()
        self.not_deleted = 0

    def theirs(self):
        return [who for who, state in self.rows.items() if state == "theirs"]

    def held(self, who):
        if self.rows[who] == "nameless":
            return bool(self.left_for[who])
        return any(owner in (None, who) for owner in self.claims.values())

    def gone(self, who):
        for state in (self.rows, self.left_for, self.let_go):
            state.pop(who, None)
        self.used.discard(who)

    def upload(self, who):
        if who not in self.rows:
            self.rows[who] = "theirs"
            if None in self.claims.values():
                self.used.add(who)

    def claim(self, name, owner):
        if not self.rows:
            return
        before = self.claims.get(name, "new")
        if owner in self.theirs():
            self.claims[name] = owner
            self.used.add(owner)
            for who in self.theirs():  # an ownerless claim that finds its owner
                if before is None and who != owner and not self.held(who):
                    self.let_go[who] = False
            for who in list(self.left_for):
                self.left_for[who].discard(name)
                if not self.left_for[who]:
                    self.gone(who)
        elif owner is None and before not in ("new", None):
            return  # it stays what it is
        else:
            self.claims[name] = None
            if self.theirs():
                self.used |= set(self.theirs())
            else:
                for who in self.left_for:
                    self.left_for[who].add(name)

    def end(self, name, erased):
        if name not in self.claims:
            return
        owner = self.claims.pop(name)
        for who in list(self.rows):
            if self.rows[who] == "nameless":
                self.left_for[who].discard(name)
                if not self.left_for[who]:
                    self.gone(who)
            elif owner in (None, who) and not self.held(who):
                self.let_go[who] = owner == who
                if erased and owner == who:
                    self.gone(who)

    def wait(self):
        for who in self.theirs():
            if not self.held(who) and (who not in self.used or self.let_go.get(who)):
                self.gone(who)

    def close(self, who):
        self.closed.add(who)
        self.not_deleted = 0
        if who not in self.rows:
            return
        self.claims = {n: owner for n, owner in self.claims.items() if owner != who}
        ownerless = {n for n, owner in self.claims.items() if owner is None}
        if ownerless and len(self.rows) == 1:
            self.rows[who], self.left_for[who] = "nameless", ownerless
        else:
            self.gone(who)
            for other in self.left_for:
                self.left_for[other] |= ownerless
        # What they uploaded and nobody has under a name of their own any more,
        # also when an earlier erasure left it: the receipt has to say so.
        self.not_deleted = len(self.left_for)

    def take_down(self):
        for who in list(self.rows):
            self.gone(who)
        self.claims.clear()


def next_move(rnd, rule):
    who, name = rnd.choice(PEOPLE), rnd.choice(ENTITIES)
    open_ = [p for p in PEOPLE if p not in rule.closed]
    move = rnd.choices(
        ["upload", "claim", "release", "erase", "wait", "close", "take_down"],
        [5, 7, 3, 2, 2, 3, .2],
    )[0]
    if move == "upload" and open_:
        return move, rnd.choice(open_)
    if move == "claim":
        return move, name, rnd.choice([None, None, STRANGER, *(rule.theirs() or [who]) * 2])
    if move == "release":
        return move, name
    if move == "erase":
        return move, rnd.choice(ERASABLE)
    if move == "close" and open_:
        return move, rnd.choice(open_)
    return (move,) if move in ("wait", "take_down") else ("wait",)


@pytest.mark.parametrize("story", range(STORIES))
def test_a_random_story(story, settings, media_root, django_capture_on_commit_callbacks):  # noqa: F811
    rnd = random.Random(f"{SEED}/{story}")
    scope = rnd.choice(["owner", "global"])
    settings.STAPEL_CDN = {**settings.STAPEL_CDN, "DEDUP_SCOPE": scope}

    def commit(fn, *args, **kwargs):
        with django_capture_on_commit_callbacks(execute=True):
            return fn(*args, **kwargs)

    rule, world = Rule(), World(commit)
    world.people = {name: user(name) for name in PEOPLE + STRANGER}
    told = [f"seed {SEED}, story {story}, {scope}"]
    first = rnd.sample(PEOPLE, 3)
    with patch("stapel_core.comm.emit"):
        for number in range(MOVES):
            move = ("upload", first[number]) if number < 3 else next_move(rnd, rule)
            told.append(" ".join(map(str, move)))
            if move[0] in ("release", "erase"):
                rule.end(move[1], erased=move[0] == "erase")
            else:
                getattr(rule, move[0])(*move[1:])
            getattr(world, move[0])(*move[1:])
            story_ = "\n".join(told)
            assert world.rows() == rule.rows, story_
            assert bool(files_under(media_root)) is bool(rule.rows), story_
            assert (describe_refs([world.ref])["missing"] == []) is bool(rule.rows), story_
            for row in File.objects.all():
                assert row.original.read() == world_bytes(), story_
                row.original.close()
            if move[0] == "close":
                assert world.answer is not None, story_
                assert len(world.answer.get("not_deleted", [])) == rule.not_deleted, story_
    print(told[0])


def world_bytes():
    from stapel_cdn.tests.test_deletion_grid import BYTES

    return BYTES
