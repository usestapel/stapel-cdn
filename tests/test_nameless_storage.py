"""``erasure.make_nameless`` on a storage that can only copy and delete, as S3:
every single step fails once, and the row always points at a whole file."""
import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import Storage
from django.db import connection
from unittest.mock import patch

from stapel_cdn import marks
from stapel_cdn.collection import collect_released
from stapel_cdn.erasure import is_nameless, make_nameless
from stapel_cdn.models import File
from stapel_cdn.services import apply_ref_sync
from stapel_cdn.tests.test_collection import HASH, media_root, store, user  # noqa: F401
from stapel_cdn.tests.test_marks import commit  # noqa: F401

pytestmark = pytest.mark.django_db

NAME, DATA = "jane-doe-passport.pdf", b"%PDF the whole content"


class Lost(ConnectionError):
    """The storage or the database went away."""


class Steps:
    """Counts what is asked of the storage and the row's table, and fails one:
    before it takes effect, or after (the answer is what got lost)."""

    def __init__(self):
        self.done, self.fail_at, self.late, self.on = [], None, False, False

    def run(self, what, action):
        if not self.on:
            return action()
        self.done.append(what)
        hit = len(self.done) - 1 == self.fail_at
        if hit and not self.late:
            raise Lost(what)
        result = action()
        if hit:
            raise Lost(what)
        return result

    def sql(self, execute, sql, params, many, context):
        if sql.startswith("UPDATE") and File._meta.db_table in sql:
            return self.run("save the row", lambda: execute(sql, params, many, context))
        return execute(sql, params, many, context)


def asked(what, name):
    return what if "/file/" in name else f"{what} the marker"


class Bucket(Storage):
    """No local path and no rename; a write appears whole or not at all."""

    def __init__(self):
        self.objects, self.steps = {}, Steps()

    def exists(self, name):
        return self.steps.run(asked("exists", name), lambda: name in self.objects)

    def size(self, name):
        return self.steps.run(asked("size", name), lambda: len(self.objects[name]))

    def delete(self, name):
        return self.steps.run(asked("delete", name), lambda: self.objects.pop(name, None))

    def _open(self, name, mode="rb"):
        return self.steps.run(asked("read", name), lambda: ContentFile(self.objects[name], name=name))

    def _save(self, name, content):
        self.steps.run(asked("write", name), lambda: self.objects.__setitem__(name, content.read()))
        return name


@pytest.fixture
def bucket(media_root, commit):  # noqa: F811
    storage = Bucket()
    with patch.object(File._meta.get_field("original"), "storage", storage):
        with connection.execute_wrapper(storage.steps.sql):
            yield storage


def left_behind():
    """A marked row that somebody's claim holds, as ``disown`` leaves it before
    the renaming."""
    owner = user("jane")
    row = store(owner=owner, name=NAME, data=DATA)
    apply_ref_sync("shop", "item", "1", [], [f"file/{HASH}"])
    marks.mark(row, marks.account_pseudonym(owner.pk))
    File.objects.filter(pk=row.pk).update(uploaded_by=None)
    return File.objects.get(pk=row.pk)


def names(storage, row):
    folder = f"private/file/{row.file_hash}/"
    return [name.removeprefix(folder) for name in storage.objects if name.startswith(folder)]


def whole(storage, row):
    row.refresh_from_db()
    with storage.open(row.original.name) as content:
        return content.read() == DATA


def steps_of_a_run(storage):
    row = left_behind()
    storage.steps.on = True
    assert make_nameless(row) is True
    storage.steps.on = False
    assert whole(storage, row) and names(storage, row) == [f"media-{row.pk}.pdf"]
    done, storage.steps.done = list(storage.steps.done), []
    File.objects.all().delete()
    storage.delete(row.original.name)
    return done


def test_the_steps_are_the_ones_expected(bucket):
    done = steps_of_a_run(bucket)
    work = [step for step in done if step not in ("exists", "size") and "marker" not in step]
    assert work == ["read", "write", "save the row", "delete", "save the row"]


@pytest.mark.parametrize("late", [False, True], ids=["before it", "after it"])
def test_a_failure_at_any_step_loses_nothing_and_a_repeat_finishes(bucket, late, commit):  # noqa: F811
    steps_of_a_run(bucket)  # the first one writes the storage's marker
    total = len(steps_of_a_run(bucket))
    assert total >= 8
    for number in range(total):
        row = left_behind()
        bucket.steps.done, bucket.steps.fail_at, bucket.steps.late, bucket.steps.on = [], number, late, True
        try:
            finished = make_nameless(row)
        except Exception:  # noqa: BLE001 - reported or raised: both leave it open
            finished = False
        bucket.steps.on = False
        failed = f"{number}: {bucket.steps.done[number]}"
        assert finished is False and not is_nameless(File.objects.get(pk=row.pk)), failed
        assert whole(bucket, row), failed
        assert marks.remains(marks.SUBJECT_ACCOUNT, user("jane").pk, marks.subjects_of(row)[0])[0] == 1, failed

        commit(make_nameless, File.objects.get(pk=row.pk))
        assert whole(bucket, row), failed
        assert is_nameless(row) and names(bucket, row) == [f"media-{row.pk}.pdf"], failed
        File.objects.all().delete()
        bucket.delete(row.original.name)


def test_the_scheduled_job_survives_and_finishes_it(bucket, commit):  # noqa: F811
    row = left_behind()
    marks.put_off(marks.subjects_of(row)[0], {})
    with patch.object(Bucket, "_save", side_effect=Lost):
        assert marks.try_nameless(row) is False
    commit(collect_released)
    assert marks.try_nameless(File.objects.get(pk=row.pk)) is True
    assert whole(bucket, row) and is_nameless(row)


def test_a_storage_that_never_overwrites(bucket):
    """It saves under a name of its own choice; the row is not moved there."""
    from stapel_cdn.gdpr import MediaErasureIncomplete

    row = left_behind()
    real = Bucket._save
    with patch.object(Bucket, "_save", lambda self, name, content: real(self, name + "_x" * (
        "media-" in name), content)):
        with pytest.raises(MediaErasureIncomplete):
            make_nameless(row)
    assert whole(bucket, row) and names(bucket, row) == [NAME]


def test_half_a_copy_is_not_taken(bucket):
    from stapel_cdn.gdpr import MediaErasureIncomplete

    row = left_behind()
    real = Bucket._save

    def half(self, name, content):
        return real(self, name, ContentFile(content.read()[:5]) if "media-" in name else content)

    with patch.object(Bucket, "_save", half), pytest.raises(MediaErasureIncomplete):
        make_nameless(row)
    assert whole(bucket, row) and row.original.name.endswith(NAME)
    assert make_nameless(row) is True and whole(bucket, row)
