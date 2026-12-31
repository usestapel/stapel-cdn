"""What the admin links: a private object's files only for those
``PRIVATE_URL_AUDIENCE`` admits, a public object's for everyone who opens it."""
import re

import pytest
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from stapel_core.django.users.models import User

from stapel_cdn.models import Audio, File, Image, Video

pytestmark = pytest.mark.django_db
HASH = "a" * 64
KINDS = {"video": (Video, "clip.mp4"), "file": (File, "doc.pdf"), "audio": (Audio, "voice.mp3")}
MODELS = [*KINDS, "image"]


@pytest.fixture(autouse=True)
def site(tmp_path, settings):
    settings.MEDIA_ROOT = str(tmp_path / "media")
    settings.MEDIA_URL = "/media/"
    settings.STATIC_URL = "/static/"
    settings.ALLOWED_HOSTS = ["*"]
    settings.ROOT_URLCONF = "stapel_cdn.tests.urls_admin"
    settings.AUTHENTICATION_BACKENDS = ["django.contrib.auth.backends.ModelBackend"]
    settings.MIDDLEWARE = [
        "django.contrib.sessions.middleware.SessionMiddleware",
        "django.contrib.auth.middleware.AuthenticationMiddleware",
        "django.contrib.messages.middleware.MessageMiddleware",
    ]
    settings.TEMPLATES = [{
        "BACKEND": "django.template.backends.django.DjangoTemplates", "APP_DIRS": True,
        "OPTIONS": {"context_processors": [
            "django.template.context_processors.request",
            "django.contrib.auth.context_processors.auth",
            "django.contrib.messages.context_processors.messages",
        ]},
    }]


def person(name, *actions, superuser=False):
    user = User.objects.create_user(username=name, email=f"{name}@example.com", password="x")
    user.is_staff, user.is_superuser = True, superuser
    user.save()
    user.user_permissions.set(Permission.objects.filter(
        content_type__app_label="cdn", codename__in=[f"{a}_{m}" for a in actions for m in MODELS],
    ))
    return user


def stored(kind, uploader, tree="private/"):
    model, name = KINDS[kind]
    extra = {}
    if model is Video:
        extra = {"variant_480": f"{tree}video/{HASH}/480.mp4", "has_poster": True}
    return model.objects.create(
        file_hash=HASH, original=f"{tree}{kind}/{HASH}/{name}", original_filename=name,
        file_extension=name[-4:], original_size=10, uploaded_by=uploader, **extra,
    )


def pages(user, kind, row):
    """The list and the change page, and the addresses of files in them."""
    client = Client()
    client.force_login(user)
    base = f"/admin/cdn/{kind}/"
    answers = [client.get(base), client.get(f"{base}{row.pk}/change/")]
    assert [a.status_code for a in answers] == [200, 200]
    html = "".join(a.content.decode() for a in answers)
    return client, html, re.findall(r'[^"\'\s<>]*(?:/media/|private/)[^"\'\s<>]*', html)


@pytest.mark.parametrize("audience,admitted", [
    (None, False), ("owner", False), ("owner_and_staff", True), ("any", True),
])
@pytest.mark.parametrize("actions", [("view",), ("view", "change")], ids=["view", "change"])
@pytest.mark.parametrize("kind", KINDS)
def test_a_private_file_is_linked_for_those_the_setting_admits(settings, kind, actions, audience, admitted):
    settings.STAPEL_CDN = {} if audience is None else {"PRIVATE_URL_AUDIENCE": audience}
    row = stored(kind, person("uploader"))
    _, html, addresses = pages(person("staff", *actions), kind, row)
    signed = [a for a in addresses if "/media/signed/" in a]
    if admitted:
        # The original, and the variant of a video.
        assert len(set(signed)) >= (2 if kind == "video" else 1)
        assert "link withheld" not in html
    else:
        assert addresses == []
        assert "private (link withheld)" in html


@pytest.mark.parametrize("kind", KINDS)
def test_the_uploader_has_the_links_and_a_superuser_is_staff(kind):
    uploader = person("uploader", "view", "change")
    row = stored(kind, uploader)
    assert pages(uploader, kind, row)[2]
    assert pages(person("root", superuser=True), kind, row)[2] == []


@pytest.mark.parametrize("actions", [("view",), ("view", "change")], ids=["view", "change"])
@pytest.mark.parametrize("kind", KINDS)
def test_a_public_file_is_linked_for_everyone(kind, actions):
    row = stored(kind, person("uploader"), tree="")
    _, html, addresses = pages(person("staff", *actions), kind, row)
    assert f'href="/media/{kind}/{HASH}/{KINDS[kind][1]}"' in html
    assert kind != "video" or f'href="/media/video/{HASH}/480.mp4"' in html
    assert "link withheld" not in html and addresses


@pytest.mark.parametrize("kind", KINDS)
def test_the_page_without_links_saves_and_takes_a_replacement(kind):
    row = stored(kind, person("uploader"))
    name = row.original.name
    client, html, _ = pages(person("staff", "view", "change"), kind, row)
    assert re.search(r'<input type="file" name="original"[^>]*>', html)
    assert "required" not in re.search(r'<input type="file" name="original"[^>]*>', html).group(0)
    url = f"/admin/cdn/{kind}/{row.pk}/change/"
    assert client.post(url, {}).status_code == 302
    row.refresh_from_db()
    assert row.original.name == name and row.uploaded_by.username == "uploader"
    if kind == "video":
        assert row.variant_480.name == f"private/video/{HASH}/480.mp4"

    upload = SimpleUploadedFile(KINDS[kind][1], b"new bytes")
    assert client.post(url, {"original": upload}).status_code == 302
    row.refresh_from_db()
    with row.original.open() as saved:
        assert saved.read() == b"new bytes"


def test_a_refused_form_is_shown_without_links_too():
    row = stored("file", person("uploader"))
    client, _, _ = pages(person("staff", "view", "change"), "file", row)
    answer = client.post(f"/admin/cdn/file/{row.pk}/change/", {
        "original": SimpleUploadedFile("empty.pdf", b""),
    })
    html = answer.content.decode()
    assert answer.status_code == 200 and "errorlist" in html
    assert "/media/" not in html and "private/" not in html


def test_an_empty_variant_is_not_called_private():
    row = stored("video", person("uploader"))
    html = pages(person("staff", "view"), "video", row)[1]
    assert html.count("private (link withheld)") == 2  # the original and variant_480
    assert re.search(r"Variant 480:?</label>", html)


def test_a_protected_original_of_an_image_is_withheld_when_everything_is_read_only():
    row = Image.objects.create(
        file_hash=HASH, original=f"protected/avatar/{HASH}/o.jpg", original_filename="o.jpg",
        file_extension=".jpg", original_width=1, original_height=1, original_size=10,
        type="avatar", uploaded_by=person("uploader"),
    )
    html = pages(person("staff", "view"), "image", row)[1]
    assert "/media/signed/" not in html and "protected/" not in html
