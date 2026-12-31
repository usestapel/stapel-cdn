import json
import logging
from pathlib import Path

from stapel_core.gdpr import GDPRProvider

logger = logging.getLogger(__name__)


class MediaErasureIncomplete(RuntimeError):
    """Bytes this module was asked to erase are still on disk.

    Raised instead of returning normally, because a normal return from
    :meth:`CDNGDPRProvider.delete` IS the receipt: stapel-gdpr's orchestrator
    reads it as "this section is erased" and lets the closure flip to
    ``DELETED``. Reporting an erasure that did not happen is worse than
    failing it — the row is what makes the file findable, and once the row is
    gone nobody can ever locate the personal data left behind.

    The caller (``actions.handle_user_deleted``) runs erasure and confirmation
    in one transaction, so this rolls the confirmation back with it and the
    at-least-once delivery retries. Erasure is idempotent: a retry removes
    whatever the previous attempt managed to remove.
    """


class StorageNotVerified(MediaErasureIncomplete):
    """This process does not see the storage the files are served from.

    Nothing was deleted: from here a missing file proves nothing
    (``stapel_cdn.storage_identity``). A process that sees the storage finishes
    it, by ``collect_released`` or by the repeated request. The class name is
    what the orchestrator records as the reason.
    """

    reason = "storage_not_verified"


class MediaStillReferenced(MediaErasureIncomplete):
    """Files of the erased account are still there after the erasure ran.

    Not a failure: they wait for the commit of a surrounding transaction
    (``stapel_cdn.marks`` deletes them right after it and sends the receipt), or
    were uploaded or claimed while the erasure ran. What stays for others is no
    reason (it is in the receipt). The class name is what
    the orchestrator records as the reason; the message counts the holders.
    ``counts`` is what was removed, still growing while files wait for a commit.
    """

    counts: dict = {}


