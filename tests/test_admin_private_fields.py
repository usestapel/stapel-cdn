"""No admin path reads a ``PRIVATE_FIELDS`` column except the audited display.

The change page shows ``Image.source_metadata`` only to holders of
``cdn.view_image_source_metadata``. The changelist is a second reader: every
query parameter the admin does not consume is a lookup it runs, so
``?source_metadata__exif__ifd3-GPSLatitude__startswith=5`` filtered rows by
the hidden value for anyone with ``cdn.view_image`` — one character per
request reads the value out, with no audit event. The structural gate below
walks every model of the package that declares ``PRIVATE_FIELDS``, as a
plain staff user, as a holder of the dedicated permission and as a
superuser, and requires that no ``<private>__...`` parameter changes the
rows a changelist returns. The inversion proves the gate sees a leak.
"""
import io
from unittest.mock import patch

import pytest
from django.apps import apps
from django.contrib import admin
from django.contrib.auth.models import Permission
from django.test import Client
from PIL import Image as PILImage

from stapel_cdn.admin import ImageAdmin, PrivateFieldsAdminMixin, touches_private_field
from stapel_cdn.models import Image
from stapel_cdn.tests.test_source_metadata import (  # noqa: F401 -- fixtures
    location_kept,
    SENTINEL,
    _make,
    _media,
    _sentinel_jpeg,
    _user,
    admin_site,
)

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("admin_site", "location_kept")]


@pytest.fixture
def audit(settings):
    lines = []
    settings.STAPEL_ACCESS = {"AUDIT_SINK": lambda stream, payload, **kw: lines.append((stream, payload))}
    from stapel_core.access.conf import access_settings

    access_settings.reload()
    yield lines
    access_settings.reload()

#: Lookups an attacker would try, per private field ``{f}``. ``{s}`` is the
#: planted sentinel. Each pair of opposite thresholds would split the two
#: rows if the lookup ran.
PROBES = (
    "{f}__isnull=False",
    "{f}__isnull=True",
    "{f}__icontains={s}",
    "{f}__contains={s}",
    "{f}__derived__has_key=gps",
    "{f}__has_key=derived",
    "{f}__derived__gps__lat__gt=52.5",
    "{f}__derived__gps__lat__lt=52.5",
    "{f}__derived__gps__isnull=True",
    "{f}__exif__ifd0-Make__startswith={s4}",
    "{f}__iptc__90:City__startswith=S",
    "{f}__exact=null",
)


def _private_models():
    return [m for m in apps.get_app_config("cdn").get_models() if getattr(m, "PRIVATE_FIELDS", ())]


def _rows():
    located = _make(_sentinel_jpeg(), "a.jpg")
    buf = io.BytesIO()
    PILImage.new("RGB", (8, 8)).save(buf, "PNG")
    plain = _make(buf.getvalue(), "b.png")
    return located, plain


def _clients():
    plain_staff = _user("staff", is_staff=True)
    plain_staff.user_permissions.add(Permission.objects.get(codename="view_image"))
    auditor = _user("auditor", is_staff=True)
    auditor.user_permissions.add(
        Permission.objects.get(codename="view_image"),
        Permission.objects.get(codename="view_image_source_metadata"),
    )
    root = _user("root", is_staff=True, is_superuser=True)
    clients = {}
    for user in (plain_staff, auditor, root):
        # A lookup the backend cannot run (JSON __contains on SQLite) is a
        # 500, not a filtered list: record the status instead of raising.
        client = Client(raise_request_exception=False)
        client.force_login(user)
        clients[user.username] = client
    return clients


def _result(client, url):
    response = client.get(url)
    context = response.context or {}
    if response.status_code == 200 and "cl" in context:
        return sorted(i.pk for i in context["cl"].result_list)
    return (response.status_code, response.get("Location"))


def _leaks(clients):
    """``[(user, model, probe, rows)]`` for every probe that changed the rows."""
    found = []
    for model in _private_models():
        assert model in admin.site._registry, f"{model.__name__} has PRIVATE_FIELDS and no admin to walk"
        base = f"/admin/{model._meta.app_label}/{model._meta.model_name}/"
        for name, client in clients.items():
            everything = _result(client, base)
            assert isinstance(everything, list) and len(everything) == 2, (name, everything)
            for field in model.PRIVATE_FIELDS:
                for probe in PROBES:
                    query = probe.format(f=field, s=SENTINEL, s4=SENTINEL[:4])
                    rows = _result(client, f"{base}?{query}")
                    if isinstance(rows, list) and rows != everything:
                        found.append((name, model.__name__, query, rows))
    return found


def test_the_package_declares_what_the_gate_walks():
    """The gate saw its subject: the one model with private fields today."""
    assert _private_models() == [Image]
    assert Image.PRIVATE_FIELDS == ("source_metadata",)


def test_no_private_lookup_filters_any_changelist_for_anyone():
    _rows()
    assert _leaks(_clients()) == []


