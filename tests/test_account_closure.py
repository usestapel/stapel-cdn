"""An account closure deletes nothing until it becomes an erasure.

A closure starts with a grace period in which it can be cancelled. The uploads
here come through the upload endpoints, the renditions out of the real pipeline,
and the events reach whatever is subscribed.
"""
import json
import os
import re
from datetime import timedelta
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.core.checks import run_checks
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import Http404
from django.test import RequestFactory
from django.utils import timezone
from django.views.static import serve
from PIL import Image as PILImage
from rest_framework.test import APIClient
from stapel_core.bus import Event
from stapel_core.comm import action_registry
from stapel_core.comm.actions import deliver

from stapel_cdn.collection import collect_released
from stapel_cdn.conf import cdn_settings
from stapel_cdn.gdpr import CDNGDPRProvider
from stapel_cdn.models import Audio, File, Image, PendingErasure, Video
from stapel_cdn.renditions import derived_dirs
from stapel_cdn.services import ImageProcessingService, media_ref, sweep_unclaimed
from stapel_cdn.tests.test_collection import age, claim, exists, files_under, release, user
from stapel_cdn.tests.test_marks import ask, commit, receipts  # noqa: F401
from stapel_cdn.tests.test_storage_identity import (  # noqa: F401
    _fresh_process, elsewhere, served,
)

pytest.importorskip("pyvips")

pytestmark = pytest.mark.django_db

INITIATED, CANCELLED = "user.deletion_initiated", "user.deletion_cancelled"
GRACE = timedelta(days=30)


def _picture(color, fmt="JPEG"):
    buf = BytesIO()
    PILImage.new("RGB", (900, 600), color).save(buf, format=fmt)
    return buf.getvalue()


#: name: (model, endpoint, file name, content type, bytes)
UPLOADS = {
    "image": (Image, "images/product/upload/", "photo.jpg", "image/jpeg", _picture("red")),
    "avatar": (Image, "upload/avatar/", "me.jpg", "image/jpeg", _picture("green")),
    "avatar in use": (Image, "upload/avatar/", "me2.jpg", "image/jpeg", _picture("blue")),
    "video": (Video, "upload/video/", "clip.mp4", "video/mp4", b"\0\0\0\x18ftypmp42" + b"\0" * 64),
    "document": (File, "upload/file/", "contract.pdf", "application/pdf", b"%PDF-1.4 contract"),
    "voice": (Audio, "upload/audio/", "voice.webm", "audio/webm", b"\x1a\x45\xdf\xa3" + b"\0" * 64),
}
UNREFERENCED = [name for name in UPLOADS if name != "avatar in use"]


def _client(owner=None):
    client = APIClient()
    if owner is not None:
        client.force_authenticate(user=owner)
    return client


def upload(owner, name):
    model, url, filename, content_type, data = UPLOADS[name]
    before = set(model.objects.values_list("pk", flat=True))
    with patch("stapel_cdn.probes.probe_media", return_value={
        "width": 640, "height": 360, "duration_ms": 1000,
    }), patch("stapel_cdn.probes.extract_poster_png", return_value=_picture("gray", "PNG")):
        response = _client(owner).post(
            f"/cdn/api/v1/{url}",
            {"file": SimpleUploadedFile(filename, data, content_type=content_type)},
            format="multipart",
        )
    assert response.status_code == 201, response.content
    row = model.objects.exclude(pk__in=before).get()
    assert row.uploaded_by_id == owner.pk and row.refs == []
    if model is Image:
        ImageProcessingService.process_image(row)
    return model.objects.get(pk=row.pk)


def upload_all(owner):
    rows = {name: upload(owner, name) for name in UPLOADS}
    claim(media_ref(rows["avatar in use"]))
    return rows


