"""The signed route answers a byte range, for every kind of file."""
import asyncio
import os
import tracemalloc

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import Storage
from django.test import AsyncClient, override_settings
from rest_framework.test import APIClient

from stapel_cdn.protected import signed_url

DATA = bytes(range(256)) * 40  # 10240 bytes
SIZE = len(DATA)
NAMES = [
    "private/video/" + "a" * 64 + "/clip.mp4",
    "private/video/" + "a" * 64 + "/poster.webp",
    "private/audio/" + "b" * 64 + "/note.webm",
    "private/file/" + "c" * 64 + "/paper.pdf",
    "protected/product/" + "d" * 64 + "/photo.jpg",
]
pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def media_root(tmp_path, settings):
    settings.MEDIA_ROOT = str(tmp_path)
    return tmp_path


def put(root, name, data=DATA):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return signed_url(name)


def get(url, range_=None, method="get", **headers):
    if range_ is not None:
        headers["Range"] = range_
    return getattr(APIClient(), method)(url, headers=headers)


def body(response):
    if getattr(response, "streaming", False):
        return b"".join(response.streaming_content)
    return response.content


@pytest.mark.parametrize("name", NAMES)
def test_every_kind_answers_a_range(media_root, name):
    url = put(media_root, name)
    whole, part = get(url), get(url, "bytes=100-199")
    assert (whole.status_code, body(whole)) == (200, DATA)
    assert whole["Content-Length"] == str(SIZE)
    assert (part.status_code, body(part)) == (206, DATA[100:200])
    assert part["Content-Range"] == f"bytes 100-199/{SIZE}"
    assert part["Content-Length"] == "100"
    for response in (whole, part):
        assert response["Accept-Ranges"] == "bytes"
        assert response["Cache-Control"] == "private, no-store"
        assert response["X-Robots-Tag"] == "noindex"
    for header in ("Content-Type", "Content-Disposition", "ETag"):
        assert part.get(header) == whole.get(header)


@pytest.mark.parametrize("asked,first,last", [
    ("bytes=0-", 0, SIZE - 1),
    ("bytes=0-0", 0, 0),
    ("bytes=0-1", 0, 1),
    (f"bytes={SIZE - 1}-", SIZE - 1, SIZE - 1),
    (f"bytes=10000-{SIZE + 5}", 10000, SIZE - 1),
    ("bytes=5-" + "9" * 40, 5, SIZE - 1),
    ("bytes=-10", SIZE - 10, SIZE - 1),
    (f"bytes=-{SIZE * 2}", 0, SIZE - 1),
    ("BYTES = 3-4 ", 3, 4),
])
def test_a_satisfiable_range(media_root, asked, first, last):
    response = get(put(media_root, NAMES[0]), asked)
    assert response.status_code == 206
    assert response["Content-Range"] == f"bytes {first}-{last}/{SIZE}"
    assert body(response) == DATA[first:last + 1]


@pytest.mark.parametrize("asked", [f"bytes={SIZE}-", "bytes=99999-100000", "bytes=-0"])
def test_a_range_outside_the_file_is_416(media_root, asked):
    response = get(put(media_root, NAMES[0]), asked)
    assert response.status_code == 416
    assert response["Content-Range"] == f"bytes */{SIZE}"
    assert body(response) == b""


@pytest.mark.parametrize("asked", [
    "", "bytes", "bytes=", "bytes=-", "bytes=a-b", "bytes=9-3", "bytes=1.0-2", "items=0-5",
    "bytes=0-1,5-6", "bytes=--5", "bytes=\u0661-\u0662", "bytes=" + "9" * 5000 + "-",
])
def test_what_is_not_one_byte_range_gets_the_whole_file(media_root, asked):
    response = get(put(media_root, NAMES[0]), asked)
    assert (response.status_code, body(response)) == (200, DATA)
    assert "Content-Range" not in response


def test_an_empty_file(media_root):
    url = put(media_root, NAMES[2], b"")
    assert (get(url).status_code, body(get(url))) == (200, b"")
    assert get(url, "bytes=0-")["Content-Range"] == "bytes */0"
    assert get(url, "bytes=-5").status_code == 200


def test_head_has_the_headers_and_ignores_range(media_root):
    url = put(media_root, NAMES[3])
    head, whole = get(url, "bytes=0-1", method="head"), get(url)
    assert (head.status_code, body(head)) == (200, b"")
    assert head["Content-Length"] == str(SIZE)
    assert get(url, "bytes=99999-", method="head").status_code == 200
    for header in ("Content-Type", "Content-Disposition", "ETag", "Accept-Ranges", "Cache-Control"):
        assert head[header] == whole[header]


