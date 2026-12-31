"""
Custom storage backend for CDN files that doesn't add hash suffixes.
"""
import os

from django.core.exceptions import SuspiciousFileOperation
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage, Storage, default_storage
from django.utils.deconstruct import deconstructible


def is_there(storage, name: str) -> bool:
    """Whether ``storage`` has a file ``name``. ``FileSystemStorage.exists`` answers False
    for every error (no permission, I/O error, stale mount); here only "no such file" is
    an absence and the rest raises ``OSError``, for a caller that deletes or renames by it."""
    try:
        path = storage.path(name)
    except NotImplementedError:  # no local files: S3 and its like raise by themselves
        return storage.exists(name)
    return path_is_there(path)


def path_is_there(path: str) -> bool:
    """``os.path.lexists`` that raises on every error but "no such file"."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def store_beside(storage, name: str, content=None) -> str:
    """The path of a temporary file for ``name``, stored by ``storage`` itself, with
    ``content`` or empty. So its directories are where that storage has them, and they
    and the file have its permissions; the caller puts it under ``name``. For a storage
    with local paths; what an interrupted run left is replaced."""
    from .stripping import TEMP_SUFFIX

    temporary = name + TEMP_SUFFIX
    path = storage.path(temporary)
    if os.path.lexists(path):
        os.unlink(path)
    return storage.path(storage.save(temporary, ContentFile(b"") if content is None else content))


class OverwriteStorage(FileSystemStorage):
    """
    Custom storage that overwrites existing files instead of adding hash suffixes.
    This is used for CDN files where we want predictable filenames.
    """

    def get_available_name(self, name, max_length=None):
        """
        Return the given filename. If a file with this name already exists,
        delete it before saving the new one.

        ``max_length`` is HONOURED, and it was not always. Django's own
        ``get_available_name`` trims an over-long path to the column it is
        about to be written to; overriding it to return the name unchanged
        silently dropped that guarantee, so a generated path longer than the
        ``FileField``'s ``max_length`` reached Postgres as-is and came back as
        ``StringDataRightTruncation`` — a 500 on somebody's upload, from a
        filename they chose.

        The trim is DETERMINISTIC — the file root is cut, no random suffix is
        added — because predictable names are the whole reason this subclass
        exists. Two different names that trim to the same string can only
        collide inside one content-addressed directory, and that directory is
        the sha256 of the bytes: same directory plus same name means the same
        file, which is exactly the case this storage overwrites on purpose.

        ``upload_to`` already fits the path (``bounds.fit_stored_name``), so
        in the normal intake this is belt and braces. It is not redundant: a
        host that calls ``.save()`` on the field itself never goes through
        ``upload_to`` at all.
        """
        name = str(name).replace("\\", "/")
        if max_length is not None and len(name) > max_length:
            directory, filename = os.path.split(name)
            root, extension = os.path.splitext(filename)
            budget = max_length - len(directory) - len(os.sep if directory else "")
            if budget - len(extension) < 1:
                raise SuspiciousFileOperation(
                    f"Storage cannot fit {name!r} into max_length={max_length}: "
                    f"its directory alone is {len(directory)} characters. Widen "
                    "the column; trimming the filename cannot rescue this."
                )
            name = os.path.join(directory, root[: budget - len(extension)] + extension)

        # Delete the file if it already exists
        if self.exists(name):
            self.delete(name)
        return name

    def url(self, name):
        """The URL handed out for a stored name — never the public media path
        for a private or protected object (:func:`stapel_cdn.protected.stored_url`).
        """
        from .protected import stored_url

        return stored_url(name, super().url(name))

    def _save(self, name, content):
        """
        Save the file, overwriting if it exists.
        """
        # Delete existing file if present
        if self.exists(name):
            self.delete(name)
        return super()._save(name, content)


# Create a single instance of the custom storage
cdn_storage = OverwriteStorage()


def holder(storage, name):
    """The storage that holds ``name`` for a field on ``storage``."""
    return storage.holder(name) if isinstance(storage, VideoStorage) else storage


@deconstructible(path="stapel_cdn.storage.VideoStorage")
class VideoStorage(Storage):
    """The storage of a video's files: Django's default one, as it always was,
    except for a name in the private or protected tree. That is in
    :data:`cdn_storage` like every other private object, whatever the host's
    default storage is, so its URL is a signed link.
    """

    @staticmethod
    def holder(name):
        from .protected import is_private_name, is_protected_name

        rel = str(name or "").replace("\\", "/")
        return cdn_storage if is_private_name(rel) or is_protected_name(rel) else default_storage

    def __getattr__(self, attribute):
        # What Storage does not declare (``location``, ``bucket``).
        if attribute.startswith("__"):
            raise AttributeError(attribute)
        return getattr(default_storage, attribute)

    def open(self, name, mode="rb"):
        return self.holder(name).open(name, mode)

    def save(self, name, content, max_length=None):
        return self.holder(name or content.name).save(name, content, max_length=max_length)

    def get_valid_name(self, name):
        return default_storage.get_valid_name(name)

    def get_alternative_name(self, file_root, file_ext):
        return default_storage.get_alternative_name(file_root, file_ext)

    def get_available_name(self, name, max_length=None):
        return self.holder(name).get_available_name(name, max_length=max_length)

    def generate_filename(self, filename):
        return self.holder(filename).generate_filename(filename)

    def path(self, name):
        return self.holder(name).path(name)

    def delete(self, name):
        return self.holder(name).delete(name)

    def exists(self, name):
        return self.holder(name).exists(name)

    def listdir(self, path):
        return self.holder(path).listdir(path)

    def size(self, name):
        return self.holder(name).size(name)

    def url(self, name):
        return self.holder(name).url(name)

    def get_accessed_time(self, name):
        return self.holder(name).get_accessed_time(name)

    def get_created_time(self, name):
        return self.holder(name).get_created_time(name)

    def get_modified_time(self, name):
        return self.holder(name).get_modified_time(name)


video_storage = VideoStorage()
