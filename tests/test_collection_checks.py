"""W023 (nothing deletes released media), W024 (the location is kept in the
database), W025 (an entry of ERASURE_RETAINED_REFS that matches nothing) and
W029 (STAPEL_CDN names S3)."""
from types import ModuleType
from unittest.mock import patch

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


@pytest.mark.parametrize("configured,fires", [
    ({}, False),
    ({"WATERMARK": "shop.s3_marks.draw"}, False),
    ({"ENABLED_SUBMODULES": ("images",)}, False),
    ({"ENABLED_SUBMODULES": ("images", "s3")}, True),
    ({"STORAGE": "s3"}, True),
    ({"STORAGE_BACKEND": "storages.backends.s3boto3.S3Boto3Storage"}, True),
    ({"STORAGES": {"default": {"BACKEND": "storages.backends.s3.S3Storage"}}}, True),
    ({"STORAGE_BACKEND": "stapel_cdn.storage.OverwriteStorage"}, False),
    ({"S3_BUCKET": "media"}, True),
    ({"AWS_STORAGE_BUCKET_NAME": "media"}, True),
    ({"MEDIA_LOCATION": "s3://media"}, True),
])
def test_w029(settings, configured, fires):
    settings.STAPEL_CDN = {**settings.STAPEL_CDN, **configured}
    messages = found("stapel_cdn.storage.W029")
    assert bool(messages) is fires
    assert all(m.level == WARNING for m in messages)


def test_w029_says_nothing_about_the_hosts_own_s3(settings):
    settings.STORAGES = {
        **settings.STORAGES, "backups": {"BACKEND": "storages.backends.s3.S3Storage"},
    }
    settings.AWS_STORAGE_BUCKET_NAME = "backups"
    with patch.dict("sys.modules", {"boto3": ModuleType("boto3")}):
        assert found("stapel_cdn.storage.W029") == []


def test_all_does_not_install_the_reserved_extra():
    import tomllib
    from pathlib import Path

    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    assert not any("s3" in entry for entry in project["project"]["optional-dependencies"]["all"])