def test_the_gate_sees_a_leak():
    """Inversion: without the guard the same walk finds the oracle."""
    _rows()

    def unguarded(self, lookup, value, request=None):
        return admin.ModelAdmin.lookup_allowed(self, lookup, value, request)

    with patch.object(PrivateFieldsAdminMixin, "lookup_allowed", unguarded):
        leaks = _leaks(_clients())
    assert {who for who, *_ in leaks} == {"staff", "auditor", "root"}
    assert any("gps__lat__gt" in probe for _, _, probe, _ in leaks)


def test_a_refused_lookup_is_a_400_not_a_redirect_to_everything():
    _rows()
    client = _clients()["staff"]
    response = client.get("/admin/cdn/image/?source_metadata__derived__gps__lat__gt=52.5")
    assert response.status_code == 400


@pytest.mark.parametrize("path,private", [
    ("source_metadata", True),
    ("source_metadata__exif__ifd3-GPSLatitude__startswith", True),
    ("-source_metadata", True),
    ("^image__source_metadata", True),
    ("=source_metadata__x", True),
    ("type", False),
    ("uploaded_by__username", False),
    ("original_filename__icontains", False),
])
def test_touches_private_field(path, private):
    assert touches_private_field(path) is private


def test_ordering_search_display_and_filters_never_carry_it():
    """A host subclass that adds the column anywhere gets it stripped."""
    from django.test import RequestFactory

    class Careless(ImageAdmin):
        search_fields = [*ImageAdmin.search_fields, "source_metadata", "source_metadata__exif"]
        ordering = ["-source_metadata", "created_at"]
        list_display = [*ImageAdmin.list_display, "source_metadata"]
        list_filter = [*ImageAdmin.list_filter, "source_metadata", ("source_metadata", admin.EmptyFieldListFilter)]

    request = RequestFactory().get("/")
    request.user = _user("root", is_staff=True, is_superuser=True)
    model_admin = Careless(Image, admin.site)
    for getter in ("get_search_fields", "get_ordering", "get_list_display", "get_sortable_by", "get_list_filter"):
        values = getattr(model_admin, getter)(request)
        assert not any(
            touches_private_field(v[0] if isinstance(v, tuple) else v) for v in values
        ), (getter, values)
    assert model_admin.get_ordering(request) == ["created_at"]
    assert not model_admin.to_field_allowed(request, "source_metadata")


def test_to_field_search_history_actions_and_form_do_not_carry_it():
    located, _ = _rows()
    root = _clients()["root"]
    assert root.get("/admin/cdn/image/?_to_field=source_metadata").status_code == 400
    assert list(root.get(f"/admin/cdn/image/?q={SENTINEL}").context["cl"].result_list) == []
    history = root.get(f"/admin/cdn/image/{located.pk}/history/")
    assert history.status_code == 200 and SENTINEL not in history.content.decode()

    from django.test import RequestFactory

    request = RequestFactory().get("/")
    request.user = _user("root")
    model_admin = admin.site._registry[Image]
    form = model_admin.get_form(request, located)
    assert not any(touches_private_field(name) for name in form.base_fields)
    with patch("stapel_cdn.tasks.process_image_async"), \
            patch("stapel_cdn.services.ImageProcessingService.process_image"):
        for action in model_admin.get_actions(request):
            answer = root.post(
                "/admin/cdn/image/",
                {"action": action, "_selected_action": [located.pk], "index": 0},
            )
            assert answer.status_code in (200, 302), action
            assert SENTINEL not in answer.content.decode(), action


class TestHasLocationFilter:
    def test_every_use_is_audited_once_per_value(self, audit):
        located, plain = _rows()
        root = _clients()["root"]
        rows = root.get("/admin/cdn/image/?has_location=yes").context["cl"].result_list
        assert [i.pk for i in rows] == [located.pk]
        events = [p for _, p in audit if p["event"] == "cdn.source_metadata_filtered"]
        root_user = _user("root")
        assert events == [{
            "event": "cdn.source_metadata_filtered", "user_id": str(root_user.pk),
            "filter": "has_location", "value": "yes",
        }]

    def test_without_the_permission_it_filters_nothing_and_records_nothing(self, audit):
        _rows()
        staff = _clients()["staff"]
        answer = staff.get("/admin/cdn/image/?has_location=yes")
        # Not offered: the parameter is an unknown lookup, the admin answers
        # with its error redirect, never a filtered list.
        assert answer.status_code == 302 and "e=1" in answer["Location"]
        assert [p for _, p in audit if p["event"] == "cdn.source_metadata_filtered"] == []

    def test_the_filter_itself_ignores_a_user_without_the_permission(self, audit):
        from django.test import RequestFactory

        from stapel_cdn.admin import HasLocationFilter

        located, plain = _rows()
        request = RequestFactory().get("/")
        request.user = _clients() and _user("staff")
        spec = HasLocationFilter(request, {"has_location": ["yes"]}, Image, None)
        assert sorted(i.pk for i in spec.queryset(request, Image.objects.all())) == sorted([located.pk, plain.pk])
        assert audit == []
