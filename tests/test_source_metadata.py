"""Source metadata: read in the sanitiser child, bounded, admin-only, never served.

The original metadata of an upload (EXIF incl. GPS, XMP, IPTC) is kept on
``Image.source_metadata`` for operators. These tests pin the four promises:

* capture — the child extracts it, bounded (64 KiB), sanitised, binary blobs
  replaced by markers, convenience keys derived;
* boundary — ``validate_source_metadata`` drops whatever a hostile file (or a
  broken worker) produces that a JSONB column or the admin page cannot take;
* exposure — no serializer, endpoint, comm Function, contract document or
  stored file carries it (a walk over every surface, not a spot check);
* lifecycle — admin behind a permission, audited; erased with the row and
  with the owner; the strip command captures it for old originals first.
"""
import io
import json
import os
import struct
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from PIL import Image as PILImage

from stapel_cdn import geostrip
from stapel_cdn.models import Image
from stapel_cdn.source_metadata import META_CAP, has_location, validate_source_metadata
from stapel_cdn.tests.test_strip_location import (
    XMP,
    _exif,
    assert_no_location,
    jpeg_with_gps,
)

pytestmark = pytest.mark.django_db

SENTINEL = "SENTINEL-7f3a91"


@pytest.fixture(autouse=True)
def _media(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)
    settings.STAPEL_CDN = {
        "ASSET_TYPES": ("avatar", "product"),
        "STRIP_LOCATION_METADATA": True,
    }
    return tmp_path


def _user(name="u", **extra):
    from stapel_core.django.users.models import User

    user, _ = User.objects.get_or_create(username=name, defaults={"email": f"{name}@example.com", **extra})
    return user


def _make(data, name="p.jpg", user=None, **kw):
    with patch("stapel_cdn.tasks.process_image_async"):
        return Image.objects.create(
            file_hash=Image.calculate_file_hash(SimpleUploadedFile(name, data)),
            original=SimpleUploadedFile(name, data, content_type="image/x"),
            original_filename=name,
            file_extension=os.path.splitext(name)[1],
            type="avatar",
            uploaded_by=user or _user(),
            **kw,
        )


def _jpeg(size=(64, 48), exif=None, segments=b""):
    buf = io.BytesIO()
    PILImage.new("RGB", size, color=(10, 120, 200)).save(buf, "JPEG", exif=exif or _exif(orientation=1), quality=90)
    data = buf.getvalue()
    return data[:2] + segments + data[2:]


def _seg(marker, body):
    return b"\xff" + bytes([marker]) + struct.pack(">H", len(body) + 2) + body


def _iptc_segment(*datasets):
    iptc = b"".join(
        b"\x1c\x02" + bytes([num]) + struct.pack(">H", len(value)) + value for num, value in datasets
    )
    block = b"8BIM" + struct.pack(">H", 0x0404) + b"\x00\x00" + struct.pack(">I", len(iptc)) + iptc
    if len(iptc) % 2:
        block += b"\x00"
    return _seg(0xED, b"Photoshop 3.0\x00" + block)


def _sentinel_jpeg():
    exif = PILImage.Exif()
    exif[0x010F] = SENTINEL  # Make
    exif[0x0110] = "Model <b>X</b>"  # Model
    gps = exif.get_ifd(0x8825)
    gps[1], gps[2], gps[3], gps[4] = "N", (52.0, 31.0, 12.0), "E", (13.0, 24.0, 5.0)
    xmp = b"http://ns.adobe.com/xap/1.0/\x00" + XMP.replace(b"keep me", SENTINEL.encode())
    return _jpeg(exif=exif.tobytes(), segments=_seg(0xE1, xmp) + _iptc_segment((90, SENTINEL.encode())))


# ----------------------------------------------------------------- capture


@pytest.fixture
def location_kept(settings):
    """The host keeps the location in the copy (default: it does not)."""
    settings.STAPEL_CDN = {**settings.STAPEL_CDN, "PRESERVE_SOURCE_LOCATION": True}


