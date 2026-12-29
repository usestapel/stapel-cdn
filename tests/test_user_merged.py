"""The ``user.merged`` half of the account life cycle (stapel-core 0.52.1).

A merge is the opposite instruction to a deletion: the guest account ceased
to exist and its rows belong to the survivor. ``uploaded_by`` is
``SET_NULL``, so a module that answered only ``user.deleted`` would lose the
uploads *silently* — they keep serving, they stop belonging to anybody, and
no erasure is ever requested for them. These tests pin the four properties a
bus consumer has to have: it moves the rows, a redelivery moves nothing more,
a malformed payload is ACKed rather than redelivered forever, and an event
about users this deployment never saw does nothing.
"""
from unittest.mock import MagicMock, patch

import pytest
from stapel_core.django.users.models import User

from stapel_cdn.actions import MergeTargetNotReady, handle_user_merged
from stapel_cdn.models import Audio, File, Image, Video

pytestmark = pytest.mark.django_db

BAD_IDS = ["not-a-uuid", "", "  ", "['x']"]


@pytest.fixture
def guest(db):
    return User.objects.create_user(
        username="guest", email="guest@example.com", password="x"
    )


@pytest.fixture
def survivor(db):
    return User.objects.create_user(
        username="survivor", email="survivor@example.com", password="x"
    )


def _event(**payload):
    event = MagicMock()
    event.payload = payload
    event.event_id = "evt-merge"
    return event


def _image(user, file_hash="11" * 32, type="avatar", refs=None):
    with patch("stapel_cdn.tasks.process_image_async"):
        return Image.objects.create(
            file_hash=file_hash,
            type=type,
            original_filename="pic.jpg",
            file_extension=".jpg",
            original_width=10,
            original_height=10,
            original_size=100,
            uploaded_by=user,
            refs=refs or [],
        )


def _video(user, file_hash="22" * 32, refs=None):
    return Video.objects.create(
        file_hash=file_hash,
        original_filename="clip.mp4",
        file_extension=".mp4",
        original_size=200,
        uploaded_by=user,
        refs=refs or [],
    )


def _file(user, file_hash="33" * 32, refs=None):
    return File.objects.create(
        file_hash=file_hash,
        original_filename="doc.pdf",
        file_extension=".pdf",
        mime_type="application/pdf",
        original_size=300,
        uploaded_by=user,
        refs=refs or [],
    )


def _audio(user, file_hash="44" * 32, refs=None):
    return Audio.objects.create(
        file_hash=file_hash,
        original_filename="voice.m4a",
        file_extension=".m4a",
        mime_type="audio/mp4",
        original_size=400,
        uploaded_by=user,
        refs=refs or [],
    )


class TestHappyPath:
    def test_every_media_model_is_re_parented(self, guest, survivor):
        rows = [_image(guest), _video(guest), _file(guest), _audio(guest)]

        handle_user_merged(_event(from_user_id=str(guest.pk), into_user_id=str(survivor.pk)))

        for row in rows:
            row.refresh_from_db()
            assert row.uploaded_by_id == survivor.pk
        for model in (Image, Video, File, Audio):
            assert not model.objects.filter(uploaded_by_id=guest.pk).exists()

    def test_the_survivors_own_media_is_untouched(self, guest, survivor):
        theirs = _image(survivor, file_hash="aa" * 32)
        _image(guest, file_hash="bb" * 32)

        handle_user_merged(_event(from_user_id=guest.pk, into_user_id=survivor.pk))

        theirs.refresh_from_db()
        assert theirs.uploaded_by_id == survivor.pk
        assert Image.objects.filter(uploaded_by_id=survivor.pk).count() == 2

    def test_media_of_a_third_party_is_untouched(self, guest, survivor):
        third = User.objects.create_user(
            username="third", email="third@example.com", password="x"
        )
        theirs = _video(third, file_hash="cc" * 32)
        _video(guest)

        handle_user_merged(_event(from_user_id=guest.pk, into_user_id=survivor.pk))

        theirs.refresh_from_db()
        assert theirs.uploaded_by_id == third.pk


