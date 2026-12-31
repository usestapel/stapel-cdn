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


def signed_links(item):
    return [u for u in urls(item) if "/media/signed/" in u]


def disposition(item):
    from rest_framework.test import APIClient

    (link,) = signed_links(item)
    response = APIClient().get(link)
    assert response.status_code == 200
    return response["Content-Disposition"]


class TestAnOwnerPerRef:
    def _page(self, count=3):
        """``count`` refs, each uploaded by "early" and then by an author of its own."""
        refs, owners = [], {}
        for n in range(count):
            file_hash = f"{n:x}" * 64
            store(owner=user("early"), name="early.pdf", mime_type="application/pdf", file_hash=file_hash)
            author = user(f"author{n}")
            store(owner=author, name=f"author{n}.txt", mime_type="text/plain", file_hash=file_hash)
            refs.append(f"file/{file_hash}")
            owners[refs[-1]] = str(author.pk)
        return refs, owners

    def test_each_ref_by_its_own_owner(self):
        refs, owners = self._page()
        items = ask(refs, owners=owners, allow_private_urls=True)
        for n, ref in enumerate(refs):
            assert items[ref]["mime"] == "text/plain"
            assert f"author{n}.txt" in disposition(items[ref])

    def test_it_goes_before_the_single_owner(self):
        refs, owners = self._page()
        early = str(user("early").pk)
        items = ask(refs, owner_id=early, owners={refs[0]: owners[refs[0]], refs[1]: None},
                    allow_private_urls=True)
        assert [items[r]["mime"] for r in refs] == ["text/plain", "application/pdf", "application/pdf"]
        assert "author0.txt" in disposition(items[refs[0]])
        assert "media-" in disposition(items[refs[1]])  # null names nobody
        assert "early.pdf" in disposition(items[refs[2]])

    def test_it_proves_and_grants_no_more_than_the_single_one(self):
        refs, owners = self._page(1)
        assert urls(ask(refs, owners=owners)[refs[0]]) == []
        eve = str(user("eve").pk)  # uploaded nothing
        assert urls(ask(refs, owners={refs[0]: eve})[refs[0]]) == []

    def test_the_owner_goes_before_the_viewer(self):
        refs, owners = self._page(1)
        early = str(user("early").pk)
        for said in ({"owners": owners}, {"owner_id": owners[refs[0]]}):
            assert ask(refs, viewer_id=early, **said)[refs[0]]["mime"] == "text/plain"

    def test_as_many_queries_as_for_one(self, django_assert_num_queries):
        refs, owners = self._page(12)
        with django_assert_num_queries(1):
            ask(refs, owners=owners, allow_private_urls=True)

    def test_only_ids(self):
        with pytest.raises(Exception, match="owners"):
            ask([REF], owners=[REF])


class TestNobodyIsNamed:
    """Several people uploaded the bytes and the call names none of them: the oldest
    copy, under no person's file name."""

    KINDS = [("file", "pdf"), ("audio", "ogg")]

    @pytest.mark.parametrize("kind,ext", KINDS)
    def test_a_private_kind(self, kind, ext):
        from django.core import signing

        from stapel_cdn.protected import SIGNING_SALT

        first = store(kind, owner=user("first"), name=f"anna-passport.{ext}")
        ref = f"{kind}/{HASH}"
        alone = ask([ref], allow_private_urls=True)[ref]
        assert f"anna-passport.{ext}" in disposition(alone)
        store(kind, owner=user("second"), name=f"bob-passport.{ext}")
        item = ask([ref], allow_private_urls=True)[ref]
        assert f"media-{first.pk}.{ext}" in disposition(item)
        assert disposition(item).startswith("attachment" if kind == "file" else "inline")
        (link,) = signed_links(item)
        assert "passport" not in str(signing.loads(link.rstrip("/").rsplit("/")[-1], salt=SIGNING_SALT))
        named = ask([ref], allow_private_urls=True, owner_id=str(user("second").pk))[ref]
        assert f"bob-passport.{ext}" in disposition(named)

    def test_the_address_of_a_public_picture_stays(self):
        first = store("avatar", owner=user("first"), name="a.png")
        alone = urls(ask([AVATAR], allow_private_urls=True)[AVATAR])
        store("avatar", owner=user("second"), name="b.png")
        assert urls(ask([AVATAR], allow_private_urls=True)[AVATAR]) == alone
        assert any(first.original.name in u for u in alone)

    def test_the_link_ends_with_its_row(self):
        from rest_framework.test import APIClient

        first = store(owner=user("first"), name="a.pdf")
        store(owner=user("second"), name="b.pdf")
        (link,) = signed_links(ask(allow_private_urls=True)[REF])
        type(first).objects.filter(pk=first.pk).delete()
        assert APIClient().get(link).status_code == 404


