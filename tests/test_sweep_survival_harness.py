"""Self-tests of ``stapel_cdn.testing.sweep_survival`` and its finalizer.

A harness that cannot fail proves nothing: each assertion below is paired
with the run in which it must go red.
"""
import pytest

from stapel_core.django.users.models import User

from stapel_cdn import testing
from stapel_cdn.models import Image
from stapel_cdn.testing import ClaimsNotProven, SweepSawNothing, sweep_survival
from stapel_cdn.tests.claimapp.models import Note, Orphan, Sloppy

pytestmark = pytest.mark.django_db


@pytest.fixture
def user():
    return User.objects.create_user(
        username="harness", email="harness@example.com", password="x"
    )


@pytest.fixture(autouse=True)
def _isolated_proof(monkeypatch):
    monkeypatch.setattr(testing, "_PROVEN", set())
    monkeypatch.setitem(testing._USED, "used", False)


def test_a_claimed_upload_survives(user):
    with sweep_survival() as media:
        ref = media.upload_image(user, kind="product")
        note = Note.objects.create(cover=ref)
        media.assert_survives(ref)
        assert Image.objects.get(file_hash=ref.split("/")[1]).refs == [
            f"notes/note/{note.pk}"
        ]


def test_an_unattached_upload_is_reaped(user):
    with sweep_survival() as media:
        ref = media.upload_image(user, kind="product")
        with pytest.raises(AssertionError, match="no claim reached the CDN"):
            media.assert_survives(ref)
        assert media.resolve(ref) is None


def test_a_ref_held_outside_a_claim_does_not_survive(user):
    """The shape of the defect: a holder writes the ref where no claim sees it."""
    with sweep_survival() as media:
        ref = media.upload_image(user, kind="product")
        Sloppy.objects.create(pointer=ref)
        with pytest.raises(AssertionError, match="no claim reached the CDN"):
            media.assert_survives(ref)


def test_release_is_reaped(user):
    with sweep_survival() as media:
        ref = media.upload_image(user, kind="product")
        note = Note.objects.create(cover=ref)
        media.assert_survives(ref)
        note.delete()
        media.assert_reaped(ref)


def test_a_release_that_never_arrives_is_not_reaped(user):
    with sweep_survival() as media:
        ref = media.upload_image(user, kind="product")
        Note.objects.create(cover=ref)
        media.assert_survives(ref)
        with pytest.raises(AssertionError, match="still present after the sweep"):
            media.assert_reaped(ref)


def test_a_sweep_that_sees_zero_candidates_fails(user, monkeypatch):
    from stapel_cdn import services

    real = services.sweep_unclaimed

    def blind(**kwargs):
        # The collector looks at a moment before anything is old enough.
        kwargs.pop("now", None)
        return real(**kwargs)

    monkeypatch.setattr(services, "sweep_unclaimed", blind)
    with sweep_survival() as media:
        ref = media.upload_image(user, kind="product")
        Note.objects.create(cover=ref)
        with pytest.raises(SweepSawNothing, match="sweep saw 0 candidates"):
            media.assert_survives(ref)


def test_the_finalizer_names_an_unproven_model(user):
    with sweep_survival() as media:
        ref = media.upload_image(user, kind="product")
        Note.objects.create(cover=ref)
        media.assert_survives(ref)

    assert "claimapp.Note" in testing.proven_models()
    with pytest.raises(ClaimsNotProven) as excinfo:
        testing.assert_every_claim_proven()
    message = str(excinfo.value)
    assert "claimapp.Orphan" in message
    assert "claimapp.Note" not in message


def test_the_finalizer_is_green_when_every_model_is_proven(user):
    with sweep_survival() as media:
        for model in (Note, Orphan):
            ref = media.upload_image(user, kind="product")
            model.objects.create(cover=ref)
            media.assert_survives(ref)
    testing.assert_every_claim_proven()


def test_the_finalizer_ignores_models_outside_the_root(tmp_path):
    assert testing.unproven_models(root=tmp_path) == []
    assert testing.unproven_models() == ["claimapp.Note", "claimapp.Orphan"]


def test_the_harness_cannot_prove_a_claim_it_never_saw(user):
    """Two models, one proof: only the model whose key the row carries."""
    with sweep_survival() as media:
        ref = media.upload_image(user, kind="product")
        Orphan.objects.create(cover=ref)
        media.assert_survives(ref)
    assert testing.proven_models() == {"claimapp.Orphan"}


class _Session:
    def __init__(self, config):
        self.config = config
        self.exitstatus = 0


class _Config:
    def __init__(self, root, ini="auto", keyword="", markexpr="", args=()):
        self.rootpath = root
        self.args = list(args)

        class _Inv:
            dir = root

        self.invocation_params = _Inv
        self._ini = ini
        self._opts = {"keyword": keyword, "markexpr": markexpr}

    def getini(self, name):
        return self._ini

    def getoption(self, name, default=None):
        return self._opts.get(name, default)

    class pluginmanager:
        @staticmethod
        def get_plugin(name):
            return None


def _finish(config, exitstatus=0):
    from stapel_cdn import pytest_plugin

    session = _Session(config)
    pytest_plugin.pytest_sessionfinish(session, exitstatus)
    return session.exitstatus


def test_plugin_turns_the_session_red_when_a_model_is_unproven(user, monkeypatch):
    from pathlib import Path

    from stapel_cdn import pytest_plugin

    monkeypatch.setitem(pytest_plugin._DESELECTED, "n", 0)
    root = Path(__file__).resolve().parent
    with sweep_survival() as media:
        ref = media.upload_image(user, kind="product")
        Note.objects.create(cover=ref)
        media.assert_survives(ref)

    assert _finish(_Config(root)) != 0  # Orphan never proven
    assert _finish(_Config(root, ini="off")) == 0
    assert _finish(_Config(root, keyword="harness")) == 0  # a partial run
    assert _finish(_Config(root, args=[__file__])) == 0  # one file
    assert _finish(_Config(root, args=["x.py::test_y"])) == 0  # one node
    assert _finish(_Config(root, args=["."])) != 0  # the directory
    assert _finish(_Config(root), exitstatus=1) == 0  # already red


def test_plugin_auto_mode_ignores_sessions_that_never_used_the_harness(monkeypatch):
    from pathlib import Path

    from stapel_cdn import pytest_plugin

    monkeypatch.setitem(pytest_plugin._DESELECTED, "n", 0)
    root = Path(__file__).resolve().parent
    assert _finish(_Config(root)) == 0
    assert _finish(_Config(root, ini="require")) != 0
