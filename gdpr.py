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

    def purge_unreferenced(self, user_id: int) -> int:
        """Delete the user's media that nothing references (``refs == []``):
        binary + row. The grace-safe subset of :meth:`delete` — orphan
        uploads are served by nothing, so removing them is invisible to the
        rest of the platform. Idempotent. Returns the number of objects
        removed.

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
        from .erasure import _destroy, _zero_counts, media_models

        # Deletion is erasure._destroy — the one loop this module shares
        # with subject erasure and services.sweep_unclaimed: the blob is
        # unlinked only when no other row serves those content-addressed
        # bytes, and a blob that cannot be unlinked keeps its row so the
        # file stays findable (raised here as stranded, after the pass).
        counts = _zero_counts()
        stranded: list[str] = []
        for model in media_models():
            # Only delete files that have no refs from other content
            for obj in model.objects.filter(uploaded_by_id=user_id):
                refs = obj.refs if isinstance(obj.refs, list) else []
                if not refs:
                    try:
                        _destroy(obj, counts)
                    except MediaErasureIncomplete:
                        stranded.append(f"{model.__name__}:{obj.pk}")

        removed = counts["objects_removed"]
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
        so it must mean the bytes are gone. If :meth:`purge_unreferenced`
        could not unlink something, that exception propagates *before* the
        anonymisation pass below — which would otherwise strip
        ``uploaded_by`` off objects whose bytes are still on disk, destroying
        the last link between the file and the person it belongs to.

        The counts are what the ``gdpr.section.erased`` receipt carries for an
        ``account`` subject (``erasure.erase_account``) — "it says what it
        did", not "it says it ran". The base :class:`GDPRProvider` ignores a
        return value, so the orchestrator's in-process path is unaffected.
        """
        from .erasure import media_models

        removed = self.purge_unreferenced(user_id)
        anonymized = 0
        for model in media_models():
            # Files still referenced by other content — anonymise ownership,
            # and drop what the upload carried about its owner (an image's
            # source metadata holds the place it was taken).
            private = [f for f in getattr(model, 'PRIVATE_FIELDS', ())]
            for obj in model.objects.filter(uploaded_by_id=user_id):
                obj.uploaded_by = None
                for field in private:
                    setattr(obj, field, None)
                obj.save(update_fields=['uploaded_by', *private])
                anonymized += 1
        return {'objects_removed': removed, 'objects_anonymized': anonymized}

    def anonymize(self, user_id: int) -> None:
        # Handled in delete() — files still referenced lose uploaded_by link.
        pass


def _serialize_dates(rows: list[dict]) -> list[dict]:
    return [
        {k: v.isoformat() if hasattr(v, 'isoformat') else v for k, v in row.items()}
        for row in rows
    ]