class TestDuplicateBytes:
    """Dedup is owner-scoped, so both accounts may hold the same bytes — one
    row each over one blob. The per-owner uniqueness constraint forbids a
    blind update, so the guest's duplicate is folded into the survivor's row.
    """

    def test_a_duplicate_image_is_folded_and_its_refs_carried(self, guest, survivor):
        keeper = _image(survivor, file_hash="dd" * 32, refs=["shop/product/1"])
        _image(guest, file_hash="dd" * 32, refs=["shop/product/2"])

        handle_user_merged(_event(from_user_id=guest.pk, into_user_id=survivor.pk))

        assert Image.objects.count() == 1
        keeper.refresh_from_db()
        assert keeper.uploaded_by_id == survivor.pk
        assert sorted(keeper.refs) == ["shop/product/1", "shop/product/2"]

    def test_the_same_bytes_under_a_different_image_type_still_move(
        self, guest, survivor
    ):
        """The constraint is (file_hash, type, uploaded_by): an avatar and a
        product image over one blob are two legitimate rows."""
        _image(survivor, file_hash="ee" * 32, type="avatar")
        guest_row = _image(guest, file_hash="ee" * 32, type="product")

        handle_user_merged(_event(from_user_id=guest.pk, into_user_id=survivor.pk))

        guest_row.refresh_from_db()
        assert guest_row.uploaded_by_id == survivor.pk
        assert Image.objects.count() == 2

    def test_a_duplicate_video_is_folded(self, guest, survivor):
        keeper = _video(survivor, file_hash="ff" * 32, refs=["shop/product/1"])
        _video(guest, file_hash="ff" * 32, refs=[])

        handle_user_merged(_event(from_user_id=guest.pk, into_user_id=survivor.pk))

        assert Video.objects.count() == 1
        keeper.refresh_from_db()
        assert keeper.refs == ["shop/product/1"]

    def test_distinct_recordings_simply_move(self, guest, survivor):
        _audio(survivor, file_hash="88" * 32)
        guest_row = _audio(guest, file_hash="99" * 32)

        handle_user_merged(_event(from_user_id=guest.pk, into_user_id=survivor.pk))

        guest_row.refresh_from_db()
        assert guest_row.uploaded_by_id == survivor.pk
        assert Audio.objects.filter(uploaded_by_id=survivor.pk).count() == 2

    def test_a_duplicate_recording_is_folded(self, guest, survivor):
        """0.21.0 gave ``Audio`` the per-owner uniqueness pair every other
        stored model got in 0005 (it had been globally ``unique`` — see
        migration 0009), so a recording both accounts hold is now a fold like
        an image or a video, not a blind move that would hit the constraint.

        Nothing in this handler was changed to make that true:
        ``_owner_dedup_fields`` reads the model's own constraint list, which
        is exactly why a media model gaining one cannot be silently ignored
        here."""
        keeper = _audio(survivor, file_hash="77" * 32, refs=["chat/message/1"])
        _audio(guest, file_hash="77" * 32, refs=["chat/message/2"])

        handle_user_merged(_event(from_user_id=guest.pk, into_user_id=survivor.pk))

        assert Audio.objects.count() == 1
        keeper.refresh_from_db()
        assert keeper.uploaded_by_id == survivor.pk
        assert sorted(keeper.refs) == ["chat/message/1", "chat/message/2"]


class TestIdempotency:
    def test_a_redelivery_changes_nothing_further(self, guest, survivor):
        _image(guest)
        _video(guest)
        event = _event(from_user_id=guest.pk, into_user_id=survivor.pk)

        handle_user_merged(event)
        snapshot = sorted(
            Image.objects.values_list("id", "uploaded_by_id")
        ) + sorted(Video.objects.values_list("id", "uploaded_by_id"))

        handle_user_merged(event)
        handle_user_merged(event)

        again = sorted(
            Image.objects.values_list("id", "uploaded_by_id")
        ) + sorted(Video.objects.values_list("id", "uploaded_by_id"))
        assert again == snapshot