class TestCapture:
    @pytest.mark.usefixtures("location_kept")
    def test_upload_keeps_metadata_on_the_row_and_none_in_the_file(self):
        image = _make(jpeg_with_gps(size=(64, 48)))
        meta = image.source_metadata
        assert meta["v"] == 1
        assert meta["derived"]["gps"] == {"lat": 52.52, "lon": 13.4013889}
        assert meta["derived"]["camera"] == {"make": "AcmeCam"}
        assert meta["exif"]["ifd0-Make"].startswith("AcmeCam")
        assert meta["iptc"]["90:City"] == "Berlin"
        assert "photoshop:City" in meta["xmp"]
        assert meta["blobs"]["exif-data"]["omitted"].endswith(" bytes")
        assert has_location(meta)
        assert_no_location(open(image.original.path, "rb").read(), "original")
        image.refresh_from_db()
        assert image.source_metadata == meta  # survived the JSON column

    def test_reencode_report_names_source_and_stored(self):
        image = _make(jpeg_with_gps(size=(64, 48)))
        report = image.reencode_report
        assert report["source"] == {"format": "jpeg", "width": 64, "height": 48, "bytes": report["source"]["bytes"]}
        assert report["stored"]["width"] == image.original_width
        assert report["stored"]["bytes"] == image.original_size
        assert report["stored"]["quality"] == 95
        assert report["downscaled"] is False and len(report["attempts"]) == 1

    def test_capture_time_and_offset_are_derived(self):
        exif = PILImage.Exif()
        exif.get_ifd(0x8769)[0x9003] = "2024:05:01 12:34:56"  # DateTimeOriginal
        exif.get_ifd(0x8769)[0x9011] = "+02:00"  # OffsetTimeOriginal
        meta = _make(_jpeg(exif=exif.tobytes())).source_metadata
        assert meta["derived"]["captured_at"] == "2024-05-01T12:34:56+02:00"
        assert not has_location(meta)

    def test_maker_note_is_replaced_by_a_size_marker(self):
        exif = PILImage.Exif()
        exif[0x010F] = "AcmeCam"
        exif.get_ifd(0x8769)[0x927C] = b"\x01\x02" * 2500  # MakerNote, 5000 bytes
        meta = _make(_jpeg(exif=exif.tobytes())).source_metadata
        assert meta["exif"]["ifd2-MakerNote"] == {"omitted": "5000 bytes"}

    @pytest.mark.usefixtures("location_kept")
    def test_xmp_gps_is_derived_when_exif_has_none(self):
        xmp = b"http://ns.adobe.com/xap/1.0/\x00" + XMP
        exif = PILImage.Exif()
        exif[0x010F] = "AcmeCam"
        meta = _make(_jpeg(exif=exif.tobytes(), segments=_seg(0xE1, xmp))).source_metadata
        assert meta["derived"]["gps"] == {"lat": 52.52, "lon": 13.4133333}

    def test_five_megabyte_xmp_is_bounded(self):
        buf = io.BytesIO()
        huge = b"<x:xmpmeta>" + b"A" * (5 * 1024 * 1024) + b"</x:xmpmeta>"
        PILImage.new("RGB", (32, 32)).save(buf, "WEBP", exif=_exif(orientation=1), xmp=huge)
        image = _make(buf.getvalue(), "x.webp")
        meta = image.source_metadata
        assert meta["xmp"] == {"omitted": f"{len(huge)} bytes"}
        assert len(json.dumps(meta).encode()) <= META_CAP

    def test_metadata_over_the_cap_is_cut_to_it(self):
        # 15 IPTC captions of 2000 non-ASCII characters: 60 KB in the file,
        # ~180 KB as escaped JSON. The largest values become markers.
        datasets = [(n, ("\u00e9" * 2000).encode()) for n in range(120, 135)]
        meta = _make(_jpeg(segments=_iptc_segment(*datasets))).source_metadata
        assert meta["truncated"] is True
        assert any(isinstance(v, dict) and "omitted" in v for v in meta["iptc"].values())
        assert len(json.dumps(meta).encode()) <= META_CAP

    @pytest.mark.usefixtures("location_kept")
    def test_nul_and_invalid_utf8_never_reach_the_row(self):
        exif = PILImage.Exif()
        exif[0x010F] = b"Ac\x00me\xff\xfeCam"
        exif[0x0110] = "Mo\x00del"
        segments = _iptc_segment((90, b"Ber\x00lin\xc3\x28"), (120, b"<script>alert(1)</script>"))
        meta = _make(_jpeg(exif=exif.tobytes(), segments=segments)).source_metadata
        text = json.dumps(meta, ensure_ascii=False)
        assert "\x00" not in text and "\\u0000" not in json.dumps(meta)
        text.encode("utf-8")  # no lone surrogates
        assert meta["iptc"]["120:Caption"] == "<script>alert(1)</script>"  # kept as text; escaped on render

    def test_setting_off_keeps_nothing(self, settings):
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "PRESERVE_SOURCE_METADATA": False}
        image = _make(jpeg_with_gps(size=(64, 48)))
        assert image.source_metadata is None
        assert image.reencode_report is not None  # the re-encode report is not personal data

    def test_an_image_without_metadata_is_recorded_as_captured_and_empty(self):
        buf = io.BytesIO()
        PILImage.new("RGB", (16, 16)).save(buf, "PNG")
        assert _make(buf.getvalue(), "plain.png").source_metadata == {"v": 1}


