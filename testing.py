"""Sweep-survival proof: media a module holds is still there after the sweep.

A holder library claims its media through ``CdnRefField`` (stapel-core). The
CDN reaps every upload nobody claimed once ``UNCLAIMED_TTL_HOURS`` passes, so
a model whose claim never reaches the CDN loses its users' media two days
after upload. This module runs the **real** sweep a TTL plus an hour ahead and
asserts the outcome::

    from stapel_cdn.testing import sweep_survival

    def test_post_media_survives_sweep(client, user):
        with sweep_survival() as media:
            ref = media.upload_image(user, kind="post")
            post_id = create_post_over_http(client, images=[ref], cover=ref)
            media.assert_survives(ref)
            delete_post_over_http(client, post_id)
            media.assert_reaped(ref)

Drive the write through the module's own public path (HTTP or the service
function its clients call), never ``Model.objects.create`` — the harness
exists to prove that path claims.

* ``upload_image`` goes through the real typed-upload view.
* Claims travel on the in-process bus, exactly as in a monolith; commit hooks
  the test transaction holds back are run before every sweep.
* Each sweep first uploads an unattached control image and fails with
  ``SweepSawNothing`` unless that control was reaped: a sweep that saw no
  candidates proves nothing about survival.
* ``assert_survives`` records the claim models whose key (``service/entity_type``)
  the surviving row carried. The pytest plugin shipped with this package
  (``stapel_cdn.pytest_plugin``) fails the session when a claim model under
  the project root was never proven — see ``assert_every_claim_proven``.
"""
from __future__ import annotations

import itertools
import struct
import zlib
from contextlib import contextmanager
from datetime import timedelta
from typing import Iterator

from django.db import connections
from django.utils import timezone

#: Labels of claim models a survival test has proven in this process.
_PROVEN: set[str] = set()
#: Set when a survival context was entered (the plugin's "auto" mode keys on it).
_USED: dict[str, bool] = {"used": False}

_COUNTER = itertools.count(1)


class SweepSawNothing(AssertionError):
    """The sweep's control upload was not a candidate: the run proves nothing."""


class ClaimsNotProven(AssertionError):
    """A claim model of the package under test never went through
    ``assert_survives``."""


def reset_proven() -> None:
    """Forget what was proven (the harness's own tests use it)."""
    _PROVEN.clear()
    _USED["used"] = False


def proven_models() -> frozenset[str]:
    return frozenset(_PROVEN)


def harness_used() -> bool:
    return _USED["used"]