class TestPoisonPayloads:
    """A raise here is a poison pill: the bus redelivers a payload no retry
    can repair. Every malformed shape must be ACKed and touch no rows.

    ``not-a-uuid`` is the one that bites: Django answers an uncoercible UUID
    with ``django.core.exceptions.ValidationError``, which is NOT a
    ``ValueError``, so a ``(ValueError, TypeError)``-only guard lets it out.
    """

    def _snapshot(self):
        return [
            sorted(model.objects.values_list("id", "uploaded_by_id"))
            for model in (Image, Video, File, Audio)
        ]

    def test_a_malformed_from_id_acks_and_moves_nothing(self, guest, survivor):
        _image(guest)
        before = self._snapshot()
        for bad in BAD_IDS:
            handle_user_merged(_event(from_user_id=bad, into_user_id=str(survivor.pk)))
        assert self._snapshot() == before

    def test_a_malformed_into_id_acks_and_moves_nothing(self, guest, survivor):
        _image(guest)
        before = self._snapshot()
        for bad in BAD_IDS:
            handle_user_merged(_event(from_user_id=str(guest.pk), into_user_id=bad))
        assert self._snapshot() == before

    def test_a_missing_id_acks_and_moves_nothing(self, guest, survivor):
        _image(guest)
        before = self._snapshot()
        handle_user_merged(_event())
        handle_user_merged(_event(from_user_id=str(guest.pk)))
        handle_user_merged(_event(into_user_id=str(survivor.pk)))
        assert self._snapshot() == before

    def test_an_empty_payload_object_acks(self, guest):
        event = MagicMock()
        event.payload = None
        event.event_id = "evt-empty"
        handle_user_merged(event)

    def test_a_self_merge_is_a_no_op(self, guest):
        row = _image(guest)
        handle_user_merged(_event(from_user_id=guest.pk, into_user_id=guest.pk))
        row.refresh_from_db()
        assert row.uploaded_by_id == guest.pk


class TestUnknownUsers:
    def test_an_event_about_users_with_no_media_here_does_nothing(self, survivor):
        stranger = User.objects.create_user(
            username="stranger", email="stranger@example.com", password="x"
        )
        theirs = _image(survivor, file_hash="77" * 32)

        handle_user_merged(_event(from_user_id=stranger.pk, into_user_id=survivor.pk))

        theirs.refresh_from_db()
        assert theirs.uploaded_by_id == survivor.pk
        assert Image.objects.count() == 1

    def test_a_survivor_with_no_user_row_yet_is_retried_not_dropped(self, guest):
        """The guest HAS media and nothing can point a FK at a user that does
        not exist here yet. Returning success would let the outbox mark the
        event delivered and lose the uploads, so the handler raises instead —
        the comm layer's retry signal."""
        import uuid

        _image(guest)
        with pytest.raises(MergeTargetNotReady):
            handle_user_merged(
                _event(from_user_id=guest.pk, into_user_id=str(uuid.uuid4()))
            )
        assert Image.objects.filter(uploaded_by_id=guest.pk).count() == 1


class TestLifecycleCheck:
    """stapel_core.lifecycle.E001 — an app that answers ``user.deleted`` and
    not ``user.merged`` is a system-check ERROR. Registered here so the pair
    cannot be broken by a later refactor without a red test."""

    def test_the_lifecycle_pair_check_is_green(self):
        from stapel_core.comm.lifecycle_checks import check_lifecycle_pairs

        assert check_lifecycle_pairs() == []