class CDNGDPRProvider(GDPRProvider):
    section = 'media'

    def export(self, user_id: int) -> dict:
        from .models import File, Image, Video

        # source_metadata is the subject's own data (what their file carried,
        # GPS included): it belongs in their export (Art. 15) even though it
        # is never served anywhere else.
        images = list(Image.objects.filter(uploaded_by_id=user_id).values(
            'original_filename', 'file_extension', 'type',
            'original_width', 'original_height', 'original_size', 'created_at',
            'source_metadata',
        ))
        videos = list(Video.objects.filter(uploaded_by_id=user_id).values(
            'original_filename', 'file_extension',
            'original_width', 'original_height', 'original_size', 'duration', 'created_at',
        ))
        files = list(File.objects.filter(uploaded_by_id=user_id).values(
            'original_filename', 'file_extension', 'mime_type', 'original_size', 'created_at',
        ))
        return {
            'images': _serialize_dates(images),
            'videos': _serialize_dates(videos),
            'files':  _serialize_dates(files),
        }

    def export_to_staging(self, user_id: int, staging_dir: Path) -> list[Path]:
        """Export metadata JSON + copy original binary files."""
        from .models import File, Image, Video

        import shutil

        staging_dir.mkdir(parents=True, exist_ok=True)

        metadata: dict = {'images': [], 'videos': [], 'files': []}
        written: list[Path] = []

        for qs, key in [
            (Image.objects.filter(uploaded_by_id=user_id), 'images'),
            (Video.objects.filter(uploaded_by_id=user_id), 'videos'),
            (File.objects.filter(uploaded_by_id=user_id), 'files'),
        ]:
            for obj in qs:
                try:
                    if obj.original and obj.original.name:
                        dest = staging_dir / obj.original_filename
                        shutil.copy2(obj.original.path, dest)
                        written.append(dest)
                        entry = {
                            'filename': obj.original_filename,
                            'size':     obj.original_size,
                            'created_at': obj.created_at.isoformat(),
                        }
                        if getattr(obj, 'source_metadata', None) is not None:
                            entry['source_metadata'] = obj.source_metadata
                        metadata[key].append(entry)
                except (FileNotFoundError, ValueError):
                    pass

        meta_file = staging_dir / 'media_index.json'
        meta_file.write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2), encoding='utf-8',
        )
        written.append(meta_file)
        return written

    def purge_unreferenced(self, user_id: int, counts: dict | None = None) -> int:
        """Delete the user's media that nothing references (``refs == []``):
        binary + row. A step of :meth:`delete`, and as irreversible: not for
        the start of a closure, which can be cancelled. Idempotent. Returns
        the number of objects removed.

        Raises :class:`MediaErasureIncomplete` when a blob could not be
        unlinked. The unlink used to sit under ``except Exception: pass``,
        after which the row was deleted anyway and the object counted as
        removed — a fail-open in the one path whose entire contract is
        provable erasure, and an unrecoverable one: the row is the only
        record of where the file is, so deleting it turns a failed erasure
        into personal data nobody can ever find again. A blob that survives
        now keeps its row, and the failure is raised rather than counted.

        Runs over every media model (``erasure.media_models``) — ``Audio``
        included, which this loop used to skip: a user's recordings survived
        their own account erasure because the model was added after the loop
        was written and nothing named the set in one place.
        """
        from django.db.models import Q

        from .erasure import _destroy, _zero_counts, media_models
        from .stripping import StrayNames

        # Deletion is erasure._destroy — the one loop this module shares
        # with subject erasure and services.sweep_unclaimed: the blob is
        # unlinked only when no other row serves those content-addressed
        # bytes, and a blob that cannot be unlinked keeps its row so the
        # file stays findable (raised here as stranded, after the pass).
        counts, strays = _zero_counts() if counts is None else counts, StrayNames()
        stranded: list[str] = []
        held = 0
        for model in media_models():
            # Only delete files that have no refs from other content
            for obj in model.objects.filter(uploaded_by_id=user_id):
                refs = obj.refs if isinstance(obj.refs, list) else []
                if not refs:
                    try:
                        # Asked again under the lock: it may be claimed by now.
                        _destroy(obj, counts, recheck=Q(refs=[]), strays=strays)
                    except MediaErasureIncomplete as exc:
                        stranded.append(f"{model.__name__}:{obj.pk}")
                        held += isinstance(exc, StorageNotVerified)

        removed = counts["objects_removed"]
        if held:
            raise StorageNotVerified(
                f"{len(stranded)} media object(s) for user {user_id} were not deleted "
                f"({', '.join(stranded)}), {held} of them because this process does not see "
                f"the storage they are served from (storage_not_verified). This section is "
                f"NOT erased."
            )
        if stranded:
            raise MediaErasureIncomplete(
                f"{len(stranded)} media object(s) for user {user_id} still "
                f"hold their bytes on disk ({', '.join(stranded)}); their "
                f"rows were kept so the files remain findable. This section "
                f"is NOT erased."
            )
        return removed

    def delete(self, user_id: int) -> dict:
        """Erase this user's media, or raise. Returns what was removed.

        Returning normally is the receipt stapel-gdpr's orchestrator acts on,
        so it means that no object of this user is left, asked of the database
        after the deletions and not derived from them. The order:

        1. every upload of the account gets a mark (``stapel_cdn.marks``). From
           here on they are found again, also when a deletion fails and the
           user row is gone by the next attempt. An image that a service imported
           for it is none (``service_imports``): it goes after its last claim;
        2. unreferenced ones are deleted (:meth:`purge_unreferenced`);
        3. claims in the account's own name end (``erasure.disown``). A file
           that a claim of unknown owner or a holder in ``ERASURE_RETAINED_REFS``
           has, and that nobody else uploaded, stays for them and loses its
           uploader, private fields and file name;
        4. marked ones that nothing references any more are deleted;
        5. if anything is left, :class:`MediaStillReferenced` is raised.
           Everything above stays committed; a repeated call is cheap.

        ``objects_retained`` counts what stays, and ``not_deleted``, present
        only then, lists it with the reason (``marks.not_deleted``). It is not
        part of ``objects_removed``.
        """
        from django.db import transaction
        from django.db.models import Q

        from . import marks
        from .erasure import _destroy, _zero_counts, disown, media_models
        from .ownership import lock_contents
        from .stripping import StrayNames

        subject = marks.account_pseudonym(user_id)
        with transaction.atomic():
            for model in media_models():
                lock_contents(model, model.objects.filter(uploaded_by_id=user_id).values("file_hash"))
                for row in model.objects.filter(uploaded_by_id=user_id).order_by("pk"):
                    marks.mark(row, subject)
        counts, strays = _zero_counts(), StrayNames()
        counts["objects_anonymized"] = 0
        self.purge_unreferenced(user_id, counts)
        for model in media_models():
            theirs = list(model.objects.filter(uploaded_by_id=user_id).order_by("pk"))
            # And what an erasure by 0.36.2 or earlier left with its holders.
            left = marks.marked_rows(model, subject).filter(uploaded_by__isnull=True)
            for row in [*theirs, *left.exclude(refs=[]).order_by("pk")]:
                disown(row, subject, counts)
            for row in list(marks.marked_rows(model, subject).filter(refs=[]).order_by("pk")):
                _destroy(row, counts, recheck=Q(refs=[]), strays=strays)
        open_, retained, holders = marks.remains(marks.SUBJECT_ACCOUNT, user_id, subject)
        if open_:
            left = MediaStillReferenced(
                f"{open_} media object(s) of this account are left ("
                + ", ".join(f"{kind}: {n}" for kind, n in sorted(holders.items()))
                + "); those that nothing references go after the commit or with the "
                "next collect_released. This section is NOT erased yet."
            )
            left.counts = counts
            raise left
        transaction.on_commit(lambda: marks.settle(subject))
        return marks.with_not_deleted({
            "objects_removed": counts["objects_removed"],
            "objects_anonymized": counts["objects_anonymized"],
            "objects_retained": retained,
        }, subject, retained)

    def anonymize(self, user_id: int) -> None:
        # Handled in delete(): only a retained file stays, without its uploader.
        pass


def _serialize_dates(rows: list[dict]) -> list[dict]:
    return [
        {k: v.isoformat() if hasattr(v, 'isoformat') else v for k, v in row.items()}
        for row in rows
    ]
