"""``cdn.describe`` / ``cdn.describe_many``: whose row answers, and who gets the
URLs of a private or protected object."""
import logging

import pytest
from stapel_core.comm import call
from stapel_core.django.users.models import User

from stapel_cdn.services import describe_refs
from stapel_cdn.tests.test_collection import HASH, media_root, store, user  # noqa: F401

pytestmark = pytest.mark.django_db

REF = f"file/{HASH}"
AVATAR = f"avatar/{HASH}"


def ask(refs=(REF,), **named):
    return call("cdn.describe_many", {"refs": list(refs), **named})["items"]


def urls(item):
    found = [v.get(k) for v in item.get("variants") or [] for k in ("url", "clean_url")]
    return [u for u in [*found, item.get("poster_url"), item.get("url")] if u]


def warnings(caplog):
    return [r.getMessage() for r in caplog.records
            if r.name == "stapel_cdn.functions" and r.levelno == logging.WARNING]


class TestUrls:
    def test_closed_by_default(self, caplog):
        """The call succeeds: a descriptor without URLs, and one line."""
        store(owner=user())
        store("audio", owner=user(), name="a.ogg", file_hash="d" * 64)
        store("avatar", owner=user())
        voice = f"audio/{'d' * 64}"
        items = ask([REF, voice, AVATAR], consumer="shop")
        assert urls(items[REF]) == urls(items[voice]) == [] and urls(items[AVATAR])
        assert items[REF]["meta_reason"] == "not_authorized"
        assert items[REF]["mime"] == "application/pdf"
        (line,) = warnings(caplog)
        assert "'shop'" in line and "audio, file" in line
        assert HASH not in line and "d" * 64 not in line

    def test_the_consumer_is_named_without_its_help(self, caplog):
        store(owner=user())
        ask()
        (line,) = warnings(caplog)
        assert __name__.rsplit(".", 1)[-1] in line

    def test_a_single_describe_as_well(self, caplog):
        store(owner=user())
        assert urls(call("cdn.describe", {"ref": REF})) == []
        assert len(warnings(caplog)) == 1
        assert urls(call("cdn.describe", {"ref": REF, "allow_private_urls": True}))

    def test_consent_and_the_viewer_with_access(self, caplog):
        store(owner=user())
        assert urls(ask(allow_private_urls=True)[REF])
        assert urls(ask(viewer_id=str(user().pk))[REF])
        assert warnings(caplog) == []

    def test_a_viewer_without_access_is_no_mistake_of_the_consumer(self, caplog):
        store(owner=user())
        for viewer in (str(user("stranger").pk), "nonsense", 10**9):
            assert urls(ask(viewer_id=viewer)[REF]) == []
        assert warnings(caplog) == []

    @pytest.mark.parametrize("not_true", [False, None])
    def test_only_true_is_consent(self, not_true):
        from stapel_cdn.functions import describe_many

        store(owner=user())
        body = describe_many({"refs": [REF], "allow_private_urls": not_true})
        assert urls(body["items"][REF]) == []

    def test_the_owner_named_grants_nothing(self):
        store(owner=user())
        assert urls(ask(owner_id=str(user().pk))[REF]) == []

    @pytest.mark.parametrize("audience,staff,anybody", [
        ("owner", False, False), ("owner_and_staff", True, False), ("any", True, True),
    ])
    def test_the_audience_setting_applies_to_a_named_viewer(
        self, settings, audience, staff, anybody
    ):
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "PRIVATE_URL_AUDIENCE": audience}
        operator = User.objects.create_user(
            username="op", email="op@example.com", password="x", is_staff=True
        )
        store(owner=user())
        assert bool(urls(ask(viewer_id=str(operator.pk))[REF])) is staff
        assert bool(urls(ask(viewer_id=str(user("stranger").pk))[REF])) is anybody

    def test_the_service_function_is_closed_too(self):
        store(owner=user())
        assert urls(describe_refs([REF])["items"][REF]) == []


class TestWhoseRow:
    """Identical bytes: the names, types and sizes are each uploader's own."""

    @pytest.fixture(autouse=True)
    def _rows(self):
        store(owner=user("first"), name="first.pdf", mime_type="application/pdf")
        store(owner=user("second"), name="second.txt", mime_type="text/plain")

    def test_the_viewers_own(self):
        for name, mime in (("first", "application/pdf"), ("second", "text/plain")):
            item = ask(viewer_id=str(user(name).pk))[REF]
            assert item["mime"] == mime and urls(item)

    def test_the_named_owners_for_a_reader(self):
        item = ask(owner_id=str(user("second").pk), allow_private_urls=True)[REF]
        assert item["mime"] == "text/plain"

    def test_over_http(self):
        from rest_framework.test import APIClient

        client = APIClient()
        client.force_authenticate(user("second"))
        body = client.post("/cdn/api/v1/describe/", {"refs": [REF]}, format="json").json()
        assert body["items"][REF]["mime"] == "text/plain" and urls(body["items"][REF])

    def test_ownership(self):
        for name in ("first", "second"):
            pk = str(user(name).pk)
            (item,) = call("cdn.ownership", {"refs": [REF], "owner_id": pk})["items"]
            assert item["owned"] is True and item["owner_id"] == pk
        (item,) = call("cdn.ownership", {"refs": [REF], "owner_id": str(user("third").pk)})["items"]
        assert item["owned"] is False and item["shared"] is False


def test_a_shared_path_does_not_tell_the_other_name():
    from stapel_cdn.models import File
    from stapel_cdn.protected import download_name

    one = store(owner=user("first"))
    two = store(owner=user("second"))
    assert one.original.name == two.original.name
    path = one.original.path
    assert download_name(path) == "cv.pdf"
    File.objects.filter(pk=one.pk).update(original_filename="my divorce.pdf")
    assert "divorce" not in download_name(path)
