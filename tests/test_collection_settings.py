"""``RELEASED_TTL_HOURS``, ``UNCLAIMED_TTL_HOURS`` and ``COLLECT_RELEASED``."""
from datetime import timedelta
from io import StringIO

import pytest
from django.core.checks import run_checks
from django.core.management import CommandError, call_command
from django.utils import timezone

from stapel_cdn import marks
from stapel_cdn.checks import E028_COLLECTION_SETTINGS_INVALID, check_collection_settings
from stapel_cdn.collection import InvalidTTL, collect_released, ttl_hours
from stapel_cdn.services import sweep_unclaimed
from stapel_cdn.tests.test_collection import (  # noqa: F401
    age, exists, media_root, released, store, user,
)

BAD = [0, -1, None, "off", "", "x", True, False, float("inf"), float("nan"), 10**9, "1e400", [48]]
KEYS = ["RELEASED_TTL_HOURS", "UNCLAIMED_TTL_HOURS"]


@pytest.fixture
def conf(settings):
    def put(**values):
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, **values}

    return put


def found():
    return [(f.id, f.level) for f in check_collection_settings()]


@pytest.mark.parametrize("key", KEYS)
class TestTheValue:
    @pytest.mark.parametrize("bad", BAD, ids=repr)
    def test_a_meaningless_one_is_an_error(self, conf, key, bad):
        conf(**{key: bad})
        assert found() == [(E028_COLLECTION_SETTINGS_INVALID, 40)]
        with pytest.raises(InvalidTTL, match=key):
            ttl_hours(key)

    @pytest.mark.parametrize("good", [48, 0.5, "192", 876000, "876000", 8_784_000])
    def test_a_number_of_hours_is_taken(self, conf, key, good):
        conf(**{key: good})
        assert found() == [] and ttl_hours(key) == float(good)


def test_the_defaults_are_fine():
    assert found() == []


@pytest.mark.django_db
def test_the_check_runs_at_start(conf):
    conf(RELEASED_TTL_HOURS="off")
    assert E028_COLLECTION_SETTINGS_INVALID in {f.id for f in run_checks()}


@pytest.mark.django_db
class TestTheJobs:
    def test_876000_works_in_both(self, conf):
        conf(RELEASED_TTL_HOURS=876000, UNCLAIMED_TTL_HOURS=876000)
        rows = [released(), store(file_hash="d" * 64)]
        age(rows[1], 24 * 3650)
        assert collect_released()["candidates"] == sweep_unclaimed()["candidates"] == 0
        assert all(map(exists, rows))
        late = timezone.now() + timedelta(hours=876001)
        assert collect_released(now=late)["objects_removed"] == 1

    @pytest.mark.parametrize("bad", [0, "off", None])
    def test_nothing_goes_by_age_and_erasures_go_on(self, conf, bad):
        conf(RELEASED_TTL_HOURS=bad, UNCLAIMED_TTL_HOURS=bad)
        kept, erased = released(), store(file_hash="d" * 64)
        marks.mark(erased, "somebody")
        with pytest.raises(InvalidTTL):
            collect_released()
        assert exists(kept) and not exists(erased)
        with pytest.raises(InvalidTTL):
            sweep_unclaimed()
        for command in ("cdn_collect_released", "cdn_sweep_unclaimed"):
            with pytest.raises(CommandError, match="TTL_HOURS"):
                call_command(command, stdout=StringIO())
        assert exists(kept)

    @pytest.mark.parametrize("off", [False, "false", "off", "0"])
    def test_the_switch(self, conf, off):
        conf(COLLECT_RELEASED=off, RELEASED_TTL_HOURS="off")
        kept, erased = released(), store(file_hash="d" * 64)
        never = store(file_hash="e" * 64)
        age(never, 24 * 30)
        marks.mark(erased, "somebody")
        report = collect_released()
        assert (report["objects_removed"], report["collecting"]) == (1, False)
        assert not exists(erased)
        assert sweep_unclaimed()["objects_removed"] == 1  # what nothing claimed
        assert exists(kept) and not exists(never)
        out = StringIO()
        call_command("cdn_collect_released", stdout=out)
        assert "COLLECT_RELEASED is off" in out.getvalue()
        conf(COLLECT_RELEASED="true", RELEASED_TTL_HOURS=192)
        assert collect_released()["objects_removed"] == 1

    def test_the_switch_from_the_environment(self, monkeypatch):
        from stapel_cdn.conf import cdn_settings

        monkeypatch.setenv("COLLECT_RELEASED", "false")
        cdn_settings.reload()
        try:
            assert collect_released()["collecting"] is False
        finally:
            monkeypatch.undo()
            cdn_settings.reload()

    @pytest.mark.parametrize("unclear", ["maybe", None, 2, ""])
    def test_an_unclear_switch_keeps_and_is_reported(self, conf, unclear):
        conf(COLLECT_RELEASED=unclear)
        row = released()
        assert collect_released()["candidates"] == 0 and exists(row)
        assert found() == [(E028_COLLECTION_SETTINGS_INVALID, 40)]
