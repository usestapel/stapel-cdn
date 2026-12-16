"""The proof stapel-cdn's own suite owes its own finalizer.

``claimapp`` is this suite's holder package. The harness self-tests isolate
the proof registry (they must be able to prove nothing); these two tests are
the real, unisolated proofs the session finalizer
(``stapel_cdn.pytest_plugin``) reads, so a green session means every claim
model of this checkout went through ``assert_survives`` once.
"""
import pytest
from stapel_core.django.users.models import User

from stapel_cdn.testing import sweep_survival
from stapel_cdn.tests.claimapp.models import Note, Orphan

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("model", [Note, Orphan])
def test_claimapp_media_survives_the_sweep(model):
    user = User.objects.create_user(username="holder", email="h@example.com", password="x")
    with sweep_survival() as media:
        ref = media.upload_image(user, kind="product")
        instance = model.objects.create(cover=ref)
        media.assert_survives(ref)
        instance.delete()
        media.assert_reaped(ref)
