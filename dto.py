"""Data Transfer Objects for CDN API."""

from dataclasses import dataclass
from typing import Any, List, Optional


@dataclass
class ImageUploadResponse:
    """Successful image upload.

    Attributes:
        message: Confirmation message. Example: Image uploaded successfully
        image: Uploaded image object (serialized by ImageSerializer).
    """

    message: str
    image: Any


@dataclass
class VideoUploadResponse:
    """Successful video upload.

    Attributes:
        message: Confirmation message. Example: Video uploaded successfully
        video: Uploaded video object (serialized by VideoSerializer).
    """

    message: str
    video: Any


@dataclass
class AudioUploadResponse:
    """Successful audio (voice recording) upload.

    Attributes:
        message: Confirmation message. Example: Audio uploaded successfully
        audio: Uploaded recording object (serialized by AudioSerializer).
    """

    message: str
    audio: Any


@dataclass
class FileExistsResponse:
    """File existence check result.

    Attributes:
        exists: Whether the file exists. Example: true
        type: File type if found (image, video, audio or file). Example: image
        file: File object if found, null otherwise.
    """

    exists: bool
    type: Optional[str]
    file: Any


@dataclass
class DescribeManyResponse:
    """Batch render-metadata snapshots, plus the refs that resolved to nothing.

    Attributes:
        items: Snapshot per ref that resolved, keyed by ref. Example: {"avatar/<hash>": {"ref": "avatar/<hash>", "meta_status": "ok"}}
        missing: Refs that resolved to nothing — deleted, never existed, or malformed. Data, not an error. Example: ["product/deadbeef"]
    """

    items: Any
    missing: List[str]


@dataclass
class RefSyncRequest:
    """CDN reference sync request.

    Attributes:
        service: Service name. Example: auth
        entity_type: Entity type. Example: profile
        entity_id: Entity identifier. Example: 464
        old_hashes: Previous media references. Example: ["product/hash1", "product/hash2"]
        new_hashes: Current media references. Example: ["product/hash2", "product/hash3"]
        owner_id: Account in whose name the entity holds the files; null or absent when the caller does not say. Example: 42
        private: Whether the entity keeps its videos private; null or absent leaves it to the service. Example: true
    """

    service: str
    entity_type: str
    entity_id: str
    old_hashes: List[str]
    new_hashes: List[str]
    owner_id: Optional[str] = None
    private: Optional[bool] = None


@dataclass
class RefSyncResponse:
    """CDN reference sync result.

    Attributes:
        added: Number of refs added. Example: 1
        removed: Number of refs removed. Example: 1
        errors: List of unresolved media references. Example: ["product/nonexistent"]
        withheld: Videos that stay private although this claim is a public one; absent when there are none. Example: ["video/hash1"]
    """

    added: int
    removed: int
    errors: List[str]
    withheld: Optional[List[str]] = None


@dataclass
class FileUploadResponse:
    """Successful file upload.

    Attributes:
        message: Confirmation message. Example: File uploaded successfully
        file: Uploaded file object.
    """

    message: str
    file: Any