# ---------------------------------------------------------------- boundary


class TestBoundary:
    """What the parent accepts from the child — and from anything posing as it."""

    @pytest.mark.parametrize("raw", [
        b"[" * 200_000 + b"]" * 200_000,  # deep nesting: RecursionError, not a crash
        json.dumps({"v": 1, "exif": {"a": {"b": {"c": "d"}}}}).encode(),  # nested value
        json.dumps({"v": 1, "unknown": "x"}).encode(),  # extra key
        json.dumps({"v": 2}).encode(),  # unknown version
        b"\xff\xfe not json",  # invalid UTF-8
        b"{" + b'"x":' * 10 + b"}",  # garbage
        json.dumps({"v": 1, "xmp": "A" * (5 * 1024 * 1024)}).encode(),  # 5 MB
        json.dumps({"v": 1, "derived": {"gps": {"lat": 91, "lon": 0}}}).encode(),
        json.dumps({"v": 1, "derived": {"gps": {"lat": float("nan"), "lon": 0}}}).encode(),
        json.dumps({"v": 1, "exif": {f"k{i}": "x" * 2000 for i in range(60)}}).encode(),  # > 64 KiB
    ])
    def test_hostile_documents_are_dropped_with_a_warning(self, raw, caplog):
        with caplog.at_level("WARNING", logger="stapel_cdn.source_metadata"):
            assert validate_source_metadata(raw) is None
        assert any("source metadata dropped" in r.getMessage() for r in caplog.records)

    def test_strings_are_cleaned_not_dropped(self):
        raw = '{"v": 1, "exif": {"ifd0-Make": "Ac\\u0000me\\ud800\\u0007"}, "comments": {"k\\u0000": "v"}}'
        out = validate_source_metadata(raw)
        assert out == {"v": 1, "exif": {"ifd0-Make": "Acme?"}, "comments": {"k": "v"}}

    def test_a_worker_returning_hostile_metadata_still_stores_the_image(self, settings, tmp_path):
        """A broken or subverted child: its image is used, its metadata is not."""
        script = tmp_path / "fakepy"
        meta = b'{"v": 1, "exif": {"a": {"deep": "x"}}}'
        body = jpeg_with_gps(size=(8, 8))
        clean = geostrip.sanitize_image(body)  # a real clean image to hand back
        payload = tmp_path / "out.bin"
        header = json.dumps({"ext": ".jpg", "w": clean.width, "h": clean.height, "meta_bytes": len(meta)}).encode()
        payload.write_bytes(header + b"\n" + meta + clean.data)
        script.write_text(f"#!/bin/sh\ncat >/dev/null; cat {payload}\n")
        script.chmod(0o755)
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "SANITIZE_PYTHON": str(script)}
        out = geostrip.sanitize_image(body)
        assert out.data == clean.data and out.source_metadata is None and out.report is None


