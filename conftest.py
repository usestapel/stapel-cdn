"""Test configuration for stapel-cdn.

Note the fixture encoder: images are generated with **Pillow**, which is no
longer a dependency of the library at all (0.10 moved the whole image path to
libvips — see ``stapel_cdn.decoders``). That is deliberate, not a leftover.
Fixtures produced by the same library under test would let "vips writes exactly
what vips reads" hide a real decode bug, so the suite keeps an independent
encoder and installs it via the ``test`` extra.

HEIC is the exception: there is no reliable HEIC *encoder* to generate one at
test time (libvips builds routinely ship the decoder without the encoder), so a
real 749-byte 16x16 HEIC is embedded below. It is the format at the centre of
the defect this module's decoder rework fixes — a valid HEIC refused as
"Invalid image file" because the validator asked Pillow, which had no HEIF
support, while the pipeline behind it read HEIC natively through libvips.
"""
import base64

import pytest

#: A real 16x16 HEIC (ISO-BMFF, `ftyp` brand `heic`). Embedded rather than
#: committed as a binary so the bytes are reviewable in the diff.
TINY_HEIC = base64.b64decode(
    "AAAAJGZ0eXBoZWljAAAAAG1pZjFNaVBybWlhZk1pSEJoZWljAAABw21ldGEAAAAAAAAAIWhkbHIA"
    "AAAAAAAAAHBpY3QAAAAAAAAAAAAAAAAAAAAAJGRpbmYAAAAcZHJlZgAAAAAAAAABAAAADHVybCAA"
    "AAABAAAADnBpdG0AAAAAAAEAAAA4aWluZgAAAAAAAgAAABVpbmZlAgAAAAABAABodmMxAAAAABVp"
    "bmZlAgAAAQACAABFeGlmAAAAABppcmVmAAAAAAAAAA5jZHNjAAIAAQABAAAA5mlwcnAAAADFaXBj"
    "bwAAABNjb2xybmNseAACAAIABoAAAAAMY2xsaQDLAEAAAAAUaXNwZQAAAAAAAAAQAAAAEAAAAAlp"
    "cm90AAAAABBwaXhpAAAAAAMICAgAAABxaHZjQwEDcAAAALAAAAAAAB7wAPz9+PgAAAsDoAABABdA"
    "AQwB//8DcAAAAwCwAAADAAADAB5wJKEAAQAjQgEBA3AAAAMAsAAAAwAAAwAeoBQgQcCTDOIe5FlU"
    "3AgIGAKiAAEACUQBwGFyyEBTJAAAABlpcG1hAAAAAAAAAAEAAQaBAgMFhoQAAAAsaWxvYwAAAABE"
    "AAACAAEAAAABAAACPwAAAK4AAgAAAAEAAAH3AAAASAAAAAFtZGF0AAAAAAAAAQYAAAAGRXhpZgAA"
    "TU0AKgAAAAgABAEGAAMAAAABAAIAAAESAAMAAAABAAEAAAFCAAQAAAABAAACAAFDAAQAAAABAAAC"
    "AAAAAAAAAACqKAGvoROQGmG1UxXrw1rVoP4nlBgCHfR7QtW0hF7QfMEsi2T0ZsZKEnYz0ppMMDUS"
    "viHaeXDNnDewMP4fevi2NOpF/9pzUe6n7z0xv/O1URvrV4mPOzPUP2N6ETHYAziHottTxVEPh0sk"
    "C15sD04NPvhdfb4yFVzcge/4yQt+SxO1Xt//efL//ljT/+l9vZ//2RT/+jL//NXX+icc32ldk9O5"
    "OjZ8O4LZPNg="
)


def heic_decodable() -> bool:
    """Whether THIS libvips build can read HEIC.

    libvips is modular: compiled without libheif it has no ``heifload``. Tests
    that need real HEIC pixels skip on such a build — an environment
    capability, not a gate. The *mechanism* (a configured-but-undecodable
    extension producing checks.E004 and a 503, never "your file is invalid") is
    asserted unconditionally in test_decoders.py with the capability stubbed,
    so nothing about this defect depends on how CI's libvips was compiled.
    """
    from stapel_cdn import decoders

    return ".heic" in decoders.loadable_extensions()


@pytest.fixture(autouse=True)
def _marker_in_a_test_transaction(monkeypatch):
    """``storage_identity`` writes no marker inside a transaction; the one a test
    runs in does not count here. The next test has a database that does not know
    the marker, so it goes with it."""
    import os

    from django.apps import apps
    from django.conf import settings

    if not apps.ready:
        return
    from stapel_cdn import erasure, storage_identity

    monkeypatch.setattr(storage_identity, "_may_pin", lambda: not erasure.in_callers_transaction())
    for tree in ("", "protected", "private"):
        marker = os.path.join(settings.MEDIA_ROOT, tree, storage_identity.MARKER_NAME)
        if os.path.exists(marker):
            os.unlink(marker)


@pytest.fixture
def poisoned_pyvips():
    """Force `import pyvips` to fail — a deployment with no decoder at all.

    Shared because three modules need it now: the boot checks, the decoder
    seam, and the upload endpoints. `sys.modules[name] = None` is how Python
    itself marks a failed import, so this reproduces the real thing rather than
    a mock of it.
    """
    import sys

    saved = sys.modules.get("pyvips")
    sys.modules["pyvips"] = None
    yield
    sys.modules.pop("pyvips", None)
    if saved is not None:
        sys.modules["pyvips"] = saved


