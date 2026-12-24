"""W023 (nothing deletes released media), W024 (the location is kept in the
database) and W025 (an entry of ERASURE_RETAINED_REFS that matches nothing)."""
import pytest
from django.core.checks import WARNING, run_checks
from django.test import override_settings

from stapel_cdn.tasks import COLLECT_TASK_NAME, SWEEP_TASK_NAME


def found(check_id):
    return [m for m in run_checks(tags=["stapel_cdn"]) if m.id == check_id]


@pytest.mark.parametrize("schedule,fires", [
    ({}, False),
    ({"other": {"task": "x.y"}}, True),
    ({"other": {"task": "x.y"}, "c": {"task": COLLECT_TASK_NAME}}, False),
    ({"other": {"task": "x.y"}, "s": {"task": SWEEP_TASK_NAME}}, False),
])
def test_w023(schedule, fires):
    with override_settings(CELERY_BEAT_SCHEDULE=schedule):
        messages = found("stapel_cdn.tasks.W023")
    assert bool(messages) is fires
    assert all(m.level == WARNING for m in messages)


@pytest.mark.parametrize("overrides,fires", [
    ({}, False),
    ({"PRESERVE_SOURCE_LOCATION": True}, True),
    ({"PRESERVE_SOURCE_LOCATION": True, "PRESERVE_SOURCE_METADATA": False}, False),
    ({"PRESERVE_SOURCE_LOCATION": True, "STRIP_LOCATION_METADATA": False}, False),
])
def test_w024(settings, overrides, fires):
    settings.STAPEL_CDN = {**settings.STAPEL_CDN, "STRIP_LOCATION_METADATA": True, **overrides}
    messages = found("stapel_cdn.images.W024")
    assert bool(messages) is fires
    assert all(m.level == WARNING for m in messages)


@pytest.mark.parametrize("value,fires", [
    ((), False),
    (["workspaces/workspace"], False),
    ("workspaces/workspace", False),
    (["workspaces"], True),
    (["workspaces/workspace/1"], True),
    (["a/b", 3], True),
    (5, True),
    ({"a/b": 1}, True),
])
def test_w025(settings, value, fires):
    settings.STAPEL_CDN = {**settings.STAPEL_CDN, "ERASURE_RETAINED_REFS": value}
    messages = found("stapel_cdn.erasure.W025")
    assert bool(messages) is fires
    assert all(m.level == WARNING for m in messages)


@pytest.mark.parametrize("task,fires", [(COLLECT_TASK_NAME, False), (SWEEP_TASK_NAME, False), ("x.y", True)])
def test_w013_is_silent_with_the_collector_alone(task, fires):
    """The safe setup of a deployment that has media older than claims."""
    with override_settings(CELERY_BEAT_SCHEDULE={"other": {"task": "a.b"}, "c": {"task": task}}):
        messages = found("stapel_cdn.tasks.W013")
    assert bool(messages) is fires
    assert all("get_cdn_collect_beat_schedule" in m.hint for m in messages)