# --------------------------------------------------------------- exposure


def _serializer_classes():
    import importlib
    import pkgutil

    from rest_framework import serializers

    import stapel_cdn

    for info in pkgutil.iter_modules(stapel_cdn.__path__, "stapel_cdn."):
        if info.name.endswith((".tests", "._sanitize_worker", ".conftest", ".pytest_plugin")):
            continue
        try:
            importlib.import_module(info.name)
        except Exception:  # an optional dependency; its classes are not public here
            continue
    seen, stack = set(), [serializers.BaseSerializer]
    while stack:
        cls = stack.pop()
        for sub in cls.__subclasses__():
            if sub not in seen:
                seen.add(sub)
                stack.append(sub)
    return sorted(
        (c for c in seen if c.__module__.startswith("stapel_cdn.") and ".tests" not in c.__module__),
        key=lambda c: f"{c.__module__}.{c.__qualname__}",
    )


def _leaking_fields(serializer_cls, private=Image.PRIVATE_FIELDS):
    """Names/sources of ``serializer_cls``'s fields (recursively) that are private."""
    from rest_framework import serializers

    meta = getattr(serializer_cls, "Meta", None)
    if getattr(meta, "model", None) is Image and getattr(meta, "fields", None) == "__all__":
        excluded = set(getattr(meta, "exclude", ()) or ())
        return [f for f in private if f not in excluded]
    try:
        instance = serializer_cls()
        fields = instance.fields
    except Exception:
        return []
    found = []
    for name, field in fields.items():
        source = getattr(field, "source", None) or name
        if name in private or source.split(".")[0] in private:
            found.append(name)
        child = getattr(field, "child", None) or field
        if isinstance(child, serializers.BaseSerializer):
            found += [f"{name}.{n}" for n in _leaking_fields(type(child), private)]
    return found