def _png(width: int, height: int = 1) -> bytes:
    """A valid PNG whose bytes (hence hash) depend on *width*."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    raw = b"".join(b"\x00" + b"\x7f\x20\xc0" * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def unclaimed_ttl() -> timedelta:
    """The TTL ``services.sweep_unclaimed`` applies."""
    from .collection import ttl_hours

    return timedelta(hours=ttl_hours("UNCLAIMED_TTL_HOURS"))


def claim_models(*, root=None) -> list:
    """Claim models of the package under test.

    Every registered claim except this app's own; with *root* (a path), only
    those whose module file lives under it — a library's tests run from its
    checkout, so "the package under test" is what that checkout defines.
    """
    import sys
    from pathlib import Path

    from stapel_core.django.cdn.claims import registered_claims

    out = []
    for claim in registered_claims():
        model = claim.model
        if model._meta.app_label == "stapel_cdn":
            continue
        if root is not None:
            module = sys.modules.get(model.__module__)
            file = getattr(module, "__file__", None)
            if not file:
                continue
            try:
                Path(file).resolve().relative_to(Path(root).resolve())
            except ValueError:
                continue
        out.append(claim)
    return out


def unproven_models(*, root=None) -> list[str]:
    return sorted(
        c.label for c in claim_models(root=root) if c.label not in _PROVEN
    )


def assert_every_claim_proven(*, root=None) -> None:
    """Fail naming each claim model no ``assert_survives`` has proven."""
    missing = unproven_models(root=root)
    if missing:
        raise ClaimsNotProven(
            "claim model(s) never proven by a sweep-survival test: "
            + ", ".join(missing)
            + ". Add a test using stapel_cdn.testing.sweep_survival that "
            "writes through the module's public path and calls "
            "assert_survives(ref)."
        )


class SweepSurvival:
    """What ``sweep_survival()`` yields."""

    def __init__(self, using: str = "default"):
        self.using = using
        self._hooks_seen = len(connections[using].run_on_commit)

    # -- plumbing ----------------------------------------------------------

    def flush_commit_hooks(self) -> None:
        """Run the on-commit callbacks a test transaction is holding back, so
        a claim published at commit reaches the CDN before the sweep. In a
        real commit (transactional test) they have already run."""
        conn = connections[self.using]
        while True:
            hooks = conn.run_on_commit
            if self._hooks_seen > len(hooks):
                self._hooks_seen = len(hooks)
            pending = hooks[self._hooks_seen:]
            if not pending:
                return
            self._hooks_seen = len(hooks)
            for entry in pending:
                entry[1]()

    def resolve(self, ref: str):
        from .services import _batch_resolve_media

        return _batch_resolve_media([ref]).get(ref)

    @staticmethod
    def _blob_exists(row) -> bool:
        name = row.original.name
        return bool(name) and row.original.storage.exists(name)

    # -- uploads -----------------------------------------------------------

    def upload_image(self, user, *, kind: str | None = None) -> str:
        """Upload a distinct image through the typed-upload view as *user*;
        returns its ``<type>/<hash>`` ref. *kind* must be in
        ``STAPEL_CDN["ASSET_TYPES"]``; default: the first one."""
        from django.core.files.uploadedfile import SimpleUploadedFile
        from rest_framework.test import APIRequestFactory, force_authenticate

        from .models import Image
        from .services import media_ref
        from .views import TypedImageUploadView

        if kind is None:
            from .conf import cdn_settings

            kind = tuple(cdn_settings.ASSET_TYPES)[0]
        upload = SimpleUploadedFile(
            f"harness-{next(_COUNTER)}.png", _png(8 + next(_COUNTER)),
            content_type="image/png",
        )
        request = APIRequestFactory().post(
            f"/cdn/api/v1/images/{kind}/upload/", {"file": upload}, format="multipart"
        )
        force_authenticate(request, user=user)
        response = TypedImageUploadView.as_view()(request, image_type=kind)
        if response.status_code not in (200, 201):
            raise AssertionError(
                f"upload_image({kind!r}) answered {response.status_code}: "
                f"{getattr(response, 'data', None)!r}"
            )
        row = Image.objects.get(pk=response.data["image"]["id"])
        return media_ref(row)

    # -- the sweep ---------------------------------------------------------

    def sweep(self, *, owner=None) -> dict:
        """Run the real sweep at ``now + TTL + 1h`` after an unattached
        control upload; fail with ``SweepSawNothing`` unless the control was
        among what it reaped. Returns the sweep report."""
        from .services import sweep_unclaimed

        if owner is None:
            owner = self._owner
        control = self.upload_image(owner, kind=self._kind)
        self.flush_commit_hooks()
        report = sweep_unclaimed(now=timezone.now() + unclaimed_ttl() + timedelta(hours=1))
        if report["candidates"] == 0 or self.resolve(control) is not None:
            raise SweepSawNothing(
                f"sweep saw {report['candidates']} candidates and left the unattached "
                f"control upload {control} in place — the sweep did not observe "
                "its subject, so survival proves nothing"
            )
        return report

    _owner = None
    _kind = None

    def _remember(self, row) -> None:
        if row.uploaded_by_id is not None:
            self._owner = row.uploaded_by
        self._kind = getattr(row, "type", None)

    # -- assertions --------------------------------------------------------

    def assert_survives(self, ref: str) -> None:
        """The ref's row and bytes are still there after the sweep, and a
        claim model's key is recorded on it (that is what proves the model)."""
        self.flush_commit_hooks()
        row = self.resolve(ref)
        if row is None:
            raise AssertionError(f"{ref}: no such media before the sweep")
        self._remember(row)
        holders = list(row.refs)
        if not holders:
            # Still run the sweep so the message states the outcome, not a guess.
            self.sweep()
            raise AssertionError(
                f"{ref}: no claim reached the CDN (refs=[]); the sweep "
                f"{'reaped' if self.resolve(ref) is None else 'would reap'} it "
                "after the TTL — the module never claimed this ref"
            )
        self.sweep()
        after = self.resolve(ref)
        if after is None:
            raise AssertionError(
                f"{ref}: reaped by the sweep although claimed by {holders}"
            )
        if not self._blob_exists(after):
            raise AssertionError(f"{ref}: row survived but its bytes are gone")
        self._record(holders)

    def assert_reaped(self, ref: str) -> None:
        """After the release, the sweep reaps the ref: row and bytes.

        Only the uploader's own claim makes a file collectable. Where the
        module's claim declared no owner, or another one, the release must have
        reached the CDN and the sweep must leave the file."""
        self.flush_commit_hooks()
        row = self.resolve(ref)
        if row is None:
            raise AssertionError(f"{ref}: nothing to reap, the media is already gone")
        self._remember(row)
        name = row.original.name
        storage = row.original.storage
        ours = row.refs or (row.released_at and row.released_at == row.owner_released_at)
        kept = not ours and row.unreferenced_since is None
        self.sweep()
        after = self.resolve(ref)
        if kept:
            if after is None or not self._blob_exists(after):
                raise AssertionError(
                    f"{ref}: reaped although the claim that was released did not "
                    "declare its uploader as the owner"
                )
            return
        if after is not None:
            raise AssertionError(
                f"{ref}: still present after the sweep (refs={after.refs}) — "
                "the release did not reach the CDN"
            )
        if name and storage.exists(name):
            raise AssertionError(f"{ref}: row reaped but its bytes remain")

    def _record(self, holders: list[str]) -> None:
        from stapel_core.django.cdn.claims import registered_claims

        keys = set()
        for holder in holders:
            parts = str(holder).split("/")
            if len(parts) == 3:
                keys.add((parts[0], parts[1]))
        for claim in registered_claims():
            if (claim.service, claim.entity_type) in keys:
                _PROVEN.add(claim.label)


@contextmanager
def sweep_survival(*, using: str = "default") -> Iterator[SweepSurvival]:
    """Open a survival proof; see the module docstring."""
    _USED["used"] = True
    yield SweepSurvival(using)


__all__ = [
    "ClaimsNotProven",
    "SweepSawNothing",
    "SweepSurvival",
    "assert_every_claim_proven",
    "claim_models",
    "proven_models",
    "reset_proven",
    "sweep_survival",
    "unproven_models",
]
