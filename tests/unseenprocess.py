"""One process of a host, for ``test_video_unseen_storage.py``: runs the steps of its
command line and prints what is where. ``DEFAULT_AT``: the directory of its default storage."""
import json
import os
import sys
from unittest import mock

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage, Storage


class Objects(Storage):
    """An object storage: no paths; its objects are files, so that processes share them."""

    def __init__(self):
        self.files = FileSystemStorage(location=os.environ["DEFAULT_AT"])

    def _open(self, name, mode="rb"):
        with self.files.open(name) as content:
            return ContentFile(content.read(), name=name)

    def _save(self, name, content):
        return self.files.save(name, content)

    def exists(self, name):
        return self.files.exists(name)

    def delete(self, name):
        self.files.delete(name)

    def size(self, name):
        return self.files.size(name)

    def url(self, name):
        return f"https://bucket.example/{name}"


def main(steps):
    from stapel_cdn._codegen_settings import settings_kwargs

    base = os.environ["BASE"]
    at = {"BACKEND": "django.core.files.storage.FileSystemStorage",
          "OPTIONS": {"location": os.environ["DEFAULT_AT"], "base_url": "/second/"}}
    if os.environ["KIND"] == "bucket":
        at = {"BACKEND": "stapel_cdn.tests.unseenprocess.Objects"}
    kwargs = settings_kwargs()
    kwargs.update(
        SECRET_KEY="k" * 60, JWT_SECRET_KEY="j" * 60,
        MEDIA_ROOT=f"{base}/media", MEDIA_URL="/media/", ALLOWED_HOSTS=["*"],
        ROOT_URLCONF="stapel_cdn.tests.urls", STORAGES={"default": at, "staticfiles": at},
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": f"{base}/db"}},
    )
    settings.configure(**kwargs)
    import django
    from celery import Celery

    app = Celery("host")
    app.set_default()
    app.conf.update(task_always_eager=True)
    django.setup()
    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.core.management import call_command
    from rest_framework.test import APIClient
    from stapel_core.comm import call
    from stapel_core.django.users.models import User

    from stapel_cdn import collection, erasure, tasks, video_place
    from stapel_cdn.gdpr import StorageNotVerified
    from stapel_cdn.models import Video

    said = []
    for step in steps:
        ann = None if step == "migrate" else User.objects.filter(username="ann").first()
        owner = {} if step.endswith("-unproven") or ann is None else {"owner_id": str(ann.pk)}
        if step == "migrate":
            call_command("migrate", run_syncdb=True, verbosity=0)
            User.objects.create_user(username="ann", email="ann@example.com", password="x")
        elif step.startswith("upload"):
            api = APIClient()
            api.force_authenticate(user=ann)
            data = open(f"{base}/clip.mp4", "rb").read() + step.encode()[-1:] * 8
            data = data[:-8] + (16).to_bytes(4, "big") + b"free" + data[-8:]
            answer = api.post("/cdn/api/v1/upload/video/", {
                "file": SimpleUploadedFile("clip.mp4", data, "video/mp4")}, format="multipart")
            assert answer.status_code == 201, answer.content
        elif step.startswith(("claim", "release")):
            ref = [f"video/{Video.objects.order_by('-pk').filter(uploaded_by=ann).first().file_hash}"]
            stop = mock.patch.object(video_place, "_drop_old", side_effect=OSError("stopped"))
            with stop if step.endswith("-stopped") else mock.MagicMock():
                said.append(call("cdn.refs_sync", {
                    "service": "posts", "entity_type": "post", "entity_id": "1",
                    "old_hashes": ref if step.startswith("release") else [],
                    "new_hashes": [] if step.startswith("release") else ref, **owner}))
        elif step == "retry":
            tasks.retry_unprocessed()
        elif step == "collect":
            said.append(collection.collect_released())
        elif step == "erase":
            try:
                said.append(erasure.erase_account(ann.pk))
            except StorageNotVerified:
                said.append(None)
        elif step == "mark":
            call_command("cdn_probe_storage", "--all-trees-mounted", stdout=open(os.devnull, "w"))
        else:
            raise SystemExit(f"no step {step}")
    rows = [[r.original.name, r.old_name, r.original_size] for r in Video.objects.order_by("pk")]
    print("SAID " + json.dumps({"said": said, "rows": rows}))


if __name__ == "__main__":
    main(sys.argv[1:])