class TestNeverServed:
    def test_the_walker_sees_a_leak(self):
        """Inversion: a serializer that exposes the field is caught."""
        from rest_framework import serializers

        class Leaky(serializers.ModelSerializer):
            class Meta:
                model = Image
                fields = ["file_hash", "source_metadata"]

        class AllOfIt(serializers.ModelSerializer):
            class Meta:
                model = Image
                fields = "__all__"

        class Renamed(serializers.Serializer):
            meta = serializers.JSONField(source="source_metadata")

        assert _leaking_fields(Leaky) == ["source_metadata"]
        assert _leaking_fields(AllOfIt) == ["source_metadata"]
        assert _leaking_fields(Renamed) == ["meta"]

    def test_no_serializer_of_the_package_carries_it(self):
        classes = _serializer_classes()
        assert len(classes) >= 15, [c.__name__ for c in classes]  # the walk saw the package
        leaks = {c.__qualname__: _leaking_fields(c) for c in classes}
        assert {k: v for k, v in leaks.items() if v} == {}

    def test_no_contract_document_names_it(self):
        docs = os.path.join(os.path.dirname(os.path.dirname(__file__)), "docs")
        for name in ("schema.json", "schema.v2.json", "flows.json", "capabilities.json", "llms.txt"):
            path = os.path.join(docs, name)
            if os.path.exists(path):
                assert "source_metadata" not in open(path, encoding="utf-8").read(), name

    def test_every_endpoint_and_function_answers_without_it(self, settings):
        """Upload a real file whose metadata carries a sentinel; walk every URL
        of the package (GET and POST, as owner and as superuser), every comm
        Function and the stored files; the sentinel appears in none of them."""
        from django.urls import URLPattern, URLResolver
        from rest_framework.test import APIClient
        from stapel_core.comm import call
        from stapel_core.comm.functions import function_registry

        from stapel_cdn import protected, urls_v1

        owner = _user("owner")
        staff = _user("root", is_staff=True, is_superuser=True)
        client = APIClient()
        client.force_authenticate(owner)
        with patch("stapel_cdn.tasks.process_image_async"):
            response = client.post(
                "/cdn/api/v1/upload/avatar/",
                {"file": SimpleUploadedFile("s.jpg", _sentinel_jpeg(), content_type="image/jpeg")},
                format="multipart",
            )
        assert response.status_code == 201, response.content
        image = Image.objects.get()
        assert SENTINEL in json.dumps(image.source_metadata)  # the subject exists
        from stapel_cdn.services import ImageProcessingService

        ImageProcessingService.process_image(image)
        ref = f"avatar/{image.file_hash}"
        kwargs = {
            "image_type": "avatar",
            "file_hash": image.file_hash,
            "token": protected.signed_url(image.original.name).rstrip("/").rsplit("/", 1)[-1],
        }
        bodies = {"refs": [ref], "file_hash": image.file_hash, "type": "avatar", "ref": ref}

        walked = []
        sentinel = SENTINEL.encode()
        for pattern in urls_v1.urlpatterns:
            assert isinstance(pattern, URLPattern) and not isinstance(pattern, URLResolver)
            route = str(pattern.pattern)
            path = "/cdn/api/v1/" + route
            for key, value in kwargs.items():
                path = path.replace(f"<str:{key}>", value)
            assert "<" not in path, route
            for who in (owner, staff):
                client.force_authenticate(who)
                for method in ("get", "post"):
                    answer = getattr(client, method)(
                        path, bodies if method == "post" else {"file_hash": image.file_hash},
                        format="json" if method == "post" else None,
                    )
                    body = b"".join(answer.streaming_content) if answer.streaming else answer.content
                    assert sentinel not in body, (method, path, who.username)
                    walked.append((method, route, answer.status_code))
        assert {r for _, r, _ in walked} == {str(p.pattern) for p in urls_v1.urlpatterns}
        assert any(code == 200 for _, _, code in walked)

        names = [n for n in function_registry.names() if n.startswith("cdn.")]
        assert len(names) >= 6, names
        payloads = [
            {"ref": ref}, {"refs": [ref]}, {"refs": [ref], "owner_id": str(owner.pk)},
            {"service": "t", "entity_type": "e", "entity_id": "1", "old_hashes": [], "new_hashes": []},
        ]
        for name in names:
            if name == "cdn.import_from_url":
                continue  # writes; covered below with its own sentinel
            for payload in payloads:
                try:
                    result = call(name, payload)
                except Exception:
                    continue
                assert SENTINEL not in json.dumps(result, default=str), name

        for root, _, files in os.walk(settings.MEDIA_ROOT):
            for name in files:
                with open(os.path.join(root, name), "rb") as handle:
                    assert sentinel not in handle.read(), name


# -------------------------------------------------------------- the admin


@pytest.fixture
def audit(settings):
    lines = []
    settings.STAPEL_ACCESS = {"AUDIT_SINK": lambda stream, payload, **kw: lines.append((stream, payload))}
    from stapel_core.access.conf import access_settings

    access_settings.reload()
    yield lines
    access_settings.reload()


@pytest.fixture
def admin_site(settings):
    """The real admin, as a host mounts it: templates, sessions, messages."""
    settings.ROOT_URLCONF = "stapel_cdn.tests.urls_admin"
    settings.MIDDLEWARE = [
        "django.contrib.sessions.middleware.SessionMiddleware",
        "django.middleware.common.CommonMiddleware",
        "django.middleware.csrf.CsrfViewMiddleware",
        "django.contrib.auth.middleware.AuthenticationMiddleware",
        "django.contrib.messages.middleware.MessageMiddleware",
    ]
    settings.TEMPLATES = [{
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "APP_DIRS": True,
        "OPTIONS": {"context_processors": [
            "django.template.context_processors.request",
            "django.contrib.auth.context_processors.auth",
            "django.contrib.messages.context_processors.messages",
        ]},
    }]