@pytest.fixture
def tiny_heic_bytes():
    """The raw bytes of a real HEIC, with no skip attached."""
    return TINY_HEIC


@pytest.fixture
def tiny_heic():
    """A real HEIC upload, or a skip on a libvips build without HEIF."""
    from django.core.files.uploadedfile import SimpleUploadedFile

    if not heic_decodable():
        pytest.skip("this libvips build has no heifload (no HEIC decoder)")
    return SimpleUploadedFile("a.heic", TINY_HEIC, content_type="image/heic")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """A skip is a failure when ``STAPEL_TEST_FAIL_ON_SKIP=1`` (the Postgres job)."""
    import os

    outcome = yield
    report = outcome.get_result()
    if (
        report.skipped
        and not hasattr(report, "wasxfail")
        and os.environ.get("STAPEL_TEST_FAIL_ON_SKIP") == "1"
    ):
        report.outcome = "failed"
        report.longrepr = f"skipped, but this run requires it: {report.longrepr}"


def _test_database() -> dict:
    """SQLite in memory; Postgres when ``STAPEL_TEST_PG_HOST`` is set.

    Row locks (``select_for_update``) are a no-op on SQLite, so the sweep/upload
    race can only be proven against a real Postgres (CI runs it in its own job).
    """
    import os

    host = os.environ.get("STAPEL_TEST_PG_HOST")
    if not host:
        return {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}
    return {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.environ.get("STAPEL_TEST_PG_NAME", "postgres"),
        "USER": os.environ.get("STAPEL_TEST_PG_USER", "postgres"),
        "PASSWORD": os.environ.get("STAPEL_TEST_PG_PASSWORD", "pg"),
        "HOST": host,
        "PORT": os.environ.get("STAPEL_TEST_PG_PORT", "5432"),
    }


def _media_root() -> str:
    """A directory of this process, removed when it ends."""
    import atexit
    import shutil
    import tempfile

    root = tempfile.mkdtemp(prefix="stapel_cdn_test_media_")
    atexit.register(shutil.rmtree, root, ignore_errors=True)
    return root


def pytest_configure(config):
    import os

    from django.conf import settings
    if not settings.configured:
        settings.configure(
            SECRET_KEY="test-secret-key-not-for-production",
            INSTALLED_APPS=[
                "django.contrib.contenttypes",
                "django.contrib.auth",
                "django.contrib.sessions",
                "django.contrib.messages",
                "django.contrib.admin",
                "stapel_core.django.users",
                "rest_framework",
                "stapel_cdn",
                "stapel_cdn.tests.claimapp",
            ],
            AUTH_USER_MODEL="users.User",
            DATABASES={"default": _test_database()},
            DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
            USE_TZ=True,
            ROOT_URLCONF="stapel_cdn.tests.urls",
            CACHES={
                "default": {
                    "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                }
            },
            # In-memory bus — no Kafka/Redis broker needed
            STAPEL_BUS_BACKEND="stapel_core.bus.backends.memory.MemoryBus",
            REST_FRAMEWORK={
                "DEFAULT_AUTHENTICATION_CLASSES": [
                    "rest_framework.authentication.BasicAuthentication",
                    "rest_framework.authentication.SessionAuthentication",
                ],
                # What a host running on stapel_core.django.settings has, and
                # what every refusal raised by a DRF layer (auth, permission,
                # routing, throttling) is dressed by. Absent here, the suite
                # asserted envelopes only where a view built one by hand.
                "EXCEPTION_HANDLER": (
                    "stapel_core.django.api.errors.stapel_exception_handler"
                ),
            },
            # One per process: two workers, or two runs at once, must not share files.
            MEDIA_ROOT=_media_root(),
            # Skip migrations — create tables directly from models
            MIGRATION_MODULES={
                "users": None,
                "cdn": None,
                "claimapp": None,
                # Postgres enforces the FKs SQLite ignores: with `users` built
                # by syncdb, the contrib apps it points at must be too.
                **(
                    {a: None for a in ("auth", "contenttypes", "admin", "sessions")}
                    if os.environ.get("STAPEL_TEST_PG_HOST")
                    else {}
                ),
            },
            # The shipped default is ("avatar",) only (cdn-modularity.md
            # §2.1/§5 — zero-infrastructure, no marketplace-specific types
            # baked in). This test suite's fixtures predate that and use
            # "product" throughout as a second, generic image type — kept
            # here so the *test environment* still exercises a
            # multi-type deployment without rewriting every fixture.
            # The shipped default re-encodes every upload and refuses what it
            # cannot decode; the older tests store placeholder bytes, so the
            # suite runs with it off and tests/test_strip_location.py turns
            # it on (and asserts the shipped default is True).
            STAPEL_CDN={
                "ASSET_TYPES": ("avatar", "product"),
                "STRIP_LOCATION_METADATA": False,
            },
        )
        import django
        django.setup()


@pytest.fixture(autouse=True)
def placeholder_videos_are_stored(request, monkeypatch):
    """The older tests upload placeholder bytes as videos. The shipped behaviour,
    ffmpeg writing each upload anew, is for modules with ``REAL_VIDEOS``."""
    if getattr(request.module, "REAL_VIDEOS", False):
        return
    from contextlib import nullcontext

    from stapel_cdn import views

    monkeypatch.setattr(views, "clean_upload", lambda *_args: nullcontext(None))