def _get(url):
    """What an anonymous reader gets: a signed link from the application, any
    other path from the web server over MEDIA_ROOT."""
    from django.conf import settings

    if "/media/signed/" in url:
        response = _client().get(url)
    else:
        try:
            response = serve(
                RequestFactory().get(url), url.split(settings.MEDIA_URL, 1)[1],
                document_root=settings.MEDIA_ROOT,
            )
        except Http404:
            return 404, b""
    streaming = getattr(response, "streaming", False)
    return response.status_code, b"".join(response) if streaming else response.content


def answers(rows, root, owner):
    """Per upload: its row, the bytes at its URL and at those of every derived
    file, and what the describe endpoint says to its owner."""
    from django.conf import settings

    found = {}
    for name, row in rows.items():
        row = type(row).objects.get(pk=row.pk)
        described = _client(owner).post(
            "/cdn/api/v1/describe/", {"refs": [media_ref(row)]}, format="json",
        )
        assert described.status_code == 200, described.content
        body = described.json()
        assert body["missing"] == [], body
        derived = {
            path: _get(settings.MEDIA_URL + path)
            for directory in derived_dirs(row)
            for path in (os.path.join(directory, f) for f in files_under(root / directory))
            if path != row.original.name
        }
        found[name] = {
            "row": (row.uploaded_by_id, row.refs, row.unreferenced_since, row.deleting_since),
            "original": _get(row.original.url),
            "derived": derived,
            # A signed link is minted anew for every answer.
            "described": re.sub(r"/media/signed/[^\"/]+/", "/signed/", json.dumps(body["items"])),
        }
    return found


def deliver_event(event_type, owner_id, **payload):
    deliver(Event(
        event_type=event_type, service="gdpr",
        payload={"user_id": str(owner_id), "trigger": "manual", **payload},
    ))


def start_closure(owner):
    """What stapel-gdpr does: the account is deactivated, the event goes out."""
    owner.is_active = False
    owner.save(update_fields=["is_active"])
    deliver_event(INITIATED, owner.pk, grace_ends_at=(timezone.now() + GRACE).isoformat())


def cancel_closure(owner):
    owner.is_active = True
    owner.save(update_fields=["is_active"])
    deliver_event(CANCELLED, owner.pk, cancelled_at=timezone.now().isoformat())


class TestCancelled:
    def test_every_upload_is_there_and_served_as_before(self, served, commit):  # noqa: F811
        owner = user()
        rows = upload_all(owner)
        before, files = answers(rows, served, owner), files_under(served)
        for name in rows:
            assert before[name]["original"] == (200, UPLOADS[name][4])
        for name in ("image", "avatar", "avatar in use", "video"):
            assert before[name]["derived"], name
            assert all(code == 200 and body for code, body in before[name]["derived"].values())

        commit(start_closure, owner)
        assert files_under(served) == files
        assert answers(rows, served, owner) == before

        commit(cancel_closure, owner)
        assert files_under(served) == files
        assert answers(rows, served, owner) == before

    def test_an_upload_can_be_used_after_it(self, served, commit):  # noqa: F811
        owner = user()
        row = upload(owner, "avatar")
        commit(start_closure, owner)
        commit(cancel_closure, owner)
        claim(media_ref(row))
        row.refresh_from_db()
        assert row.refs and row.unreferenced_since is None