@pytest.mark.usefixtures("admin_site")
class TestAdmin:
    def _client(self, user):
        from django.test import Client

        client = Client()
        client.force_login(user)
        return client

    def _change_page(self, user, image):
        return self._client(user).get(f"/admin/cdn/image/{image.pk}/change/")

    @pytest.mark.usefixtures("location_kept")
    def test_superuser_sees_it_escaped_and_the_view_is_audited(self, audit):
        image = _make(_sentinel_jpeg())
        root = _user("root", is_staff=True, is_superuser=True)
        page = self._change_page(root, image)
        assert page.status_code == 200
        html = page.content.decode()
        assert SENTINEL in html and "52.52" in html
        assert "Model &lt;b&gt;X&lt;/b&gt;" in html and "Model <b>X</b>" not in html
        assert audit == [("audit", {
            "event": "cdn.source_metadata_viewed", "user_id": str(root.pk),
            "image_id": str(image.pk), "file_hash": image.file_hash, "has_location": True,
        })]

    def test_staff_without_the_permission_sees_nothing(self, audit):
        from django.contrib.auth.models import Permission

        image = _make(_sentinel_jpeg())
        staff = _user("staff", is_staff=True)
        staff.user_permissions.add(Permission.objects.get(codename="view_image"))
        page = self._change_page(staff, image)
        assert page.status_code == 200
        assert SENTINEL not in page.content.decode()
        assert "Re-encode report" in page.content.decode()
        assert audit == []
        changelist = self._client(staff).get("/admin/cdn/image/")
        assert "has_location" not in changelist.content.decode()

    def test_the_dedicated_permission_grants_it(self, audit):
        from django.contrib.auth.models import Permission

        image = _make(_sentinel_jpeg())
        staff = _user("auditor", is_staff=True)
        staff.user_permissions.add(
            Permission.objects.get(codename="view_image"),
            Permission.objects.get(codename="view_image_source_metadata"),
        )
        assert SENTINEL in self._change_page(staff, image).content.decode()
        assert len(audit) == 1

    @pytest.mark.usefixtures("location_kept")
    def test_has_location_filter_and_no_search_over_it(self, audit):
        from stapel_cdn.admin import ImageAdmin

        located = _make(_sentinel_jpeg(), "a.jpg")
        buf = io.BytesIO()
        PILImage.new("RGB", (8, 8)).save(buf, "PNG")
        plain = _make(buf.getvalue(), "b.png")
        root = _user("root", is_staff=True, is_superuser=True)
        client = self._client(root)
        yes = client.get("/admin/cdn/image/?has_location=yes").context["cl"].result_list
        no = client.get("/admin/cdn/image/?has_location=no").context["cl"].result_list
        assert [i.pk for i in yes] == [located.pk] and [i.pk for i in no] == [plain.pk]
        assert not any("source_metadata" in f for f in ImageAdmin.search_fields)
        found = client.get(f"/admin/cdn/image/?q={SENTINEL}").context["cl"].result_list
        assert list(found) == []

    def test_a_sink_outage_never_breaks_the_page(self, settings):
        def broken(*a, **k):
            raise RuntimeError("sink down")

        settings.STAPEL_ACCESS = {"AUDIT_SINK": broken}
        from stapel_core.access.conf import access_settings

        access_settings.reload()
        try:
            image = _make(_sentinel_jpeg())
            root = _user("root", is_staff=True, is_superuser=True)
            assert self._change_page(root, image).status_code == 200
        finally:
            access_settings.reload()


# ------------------------------------------------------ retention and GDPR