def test_if_range(media_root):
    url = put(media_root, NAMES[0])
    tag = get(url)["ETag"]
    assert get(url, "bytes=0-1", **{"If-Range": tag}).status_code == 206
    for other in ('"other"', f"W/{tag}", "Wed, 21 Oct 2015 07:28:00 GMT", ""):
        assert get(url, "bytes=0-1", **{"If-Range": other}).status_code == 200
    put(media_root, NAMES[0], DATA + b"!")
    assert get(url)["ETag"] != tag
    assert get(url, "bytes=0-1", **{"If-Range": tag}).status_code == 200


def test_an_unknown_token_is_404_whatever_the_range(media_root):
    url = put(media_root, NAMES[0])
    os.unlink(media_root / NAMES[0])
    assert get(url, "bytes=0-1").status_code == 404
    assert get(signed_url("video/x/public.mp4"), "bytes=0-1").status_code == 404


@pytest.mark.parametrize("asked", [None, "bytes=0-", f"bytes={5 * 2**30 - 4}-"])
def test_a_huge_file_is_not_read_into_memory(media_root, asked):
    url = put(media_root, NAMES[0], b"")
    size = 5 * 2**30
    os.truncate(media_root / NAMES[0], size)
    tracemalloc.start()
    try:
        response = get(url, asked)
        chunks = iter(response.streaming_content)
        for _ in range(200):
            if not next(chunks, b""):
                break
        assert tracemalloc.get_traced_memory()[1] < 8 * 2**20
    finally:
        tracemalloc.stop()
        response.close()
    expected = 4 if asked and "-4" not in asked and asked != "bytes=0-" else size
    assert response["Content-Length"] == str(expected)


@pytest.mark.parametrize("asked,status,expected", [
    (None, 200, DATA), ("bytes=1000-9999", 206, DATA[1000:10000]),
])
def test_under_asgi_the_body_is_an_async_stream(media_root, asked, status, expected):
    url = put(media_root, NAMES[0])

    async def fetch():
        response = await AsyncClient().get(url, headers={"Range": asked} if asked else {})
        assert response.is_async
        return response.status_code, b"".join([part async for part in response.streaming_content])

    assert asyncio.run(fetch()) == (status, expected)


@override_settings(MIDDLEWARE=["django.middleware.gzip.GZipMiddleware"])
def test_a_range_is_never_compressed(media_root):
    url = put(media_root, NAMES[0], b"a" * SIZE)
    response = get(url, "bytes=0-4999", **{"Accept-Encoding": "gzip"})
    assert "Content-Encoding" not in response
    assert (response["Content-Length"], len(body(response))) == ("5000", 5000)


class _Bucket(Storage):
    """A storage without local paths. ``ranged`` gives its files the ``obj`` a
    django-storages S3 file has; ``asked`` records what was fetched."""

    def __init__(self, data, ranged):
        self.data, self.ranged, self.asked = data, ranged, []

    def exists(self, name):
        return name in self.data

    def size(self, name):
        return len(self.data[name])

    def get_modified_time(self, name):
        from django.utils import timezone

        return timezone.now().replace(year=2026, month=1, day=1, hour=0, minute=0, second=0, microsecond=0)

    def open(self, name, mode="rb"):
        file = ContentFile(self.data[name], name=name)
        if self.ranged:
            file.obj = self
            file.key = name
            self.key = name
        return file

    def get(self, Range):  # noqa: N803 - boto3's name
        import io

        self.asked.append(Range)
        first, last = Range.removeprefix("bytes=").split("-")

        class Body(io.BytesIO):
            def iter_chunks(self, chunk_size):
                return iter(lambda: self.read(chunk_size), b"")

        return {"Body": Body(self.data[self.key][int(first):int(last) + 1])}


@pytest.mark.parametrize("ranged", [True, False])
@pytest.mark.parametrize("asked,status,expected", [
    (None, 200, DATA), ("bytes=-7", 206, DATA[-7:]), ("bytes=7-8", 206, DATA[7:9]),
    (f"bytes={SIZE}-", 416, b""),
])
def test_a_storage_without_local_paths(monkeypatch, ranged, asked, status, expected):
    bucket = _Bucket({NAMES[2]: DATA}, ranged)
    monkeypatch.setattr("stapel_cdn.storage.cdn_storage", bucket)
    response = get(signed_url(NAMES[2]), asked)
    assert (response.status_code, body(response)) == (status, expected)
    assert response["Content-Type" if status != 416 else "Content-Range"]
    assert len(bucket.asked) == (1 if ranged and status != 416 else 0)
    assert get(signed_url(NAMES[0]), asked).status_code == 404