@pytest.mark.django_db
class TestAFoldAndTheCollector:
    """``released_at`` of the row that stays, when both accounts had the bytes."""

    def _merge(self, keeper_fields, guest_fields):
        from datetime import timedelta

        from django.utils import timezone

        from stapel_cdn.collection import collect_released
        from stapel_cdn.tests.test_collection import store, user

        guest, survivor = user("fold-guest"), user("fold-survivor")
        now = timezone.now()
        stamps = {"released": {"released_at": now, "owner_released_at": now, "unreferenced_since": now - timedelta(days=30)},
                  "never": {"released_at": None, "unreferenced_since": now - timedelta(days=30)},
                  "held": {"released_at": None, "unreferenced_since": None, "refs": ["a/b/1"]}}
        kept, folded = store(owner=survivor), store(owner=guest)
        type(kept).objects.filter(pk=kept.pk).update(**stamps[keeper_fields])
        type(kept).objects.filter(pk=folded.pk).update(**stamps[guest_fields])
        event = MagicMock(payload={"from_user_id": str(guest.pk), "into_user_id": str(survivor.pk)})
        handle_user_merged(event)
        kept.refresh_from_db()
        collect_released()
        return kept, type(kept).objects.filter(pk=kept.pk).exists()

    @pytest.mark.parametrize("keeper,guest,survives", [
        ("released", "never", True), ("released", "held", True), ("released", "released", False),
        ("never", "released", True), ("held", "never", True),
    ])
    def test_survival(self, keeper, guest, survives):
        kept, alive = self._merge(keeper, guest)
        assert alive is survives
        assert (kept.released_at is None) is survives

    #: (created, clock) in days ago, and released_at, of a row nothing holds.
    STATES = {
        "never, old": (100, 100, None), "never, newer": (20, 20, None),
        "never, fresh": (0, 0, None),
        "released": (100, 30, 30), "released by 0.35": (100, 30, None),
    }

    @pytest.mark.parametrize("keeper", STATES)
    @pytest.mark.parametrize("guest", STATES)
    def test_no_job_takes_a_fold_of_something_never_claimed(self, keeper, guest):
        """Collector and audit; and the sweep not before the fresher clock."""
        import os
        from datetime import timedelta

        from django.utils import timezone

        from stapel_cdn.collection import collect_released, collect_released_before_upgrade
        from stapel_cdn.services import sweep_unclaimed
        from stapel_cdn.tests.test_collection import store, user

        now = timezone.now()
        owners = {"keeper": user("s-keeper"), "guest": user("s-guest")}
        rows = {}
        for who, state in (("keeper", keeper), ("guest", guest)):
            created, clock, released = self.STATES[state]
            row = rows[who] = store(owner=owners[who])
            type(row).objects.filter(pk=row.pk).update(
                created_at=now - timedelta(days=created),
                unreferenced_since=now - timedelta(days=clock),
                released_at=None if released is None else now - timedelta(days=released),
                owner_released_at=None if released is None else now - timedelta(days=released),
            )
        handle_user_merged(MagicMock(payload={
            "from_user_id": str(owners["guest"].pk), "into_user_id": str(owners["keeper"].pk),
        }))
        if "never, fresh" in (keeper, guest):
            assert sweep_unclaimed()["objects_removed"] == 0
        collect_released()
        collect_released_before_upgrade(since=now - timedelta(days=4000), dry_run=False)
        kept = type(row).objects.filter(pk=rows["keeper"].pk).first()
        never = "never" in keeper or "never" in guest
        assert (kept is not None) is never
        assert os.path.exists(rows["keeper"].original.path) is never

    def test_a_fold_with_an_interrupted_deletion(self):
        """Either row may be without its files already."""
        import os

        from django.utils import timezone

        from stapel_cdn.tests.test_collection import store, user

        for ending in ("guest", "keeper"):
            owners = {who: user(f"i-{ending}-{who}") for who in ("guest", "keeper")}
            rows = {
                who: store(owner=o, name=f"{who}.pdf", file_hash=str(len(ending)) * 64)
                for who, o in owners.items()
            }
            type(rows[ending]).objects.filter(pk=rows[ending].pk).update(
                deleting_since=timezone.now()
            )
            os.remove(rows[ending].original.path)
            handle_user_merged(MagicMock(payload={
                "from_user_id": str(owners["guest"].pk),
                "into_user_id": str(owners["keeper"].pk),
            }))
            (left,) = File.objects.filter(uploaded_by=owners["keeper"])
            assert left.pk != rows[ending].pk and os.path.exists(left.original.path)

    @pytest.mark.parametrize("ending", [("guest",), ("keeper",), ("guest", "keeper")])
    def test_a_fold_that_cannot_be_finished_here_does_not_stop_the_merge(
        self, ending, settings, tmp_path, django_capture_on_commit_callbacks,
    ):
        """This process does not see the storage: everything else is carried over."""
        import os

        from django.utils import timezone

        from stapel_cdn.collection import collect_released
        from stapel_cdn.marks import account_pseudonym, still_held
        from stapel_cdn.storage import cdn_storage
        from stapel_cdn.storage_identity import state
        from stapel_cdn.tests.test_collection import store, user

        settings.MEDIA_ROOT = str(tmp_path / "served")
        owners = {who: user(f"b-{who}") for who in ("guest", "keeper")}
        rows = {who: store(owner=o, name=f"{who}.pdf") for who, o in owners.items()}
        other = store(owner=owners["guest"], file_hash="5" * 64)
        assert state(cdn_storage) == "verified"
        for who in ending:
            File.objects.filter(pk=rows[who].pk).update(deleting_since=timezone.now())
        event = MagicMock(payload={
            "from_user_id": str(owners["guest"].pk), "into_user_id": str(owners["keeper"].pk),
        })
        settings.MEDIA_ROOT = str(tmp_path / "elsewhere")
        for _ in range(2):
            handle_user_merged(event)
            live = {rows[who].pk for who in rows if who not in ending}
            theirs = File.objects.filter(uploaded_by=owners["keeper"], deleting_since=None)
            assert set(theirs.values_list("pk", flat=True)) == live | {other.pk}
            assert File.objects.count() == 3
            assert set(File.objects.values_list("file_hash", flat=True)) == {rows["guest"].file_hash, "5" * 64}
        assert still_held(account_pseudonym(owners["keeper"].pk))[0] == 1
        owners["guest"].delete()

        settings.MEDIA_ROOT = str(tmp_path / "served")
        collect_released()
        assert set(File.objects.values_list("pk", flat=True)) == live | {other.pk}
        assert all(os.path.exists(f.original.path) for f in File.objects.all())

    @pytest.mark.parametrize("ending", ["guest", "keeper"])
    def test_beside_an_ownerless_row_the_merge_is_redelivered(self, ending, settings, tmp_path):
        """Nothing moves, and the event succeeds after the deletion was finished."""
        import os

        from django.utils import timezone

        from stapel_cdn.collection import collect_released
        from stapel_cdn.storage import cdn_storage
        from stapel_cdn.storage_identity import state
        from stapel_cdn.tests.test_collection import store, user

        settings.MEDIA_ROOT = str(tmp_path / "served")
        owners = {who: user(f"o-{who}") for who in ("guest", "keeper")}
        rows = {who: store(owner=o, name=f"{who}.pdf") for who, o in owners.items()}
        ownerless = store(name="service.pdf")
        other = store(owner=owners["guest"], file_hash="5" * 64)
        assert state(cdn_storage) == "verified"
        File.objects.filter(pk=rows[ending].pk).update(deleting_since=timezone.now())
        event = MagicMock(payload={
            "from_user_id": str(owners["guest"].pk), "into_user_id": str(owners["keeper"].pk),
        })
        before = set(File.objects.values_list("pk", "uploaded_by", "file_hash"))

        settings.MEDIA_ROOT = str(tmp_path / "elsewhere")
        with pytest.raises(MergeTargetNotReady, match="redeliver"):
            handle_user_merged(event)
        assert set(File.objects.values_list("pk", "uploaded_by", "file_hash")) == before

        settings.MEDIA_ROOT = str(tmp_path / "served")
        collect_released()
        settings.MEDIA_ROOT = str(tmp_path / "elsewhere")
        handle_user_merged(event)
        live = rows["keeper" if ending == "guest" else "guest"]
        theirs = File.objects.filter(uploaded_by=owners["keeper"])
        assert set(theirs.values_list("pk", flat=True)) == {live.pk, other.pk}
        settings.MEDIA_ROOT = str(tmp_path / "served")
        assert all(os.path.exists(f.original.path) for f in (*theirs, ownerless))

    @pytest.mark.parametrize("how", ["commands", "0.35", "entity"])
    @pytest.mark.parametrize("held", ["keeper", "guest"])
    def test_a_later_release_does_not_free_a_fold_of_something_never_claimed(self, held, how):
        """One copy was held at the merge, the other never claimed. Unmerged,
        the second one stays; so do the bytes after the fold."""
        from datetime import timedelta

        from django.utils import timezone

        from stapel_cdn.collection import collect_released, collect_released_before_upgrade
        from stapel_cdn.erasure import erase
        from stapel_cdn.gdpr import CDNGDPRProvider
        from stapel_cdn.services import apply_ref_sync, sweep_unclaimed
        from stapel_cdn.tests.test_collection import HASH, store, user

        guest, survivor = user("l-guest"), user("l-survivor")
        rows = {"keeper": store(owner=survivor), "guest": store(owner=guest)}
        model, now = type(rows["keeper"]), timezone.now()
        uploaded = now - timedelta(days=90)
        model.objects.update(created_at=uploaded, unreferenced_since=uploaded)
        model.objects.filter(pk=rows[held].pk).update(refs=["rec/recording/5"], unreferenced_since=None)
        handle_user_merged(MagicMock(payload={
            "from_user_id": str(guest.pk), "into_user_id": str(survivor.pk),
        }))
        if how == "entity":
            assert erase("recording", "5")["objects_kept_referenced"] == 1
        else:
            apply_ref_sync("rec", "recording", "5", [f"file/{HASH}"], [])
        kept = model.objects.get()
        assert kept.refs == [] and kept.unreferenced_since is None and kept.released_at is None
        old = now - timedelta(days=30)
        if how == "0.35":  # writes the one stamp it knows
            model.objects.update(unreferenced_since=old)
        collect_released()
        collect_released_before_upgrade(since=now - timedelta(days=4000), dry_run=False)
        sweep_unclaimed()
        assert model.objects.filter(pk=kept.pk).exists()
        CDNGDPRProvider().delete(survivor.pk)
        assert not model.objects.exists()