class TestErasure:
    def test_deleting_the_row_takes_it(self):
        image = _make(jpeg_with_gps(size=(32, 24)))
        pk = image.pk
        image.delete()
        assert not Image.objects.filter(pk=pk).exists()

    def test_owner_erasure_destroys_unreferenced_and_clears_retained(self, settings):
        from stapel_cdn import erasure

        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "ERASURE_RETAINED_REFS": ["shop/product"]}
        user = _user("subject")
        orphan = _make(jpeg_with_gps(size=(32, 24)), "o.jpg", user=user)
        held = _make(jpeg_with_gps(size=(40, 30)), "h.jpg", user=user)
        Image.objects.filter(pk=held.pk).update(refs=["shop/product/1"])
        assert held.source_metadata and orphan.source_metadata

        counts = erasure.erase("account", user.pk)

        assert (counts["objects_removed"], counts["objects_retained"]) == (1, 1)
        assert not Image.objects.filter(pk=orphan.pk).exists()
        held.refresh_from_db()
        assert held.uploaded_by_id is None
        assert held.source_metadata is None  # the place it was taken goes with the owner
        assert held.reencode_report is not None

    def test_file_erasure_takes_every_row(self):
        from stapel_cdn import erasure

        image = _make(jpeg_with_gps(size=(32, 24)))
        erasure.erase("file", f"avatar/{image.file_hash}")
        assert not Image.objects.filter(file_hash=image.file_hash).exists()

    # A user deleted outside the GDPR protocol: uploaded_by is SET_NULL, so
    # without the pre_delete receiver the row would keep the GPS with no owner
    # for any later erasure to find.

    def test_deleting_a_user_directly_clears_private_fields_first(self):
        user, other = _user("direct"), _user("bystander")
        mine = _make(jpeg_with_gps(size=(32, 24)), "m.jpg", user=user)
        theirs = _make(jpeg_with_gps(size=(40, 30)), "t.jpg", user=other)
        assert mine.source_metadata and theirs.source_metadata

        user.delete()

        mine.refresh_from_db()
        assert mine.uploaded_by_id is None
        assert mine.source_metadata is None
        assert mine.reencode_report is not None  # not personal data, kept
        theirs.refresh_from_db()
        assert theirs.source_metadata is not None

    def test_a_queryset_delete_sends_pre_delete_per_user_and_clears_each(self):
        from django.db.models.signals import pre_delete
        from stapel_core.django.users.models import User

        a, b, keep = _user("bulk-a"), _user("bulk-b"), _user("bulk-keep")
        rows = [_make(jpeg_with_gps(size=(32 + i, 24)), f"{i}.jpg", user=u) for i, u in enumerate((a, b, keep))]
        seen = []

        def spy(sender, instance, **kwargs):
            seen.append(instance.pk)

        pre_delete.connect(spy, sender=User, dispatch_uid="test-spy")
        try:
            User.objects.filter(pk__in=[a.pk, b.pk]).delete()
        finally:
            pre_delete.disconnect(sender=User, dispatch_uid="test-spy")

        assert sorted(seen) == sorted([a.pk, b.pk])  # Django sends it per object
        for row in rows:
            row.refresh_from_db()
        assert [r.source_metadata is None for r in rows] == [True, True, False]

    def test_every_media_model_with_private_fields_is_cleared(self):
        from stapel_cdn import erasure

        with_private = [m for m in erasure.media_models() if getattr(m, "PRIVATE_FIELDS", ())]
        assert Image in with_private
        user = _user("helper")
        image = _make(jpeg_with_gps(size=(32, 24)), user=user)
        assert erasure.clear_private_fields_of_owner(user.pk) == 1
        image.refresh_from_db()
        assert image.source_metadata is None and image.uploaded_by_id == user.pk
        assert erasure.clear_private_fields_of_owner(user.pk) == 0  # idempotent

    def test_the_receiver_is_per_user_class_never_global(self):
        # A sender=None pre_delete receiver would disable fast deletes for
        # every model of the host.
        from django.contrib.auth import get_user_model
        from django.db.models.signals import pre_delete

        keys = [
            key for key, *_ in pre_delete.receivers
            if isinstance(key[0], str) and key[0].startswith("stapel_cdn.clear_private_fields")
        ]
        assert keys
        assert {sender_id for _, sender_id in keys} == {id(get_user_model())}

    @pytest.mark.usefixtures("location_kept")
    def test_the_subjects_export_carries_it(self, tmp_path):
        from stapel_cdn.gdpr import CDNGDPRProvider

        user = _user("exporter")
        _make(jpeg_with_gps(size=(32, 24)), user=user)
        exported = CDNGDPRProvider().export(user.pk)
        assert exported["images"][0]["source_metadata"]["derived"]["gps"]["lat"] == 52.52
        CDNGDPRProvider().export_to_staging(user.pk, tmp_path / "x")
        index = json.loads((tmp_path / "x" / "media_index.json").read_text())
        assert index["images"][0]["source_metadata"]["iptc"]["90:City"] == "Berlin"