FORMS = {
    "describe": lambda ref, owner, **said: call("cdn.describe", {"ref": ref, "owner_id": owner, **said}),
    "describe_many": lambda ref, owner, **said: ask([ref], owner_id=owner, **said)[ref],
    "owners": lambda ref, owner, **said: ask([ref], owners={ref: owner}, **said)[ref],
}


PRIVATE_KINDS = [("file", "pdf"), ("audio", "ogg")]


@pytest.mark.parametrize("form", FORMS)
class TestTheNamedOwnerHasNoCopy:
    """Erased between the caller's question and the describe, or never an uploader: the
    answer of a call that names no owner, and no other person's file name in it."""

    @pytest.fixture(autouse=True)
    def _media(self, media_root):  # noqa: F811
        pass

    def _erased(self, kind, ext, others=("other",)):
        """The pk of an author who had the oldest copy, and the row that is oldest now."""
        from stapel_cdn import erasure

        author = user("author")
        rows = [store(kind, owner=user(who), name=f"{who}-passport.{ext}") for who in ("author", *others)]
        erasure.erase_account(author.pk)
        return str(author.pk), rows[1]

    @pytest.mark.parametrize("others", [("other",), ("other", "third")])
    @pytest.mark.parametrize("kind,ext", PRIVATE_KINDS)
    def test_the_address_stays_under_a_neutral_name(self, form, kind, ext, others, caplog):
        author, oldest = self._erased(kind, ext, others)
        ref = f"{kind}/{HASH}"
        item = FORMS[form](ref, author, allow_private_urls=True)
        assert f"media-{oldest.pk}.{ext}" in disposition(item)
        assert "passport" not in str(item) + disposition(item)
        assert warnings(caplog) == []
        # Without consent the same as for a call that names nobody.
        assert FORMS[form](ref, author) == ask([ref])[ref]
        assert urls(FORMS[form](ref, author)) == []

    @pytest.mark.parametrize("kind,ext", PRIVATE_KINDS)
    def test_the_viewer_steps_in(self, form, kind, ext):
        author, _ = self._erased(kind, ext, ("other", "third"))
        third = str(user("third").pk)
        item = FORMS[form](f"{kind}/{HASH}", author, viewer_id=third)
        assert f"third-passport.{ext}" in disposition(item)  # their own file

    @pytest.mark.parametrize("said", [{}, {"allow_private_urls": True}])
    def test_a_public_picture_keeps_every_address(self, form, said):
        author, _ = self._erased("avatar", "png")
        item = FORMS[form](AVATAR, author, **said)
        assert urls(item) and item == ask([AVATAR], **said)[AVATAR]

    @pytest.mark.parametrize("kind,ext", PRIVATE_KINDS)
    def test_an_owner_with_a_copy_gets_only_theirs(self, form, kind, ext):
        store(kind, owner=user("other"), name=f"other-passport.{ext}")
        store(kind, owner=user("author"), name=f"mine.{ext}")
        author, other = str(user("author").pk), str(user("other").pk)
        ref = f"{kind}/{HASH}"
        assert f"mine.{ext}" in disposition(FORMS[form](ref, author, allow_private_urls=True))
        assert urls(FORMS[form](ref, author, viewer_id=other)) == []


def test_own_and_quoted_files_in_one_call():
    """As a chat sends a message: one ``owner_id`` for the page, of whom only a part is."""
    quoted, own = "a" * 64, "b" * 64
    store(owner=user("other"), name="other-passport.pdf", file_hash=quoted)
    store(owner=user("author"), name="mine.pdf", file_hash=own)
    items = ask([f"file/{quoted}", f"file/{own}"], owner_id=str(user("author").pk), allow_private_urls=True)
    assert "media-" in disposition(items[f"file/{quoted}"])
    assert "mine.pdf" in disposition(items[f"file/{own}"])