class TestErased:
    def test_unreferenced_uploads_go_with_every_file(self, served, commit, receipts):  # noqa: F811
        owner = user()
        rows = [upload(owner, name) for name in UNREFERENCED]
        commit(start_closure, owner)
        assert all(exists(r) for r in rows) and receipts() == []

        commit(ask, owner)
        assert not any(exists(r) for r in rows) and files_under(served) == []
        (receipt,) = receipts()
        assert receipt["counts"] == {
            "objects_removed": len(rows), "objects_anonymized": 0, "objects_retained": 0,
        }

    def test_in_one_process_with_the_orchestrator(self, served, commit):  # noqa: F811
        owner = user()
        rows = [upload(owner, name) for name in UNREFERENCED]
        commit(start_closure, owner)
        assert CDNGDPRProvider().delete(owner.pk)["objects_removed"] == len(rows)
        assert not any(exists(r) for r in rows) and files_under(served) == []

    def test_no_receipt_while_one_is_in_use(self, served, commit, receipts):  # noqa: F811
        owner = user()
        rows = upload_all(owner)
        in_use = rows.pop("avatar in use")
        commit(start_closure, owner)
        commit(ask, owner)
        assert not any(exists(r) for r in rows.values())
        assert exists(in_use) and receipts() == []
        commit(release, media_ref(in_use))
        assert not exists(in_use) and files_under(served) == []
        (receipt,) = receipts()
        assert receipt["counts"]["objects_removed"] == len(UPLOADS)

    def test_not_in_a_process_without_the_storage(
        self, served, elsewhere, commit, receipts,  # noqa: F811
    ):
        owner = user()
        rows = [upload(owner, name) for name in UNREFERENCED]
        files = files_under(served)
        elsewhere()
        commit(start_closure, owner)
        commit(ask, owner)
        assert all(exists(r) for r in rows) and files_under(served) == files
        assert receipts() == [] and PendingErasure.objects.count() == 1

        elsewhere(back=True)
        commit(collect_released)
        assert not any(exists(r) for r in rows) and files_under(served) == []
        (receipt,) = receipts()
        assert receipt["counts"]["objects_removed"] == len(rows)


class TestTheEvents:
    @pytest.mark.parametrize("event_type", [INITIATED, CANCELLED])
    def test_are_acknowledged_however_often_they_come(self, served, commit, event_type):  # noqa: F811
        """``deliver`` raises when a subscriber fails, and the outbox then sends
        the event again."""
        assert any(
            h.__module__ == "stapel_cdn.actions" for h in action_registry.handlers(event_type)
        )
        owner = user()
        row = upload(owner, "document")
        for owner_id in (owner.pk, owner.pk, uuid4(), "not-an-id", ""):
            commit(deliver_event, event_type, owner_id)
        assert exists(row) and files_under(served)

    def test_nothing_is_sent_in_answer(self, served, commit):  # noqa: F811
        owner = user()
        upload(owner, "document")
        with patch("stapel_core.comm.emit") as emit:
            commit(start_closure, owner)
            commit(cancel_closure, owner)
        emit.assert_not_called()

    def test_the_pair_check_is_answered(self):
        assert run_checks(tags=["stapel_lifecycle"]) == []


class TestTheCollectors:
    """They do not ask whether the owner is closing the account."""

    def _pair(self, name="document"):
        closing, staying = user("closing"), user("staying")
        return closing, upload(closing, name), upload(staying, name)

    def test_the_sweep_applies_the_same_ttl(self, served, commit):  # noqa: F811
        closing, theirs, other = self._pair()
        kept = upload(closing, "avatar in use")
        claim(media_ref(kept))
        commit(start_closure, closing)
        ttl = cdn_settings.UNCLAIMED_TTL_HOURS
        assert timedelta(hours=ttl) < GRACE

        for row in (theirs, other):
            age(row, ttl - 1)
        commit(sweep_unclaimed)
        assert exists(theirs) and exists(other)

        for row in (theirs, other):
            age(row, ttl + 1)
        commit(sweep_unclaimed)
        assert not exists(theirs) and not exists(other)
        assert exists(kept)

    def test_without_the_sweep_an_upload_waits_for_the_erasure(self, served, commit):  # noqa: F811
        closing, theirs, _other = self._pair()
        commit(start_closure, closing)
        age(theirs, GRACE.days * 24)
        commit(collect_released)
        assert exists(theirs)

    def test_a_released_upload_goes_after_its_own_ttl(self, served, commit):  # noqa: F811
        closing, theirs, _other = self._pair()
        claim(media_ref(theirs))
        release(media_ref(theirs))
        commit(start_closure, closing)
        ttl = cdn_settings.RELEASED_TTL_HOURS
        assert timedelta(hours=ttl) < GRACE

        age(theirs, ttl - 1)
        commit(collect_released)
        assert exists(theirs)
        age(theirs, ttl + 1)
        commit(collect_released)
        assert not exists(theirs)