# ------------------------------------------------ the strip command (old files)


def _legacy(data, name):
    from django.conf import settings as dj

    saved = dict(dj.STAPEL_CDN)
    dj.STAPEL_CDN = {**saved, "STRIP_LOCATION_METADATA": False}
    try:
        return _make(data, name)
    finally:
        dj.STAPEL_CDN = saved


class TestStripCommandCaptures:
    def _run(self, *args):
        out = StringIO()
        call_command("cdn_strip_location_metadata", *args, stdout=out, stderr=StringIO())
        return out.getvalue()

    @pytest.mark.usefixtures("location_kept")
    def test_dry_run_counts_then_capture_then_idempotent(self, django_capture_on_commit_callbacks):
        old = _legacy(jpeg_with_gps(size=(64, 48)), "old.jpg")
        assert old.source_metadata is None

        assert "would capture source metadata for 1 row(s)" in self._run("--dry-run")
        old.refresh_from_db()
        assert old.source_metadata is None  # dry run wrote nothing

        with django_capture_on_commit_callbacks(execute=True):
            assert "captured source metadata for 1 row(s)" in self._run()
        old.refresh_from_db()
        assert old.source_metadata["derived"]["gps"]["lat"] == 52.52
        assert old.reencode_report["stored"]["format"] == "jpg"
        assert_no_location(open(old.original.path, "rb").read(), "stripped")
        captured = old.source_metadata

        assert "captured source metadata for 0 row(s)" in self._run()
        old.refresh_from_db()
        assert old.source_metadata == captured

    @pytest.mark.usefixtures("location_kept")
    def test_captured_metadata_survives_a_failed_rewrite(self):
        old = _legacy(jpeg_with_gps(size=(64, 48)), "old.jpg")
        with patch(
            "stapel_cdn.management.commands.cdn_strip_location_metadata.Command._rerender",
            side_effect=RuntimeError("disk full"),
        ):
            assert "1 failed" in self._run()
        old.refresh_from_db()
        assert old.source_metadata["iptc"]["90:City"] == "Berlin"  # committed before the rewrite

    def test_existing_metadata_is_never_overwritten(self):
        old = _legacy(jpeg_with_gps(size=(64, 48)), "old.jpg")
        Image.objects.filter(pk=old.pk).update(source_metadata={"v": 1, "comments": {"k": "mine"}})
        self._run()
        old.refresh_from_db()
        assert old.source_metadata == {"v": 1, "comments": {"k": "mine"}}

    def test_setting_off_captures_nothing(self, settings):
        old = _legacy(jpeg_with_gps(size=(64, 48)), "old.jpg")
        settings.STAPEL_CDN = {**settings.STAPEL_CDN, "PRESERVE_SOURCE_METADATA": False}
        assert "captured source metadata for 0 row(s)" in self._run()
        old.refresh_from_db()
        assert old.source_metadata is None
