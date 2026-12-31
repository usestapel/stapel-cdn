"""
Views for stapel-cdn service.

Guest (anonymous session) stance
--------------------------------
With ``AUTH_ANONYMOUS`` on, a guest session is ``is_authenticated``, so a bare
``IsAuthenticated`` says nothing about whether guests belong on a view
(``stapel_core.adoption`` E001/W002). For a *storage* module that question is
sharper than elsewhere, because the anonymous axis removes the only thing
that made an upload endpoint self-limiting: an account. A session costs one
unauthenticated POST to mint, so "authenticated upload" and "open file
hosting" become the same sentence. The five upload views here state their
answer, and the rule is:

    **a guest may upload the one artifact it legitimately owns — its own
    avatar — and nothing else.**

``FileExistsView`` is ``ANONYMOUS_ALLOWED`` for the same reason read the
other way round: it is the dedup check that precedes an upload, it answers
only about the caller's own rows, and refusing it to a guest who may upload
an avatar just makes that guest upload blind. Its gate is a composition
(``IsAuthenticated | IsServiceRequest``), which is why the static adoption
check could not see it and ``stapel_core.adoption.W003`` — the one that runs
the gate instead of reading it — could.

``AvatarUploadView`` is ``ANONYMOUS_ALLOWED``: it is the picture on the
guest's own profile (``stapel-profiles`` lets a guest own one, for the same
reason — a guest who types a display name before joining a call may
reasonably attach a face to it), it is a live surface in a real consumer,
and it is bounded three ways: the image validator, ``MAX_IMAGE_SIZE`` /
``MAX_IMAGE_PIXELS``, and SHA-256 deduplication, which makes a re-upload of
the same bytes cost no new storage at all.

The general-purpose intake — arbitrary images, videos, and
``GenericFileUploadView``'s 50 MB of *anything* — carries
:class:`~stapel_core.django.api.permissions.IsNotAnonymousUser`. None of it
is bounded to something a guest owns, and none of it is a guest flow in any
consumer; leaving it open would hand unmetered storage to an identity that
costs nothing to create.
"""

import functools
import logging
import os

from django.utils import timezone
from drf_spectacular.utils import OpenApiExample, OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import status
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView
from stapel_core.django.api.errors import (
    StapelErrorResponse,
    StapelErrorSerializer,
    StapelResponse,
    error_500_internal,
)
from stapel_core.django.api.views import SerializerSeamMixin
from stapel_core.django.api.permissions import (
    ANONYMOUS_ALLOWED,
    IsNotAnonymousUser,
    IsServiceRequest,
    IsStaffUser,
)

from django.core.exceptions import ValidationError

from stapel_cdn import bounds
from stapel_cdn.decoders import ImageDecoderUnavailable, ImageTooManyPixels, allowed_image_extensions
from stapel_cdn.errors import (
    ERR_400_FILE_HASH_REQUIRED,
    ERR_400_FILE_TYPE_NOT_ALLOWED,
    ERR_400_INVALID_FORMAT,
    ERR_400_IMAGE_TYPE_REQUIRED,
    ERR_400_INVALID_IMAGE_TYPE,
    ERR_400_MISSING_FIELDS,
    ERR_400_NO_FILE,
    ERR_400_TOO_MANY_REFS,
    ERR_403_QUOTA_EXCEEDED,
    ERR_404_MEDIA_NOT_FOUND,
    ERR_404_NO_IMAGES,
    ERR_413_FILE_TOO_LARGE,
    ERR_400_IMAGE_NOT_SANITIZABLE,
    ERR_400_IMAGE_TOO_MANY_PIXELS,
    ERR_503_IMAGE_DECODER_UNAVAILABLE,
    ERR_503_IMAGE_SANITIZER_BUSY,
    ERR_503_VIDEO_NOT_PROCESSED,
    ERR_503_VIDEO_TOOL_UNAVAILABLE,
)
from stapel_cdn.ownership import dedup_scope_q, quota_exceeded, still_there
from stapel_cdn.stripping import bind_upload, needs_strip
from stapel_cdn.validators import sniff_is_active_content, validate_image_file
from stapel_cdn.watermarks import request_site_key

from .dto import (
    AudioUploadResponse,
    DescribeManyResponse,
    FileExistsResponse,
    ImageUploadResponse,
    RefSyncResponse,
    VideoUploadResponse,
)
from .conf import DEFAULTS, cdn_settings
from .dto import (
    FileUploadResponse as FileUploadResponseDTO,
)
from .metadata import DESCRIBE_MANY_LIMIT
from .forksafety import LibvipsUnusableAfterFork
from .geostrip import (
    LocationStripBusy,
    LocationStripInterrupted,
    LocationStripRefused,
    LocationStripTooLarge,
    LocationStripTooManyPixels,
    LocationStripUnavailable,
    sanitize_file_upload,
    sanitize_upload,
)
from .ownership import create_media
from .video_clean import VideoToolBusy, VideoToolMissing, VideoUnreadable, clean_upload
from .storage_identity import mark_video_trees
from .video_place import forget_failed_upload
from .models import (
    Audio,
    File,
    Image,
    Video,
    get_default_upload_type,
    get_image_type_choices,
)
from ._examples import exists_examples, upload_examples
from .serializers import (
    AudioSerializer,
    AudioUploadResponseSerializer,
    AudioUploadSerializer,
    DescribeManyRequestSerializer,
    DescribeManyResponseSerializer,
    FileExistsResponseSerializer,
    FileExistsSerializer,
    FileModelSerializer,
    FileUploadResponseSerializer,
    FileUploadSerializer,
    ImageUploadRequestSerializer,
    ImageSerializer,
    ImageUploadResponseSerializer,
    RefSyncRequestSerializer,
    RefSyncResponseSerializer,
    VideoSerializer,
    VideoUploadResponseSerializer,
)

logger = logging.getLogger(__name__)


# ``SerializerSeamMixin`` is imported from ``stapel_core.django.api.views``
# (core 0.41.0 hoisted it into the canon). This module carried a byte-identical
# local copy until 0.16.0 — a seam every module reimplements is a seam that
# drifts, which is the whole reason it moved upstream.


def _over_size_cap(uploaded_file, cap) -> bool:
    """Whether *uploaded_file* fails the byte ceiling *cap*.

    A file that cannot state its size fails, rather than skipping the check:
    the previous form (``if uploaded_file.size and uploaded_file.size > cap``)
    let a ``size`` of ``None`` walk past the one gate that exists to keep an
    unbounded body from being read, hashed and stored. An unknown size is not
    evidence of a small file, and nothing downstream bounds the read either.
    A genuinely empty upload (``size == 0``) is not over any ceiling and is
    left to the format checks below.
    """
    size = getattr(uploaded_file, "size", None)
    return size is None or size > cap


def _validate_image_upload(uploaded_file):
    """Run cheap-to-expensive upload checks BEFORE hashing or storing.

    Order matters: size cap first (hashing an unbounded body is a DoS),
    then extension allowlist, then content verification (a libvips decode —
    the same decoder that will process the file) — a .jpg containing
    HTML/scripts must never reach storage.

    Returns an error response, or None when the file is acceptable.
    """
    if _over_size_cap(uploaded_file, cdn_settings.MAX_IMAGE_SIZE):
        logger.warning(
            "image upload refused: %s bytes over the MAX_IMAGE_SIZE cap of %s",
            getattr(uploaded_file, "size", None), cdn_settings.MAX_IMAGE_SIZE,
        )
        return StapelErrorResponse(413, ERR_413_FILE_TOO_LARGE)

    file_extension = os.path.splitext(uploaded_file.name)[1].lower()
    if file_extension not in allowed_image_extensions():
        logger.warning("image upload refused: extension %r is not allowed", file_extension[:16])
        return StapelErrorResponse(400, ERR_400_INVALID_FORMAT)

    try:
        validate_image_file(uploaded_file)
    except LibvipsUnusableAfterFork as exc:
        # This worker process cannot run libvips (forksafety): the operator's
        # problem, never the uploader's file.
        logger.error("image upload refused with 503: %s", exc)
        return StapelErrorResponse(
            503,
            ERR_503_IMAGE_DECODER_UNAVAILABLE,
            {"extension": os.path.splitext(uploaded_file.name)[1].lower() or "image"},
        )
    except ImageDecoderUnavailable as exc:
        # NOT the caller's fault, so not a 4xx and not "invalid format": this
        # deployment advertises an extension it has no decoder for. Logged at
        # ERROR because the only party who can fix it is an operator, and
        # checks.E004 already says the same thing at boot.
        logger.error(
            "image upload refused: no decoder for %s in this deployment "
            "(STAPEL_CDN['ALLOWED_IMAGE_EXTENSIONS'] advertises it) — %s",
            exc.extension,
            exc,
        )
        return StapelErrorResponse(
            503,
            ERR_503_IMAGE_DECODER_UNAVAILABLE,
            {"extension": exc.extension},
        )
    except ImageTooManyPixels as exc:
        logger.warning("image upload refused: %s", exc.messages[0])
        return _too_many_pixels(exc.width, exc.height, exc.cap)
    except ValidationError as exc:
        logger.warning("image upload refused as invalid format: %s", "; ".join(exc.messages)[:200])
        return StapelErrorResponse(400, ERR_400_INVALID_FORMAT)
    return None


def _too_many_pixels(width, height, cap):
    return StapelErrorResponse(
        400, ERR_400_IMAGE_TOO_MANY_PIXELS, {"width": width, "height": height, "max": cap}
    )


def _sanitize_refusal(exc):
    """The HTTP answer for an image the location-privacy pass refused."""
    if isinstance(exc, LocationStripUnavailable):
        # Not the uploader's file: geostrip logged the cause.
        response = StapelErrorResponse(
            503,
            ERR_503_IMAGE_DECODER_UNAVAILABLE,
            {"extension": getattr(exc, "extension", "") or "image"},
        )
        if isinstance(exc, LocationStripInterrupted):
            response["Retry-After"] = "5"  # timeout / OOM kill: capacity, may pass on retry
        return response
    logger.warning("image upload refused: %s", exc.reason)
    if isinstance(exc, LocationStripTooManyPixels):
        return _too_many_pixels(exc.width, exc.height, int(cdn_settings.MAX_IMAGE_PIXELS))
    if isinstance(exc, LocationStripBusy):
        response = StapelErrorResponse(503, ERR_503_IMAGE_SANITIZER_BUSY)
        response["Retry-After"] = "5"
        return response
    if isinstance(exc, LocationStripTooLarge):
        return StapelErrorResponse(413, ERR_413_FILE_TOO_LARGE)
    return StapelErrorResponse(400, ERR_400_IMAGE_NOT_SANITIZABLE)


def _validate_video_upload(uploaded_file):
    """Run cheap-to-expensive upload checks BEFORE hashing or storing.

    Same order and the same reasoning as :func:`_validate_image_upload`; the
    video path simply had none of it. It read the whole body and SHA-256'd it
    before consulting any bound at all, and the only ceiling behind that was
    the per-owner byte quota — which a deployment may switch off.

    There is no decode step here (no ffmpeg probe on the upload path yet), so
    the byte-level question is the one :func:`sniff_is_active_content` answers:
    every other intake asks it, and video was the single one that never did.
    Extension and Content-Type are both written by the caller, so a `.mp4`
    carrying HTML/script otherwise lands under the media root and is served
    from the media origin — see :class:`GenericFileUploadView` for the full
    version of that argument.

    Returns an error response, or None when the file is acceptable.
    """
    if _over_size_cap(uploaded_file, cdn_settings.MAX_VIDEO_SIZE):
        return StapelErrorResponse(413, ERR_413_FILE_TOO_LARGE)

    file_extension = os.path.splitext(uploaded_file.name)[1].lower()
    if file_extension not in cdn_settings.ALLOWED_VIDEO_EXTENSIONS:
        return StapelErrorResponse(400, ERR_400_INVALID_FORMAT)

    if sniff_is_active_content(uploaded_file):
        return StapelErrorResponse(400, ERR_400_FILE_TYPE_NOT_ALLOWED)

    return None


def _validate_audio_upload(uploaded_file):
    """Run cheap-to-expensive upload checks BEFORE hashing or storing.

    The same three questions every other intake in this module asks, in the
    same order and for the same reasons as :func:`_validate_video_upload`:
    the byte ceiling first (hashing an unbounded body is the DoS), then the
    extension allowlist, then the leading bytes.

    There is no decode here either — ffprobe runs asynchronously, after the
    row exists, because a voice message is usable the moment it is stored
    (cdn-modularity.md §7.2, passthrough). So the byte-level question is the
    one :func:`sniff_is_active_content` answers: extension and Content-Type
    are both written by the caller, and a `.webm` carrying HTML/script would
    otherwise land under the media root and be served from the media origin.

    Returns an error response, or None when the file is acceptable.
    """
    if _over_size_cap(uploaded_file, cdn_settings.MAX_AUDIO_SIZE):
        return StapelErrorResponse(413, ERR_413_FILE_TOO_LARGE)

    file_extension = os.path.splitext(uploaded_file.name)[1].lower()
    if file_extension not in cdn_settings.ALLOWED_AUDIO_EXTENSIONS:
        return StapelErrorResponse(400, ERR_400_INVALID_FORMAT)

    if sniff_is_active_content(uploaded_file):
        return StapelErrorResponse(400, ERR_400_FILE_TYPE_NOT_ALLOWED)

    return None


def _for_caller(serializer_class, request):
    """``serializer_class`` bound to the request it answers, so every URL it
    renders goes through :mod:`stapel_cdn.access` for that caller."""
    return functools.partial(serializer_class, context={"request": request})


@extend_schema(tags=["Images"])
class ImageUploadView(SerializerSeamMixin, APIView):
    """API endpoint for uploading images."""

    # General-purpose image intake, bound to nothing the caller owns. With a
    # free-to-mint anonymous identity this is open image hosting.
    permission_classes = [IsNotAnonymousUser]
    parser_classes = [MultiPartParser, FormParser]
    request_serializer_class = ImageUploadRequestSerializer
    response_serializer_class = ImageUploadResponseSerializer

    @extend_schema(
        operation_id="upload_image",
        summary="Upload an image",
        description="""Upload an image file for processing.

**Supported formats:** JPEG, PNG, GIF, WebP, BMP, HEIC, HEIF

**What happens on upload:**
1. File hash (SHA-256) is calculated for deduplication
2. If file already exists, returns existing image data (200 OK)
3. If new file, creates image record and generates variants via background task
4. Variants are generated in WebP format at multiple resolutions

**Generated variants (all WebP):**
- 16px, 32px, 64px, 120px - min-side thumbnails
- 160px, 240px, 480px, 560px, 720px, 1080px - w/h preview branches

**`variants_status` — read it before you render a variant URL.** Every
`variant_<size>_url` in this response is derived from `<type>/<hash>`, so
all of them are present and well-formed in the 201 that creates the row,
*before* the background task has written a single file. `variants_status`
is `"pending"` until generation succeeds and `"ready"` afterwards
(`variants_ready_at` carries the moment, null while pending). A `pending`
payload's variant URLs are a prediction, not a resource; poll the media ref
(`/file-exists/`) or fall back to `original_url` until it reads `ready`.
A row that stays `pending` is a broken pipeline, not a slow one — see
`checks.W008`.

**Request format:** `multipart/form-data` with `file` field

**Maximum file size:** `STAPEL_CDN["MAX_IMAGE_SIZE"]`, 20MB by default.
Enforced before the body is hashed; over it the answer is 413.

**Stored type:** the `type` form field, validated against
`STAPEL_CDN["ASSET_TYPES"]` (400 `error.400.invalid_image_type` otherwise).
Without it: `STAPEL_CDN["DEFAULT_UPLOAD_TYPE"]` when a deployment names one,
else the sole `ASSET_TYPES` entry. A deployment with several asset types and
no `DEFAULT_UPLOAD_TYPE` has no default: the request answers
400 `error.400.image_type_required`. A `DEFAULT_UPLOAD_TYPE` naming a value
absent from `ASSET_TYPES` is a misconfiguration: this endpoint answers 400 and
`stapel_cdn.assets.W014` reports it at boot.
""",
        request=ImageUploadRequestSerializer,
        responses={
            201: ImageUploadResponseSerializer,
            200: ImageUploadResponseSerializer,
            400: StapelErrorSerializer,
            401: StapelErrorSerializer,
            413: StapelErrorSerializer,
            500: StapelErrorSerializer,
        },
        examples=upload_examples("image", "Image"),
    )
    def post(self, request):  # noqa: R007
        """
        Upload an image file.
        Variants are automatically generated via Django signals.
        """
        # The caller names the type (`type` field). Without it the stored type
        # is DEFAULT_UPLOAD_TYPE, or the sole ASSET_TYPES entry; with several
        # types and nothing named there is no safe guess (the first entry
        # stored listing photos as avatars), so the request is refused.
        valid_types = [choice[0] for choice in get_image_type_choices()]
        requested = str(request.data.get("type") or "").strip()
        if requested:
            upload_type = requested
        else:
            upload_type = get_default_upload_type()
            if upload_type is None and len(valid_types) > 1:
                return StapelErrorResponse(400, ERR_400_IMAGE_TYPE_REQUIRED)
        if upload_type not in valid_types:
            return StapelErrorResponse(400, ERR_400_INVALID_IMAGE_TYPE)

        serializer = self.get_request_serializer_class()(data=request.data)
        serializer.is_valid(raise_exception=True)

        uploaded_file = serializer.validated_data["file"]

        error = _validate_image_upload(uploaded_file)
        if error:
            return error

        # Calculate file hash
        file_hash = Image.calculate_file_hash(uploaded_file)

        response_serializer_class = _for_caller(self.get_response_serializer_class(), request)

        # Owner-scoped dedup (CDN-02): "have these bytes been seen before?"
        # is answered only about objects this caller already owns.
        existing_image = still_there(Image.objects.filter(
            dedup_scope_q(request.user), file_hash=file_hash, type=upload_type
        ).first())
        if existing_image and not needs_strip(existing_image, uploaded_file):
            return StapelResponse(
                response_serializer_class(
                    ImageUploadResponse(
                        message="Image already exists", image=existing_image
                    )
                ),
                status=status.HTTP_200_OK,
            )

        try:
            uploaded_file = sanitize_upload(uploaded_file)
            # The caller's earlier copy of these bytes was never judged clean:
            # it takes the sanitised original instead of being reused as it is.
            bound = bind_upload(existing_image, uploaded_file) if existing_image else None
        except LocationStripRefused as exc:
            return _sanitize_refusal(exc)

        if bound:
            return StapelResponse(
                response_serializer_class(
                    ImageUploadResponse(message="Image already exists", image=bound)
                ),
                status=status.HTTP_200_OK,
            )

        over = quota_exceeded(request.user, uploaded_file.size)
        if over:
            return StapelErrorResponse(403, ERR_403_QUOTA_EXCEEDED, over)

        file_extension = os.path.splitext(uploaded_file.name)[1].lower()

        # Create Image record
        # Dimensions are calculated in model.save() via pyvips
        # Variants will be automatically generated via post_save signal
        try:
            image = create_media(
                Image,
                file_hash=file_hash,
                original_filename=bounds.fit_filename(
                    Image,
                    "original_filename",
                    getattr(uploaded_file, "client_name", uploaded_file.name),
                ),
                file_extension=bounds.fit(Image, "file_extension", file_extension),
                type=upload_type,
                original=uploaded_file,
                original_size=uploaded_file.size,
                uploaded_by=request.user,
                site_key=request_site_key(request),
            )
        except LocationStripRefused as exc:
            return _sanitize_refusal(exc)
        except Exception:
            return error_500_internal()

        return StapelResponse(
            response_serializer_class(
                ImageUploadResponse(message="Image uploaded successfully", image=image)
            ),
            status=status.HTTP_201_CREATED,
        )


@extend_schema(tags=["Videos"])
class VideoUploadView(SerializerSeamMixin, APIView):
    """API endpoint for uploading videos."""

    # The most expensive intake in the module (and transcoding is still to
    # come). Closed to a session that costs nothing to mint.
    permission_classes = [IsNotAnonymousUser]
    parser_classes = [MultiPartParser, FormParser]
    request_serializer_class = FileUploadSerializer
    response_serializer_class = VideoUploadResponseSerializer

    @extend_schema(
        operation_id="upload_video",
        summary="Upload a video",
        description="""Upload a video file for processing.

**Supported formats:** MP4, WebM, MOV, AVI, MKV

**What happens on upload:**
1. File hash (SHA-256) is calculated for deduplication
2. If file already exists, returns existing video data (200 OK)
3. The first picture and sound track are written to a new container without metadata.
   A file that cannot be read as a video answers 400; 503 may be sent again later
4. The video is private, with links that expire, until a holder claims it

**Request format:** `multipart/form-data` with `file` field

**Maximum file size:** `STAPEL_CDN["MAX_VIDEO_SIZE"]`, 100MB by default.
Enforced before the body is hashed; over it the answer is 413.
""",
        request={
            "multipart/form-data": {
                "type": "object",
                "properties": {
                    "file": {
                        "type": "string",
                        "format": "binary",
                        "description": "Video file to upload (mp4, webm, mov, avi, mkv, 3gp, m4v)",
                    }
                },
                "required": ["file"],
            }
        },
        responses={
            201: VideoUploadResponseSerializer,
            200: VideoUploadResponseSerializer,
            400: StapelErrorSerializer,
            401: StapelErrorSerializer,
            413: StapelErrorSerializer,
            500: StapelErrorSerializer,
            503: StapelErrorSerializer,
        },
        examples=upload_examples("video", "Video", "Video uploaded successfully"),
    )
    def post(self, request):  # noqa: R007
        """
        Upload a video file.
        """
        serializer = self.get_request_serializer_class()(data=request.data)
        serializer.is_valid(raise_exception=True)

        uploaded_file = serializer.validated_data["file"]

        # Size cap, extension allowlist and byte sniff run BEFORE the body is
        # read for hashing — hashing first is what made the cap unenforceable.
        error = _validate_video_upload(uploaded_file)
        if error:
            return error

        file_hash = Video.calculate_file_hash(uploaded_file)
        file_extension = os.path.splitext(uploaded_file.name)[1].lower()

        response_serializer_class = _for_caller(self.get_response_serializer_class(), request)

        # Owner-scoped dedup (CDN-02) — see ImageUploadView.
        existing_video = still_there(Video.objects.filter(
            dedup_scope_q(request.user), file_hash=file_hash
        ).first())
        if existing_video:
            return StapelResponse(
                response_serializer_class(
                    VideoUploadResponse(
                        message="Video already exists", video=existing_video
                    )
                ),
                status=status.HTTP_200_OK,
            )

        over = quota_exceeded(request.user, uploaded_file.size)
        if over:
            return StapelErrorResponse(403, ERR_403_QUOTA_EXCEEDED, over)

        # The file is stored without its metadata (video_clean) and, until a holder
        # claims it, where VIDEO_BEFORE_CLAIM says (video_place).
        try:
            with clean_upload(uploaded_file, file_extension) as clean:
                stored = uploaded_file if clean is None else clean
                video = create_media(
                    Video,
                    file_hash=file_hash,
                    original_filename=bounds.fit_filename(
                        Video, "original_filename", uploaded_file.name
                    ),
                    file_extension=bounds.fit(Video, "file_extension", file_extension),
                    original=stored,
                    original_size=stored.size,
                    location_stripped_at=None if clean is None else timezone.now(),
                    uploaded_by=request.user,
                )
        except VideoUnreadable as exc:
            logger.warning("video upload refused: %s", exc)
            return StapelErrorResponse(400, ERR_400_INVALID_FORMAT)
        except VideoToolMissing:
            logger.error("video upload refused: VIDEO_REQUIRE_CLEAN is on and there is no ffmpeg")
            return StapelErrorResponse(503, ERR_503_VIDEO_TOOL_UNAVAILABLE)
        except VideoToolBusy as exc:
            logger.error("video upload refused: %s", exc)
            response = StapelErrorResponse(503, ERR_503_VIDEO_NOT_PROCESSED)
            response["Retry-After"] = "5"
            return response
        except Exception:
            logger.exception("a video could not be stored")
            forget_failed_upload(file_hash)
            return error_500_internal()
        mark_video_trees()

        return StapelResponse(
            response_serializer_class(
                VideoUploadResponse(
                    message="Video uploaded successfully (variant generation not yet implemented)",
                    video=video,
                )
            ),
            status=status.HTTP_201_CREATED,
        )


@extend_schema(tags=["Audio"])
class AudioUploadView(SerializerSeamMixin, APIView):
    """API endpoint for uploading audio recordings (voice messages)."""

    # Members only, like every general-purpose intake here. The one upload a
    # guest owns is its avatar (see the module docstring); a voice message is
    # not that — it is arbitrary bytes attached to a conversation the guest
    # is not in, and a session costs one unauthenticated POST to mint.
    permission_classes = [IsNotAnonymousUser]
    parser_classes = [MultiPartParser, FormParser]
    request_serializer_class = AudioUploadSerializer
    response_serializer_class = AudioUploadResponseSerializer

    @extend_schema(
        operation_id="upload_audio",
        summary="Upload an audio recording",
        description="""Upload a voice recording (chat voice message, call note).

**Supported formats:** WebM, Ogg, Opus, M4A, MP3, WAV, FLAC, AAC
(`STAPEL_CDN["ALLOWED_AUDIO_EXTENSIONS"]`). WebM/Opus is what a browser's
`MediaRecorder` produces, so it is the shape a chat client sends by default.

**What happens on upload:**
1. Size cap, extension allowlist and byte sniff run BEFORE the body is hashed
2. File hash (SHA-256) is calculated for deduplication
3. If the caller already holds these bytes, the existing recording is
   returned (200 OK) and nothing new is stored
4. Otherwise the recording is stored **as-is** — passthrough, no transcode —
   and is immediately playable from `original_url`

**Store `ref` (`audio/<hash>`)**, not the numeric id: it is the handle
`cdn.describe` / `POST /describe/` resolve, and what a chat message carries.

**`duration` and `preview_b64` are filled in asynchronously.** The waveform
strip (ffmpeg `showwavespic`) and the measured duration (ffprobe) are
produced by a background pass, so the 201 that creates the row carries
`duration: null` and an empty `preview_b64`. That is not a broken upload:
the recording is already playable. Re-read the ref through `/describe/`
(or this response's `render_meta.meta_status`) to pick the waveform up. A
deployment with no ffmpeg leaves both empty forever, with the reason named
in `render_meta.meta_reason` rather than a fabricated zero.

**Request format:** `multipart/form-data` with `file` field

**Maximum file size:** `STAPEL_CDN["MAX_AUDIO_SIZE"]`, 50MB by default.
Enforced before the body is hashed; over it the answer is 413.

**Quota:** recordings count towards the per-owner object and byte ceilings
(`MAX_OBJECTS_PER_OWNER` / `MAX_BYTES_PER_OWNER`) like every other stored
object; over them the answer is 403.
""",
        request={
            "multipart/form-data": {
                "type": "object",
                "properties": {
                    "file": {
                        "type": "string",
                        "format": "binary",
                        "description": (
                            "Audio recording to upload (webm, ogg, opus, m4a, "
                            "mp3, wav, flac, aac)"
                        ),
                    }
                },
                "required": ["file"],
            }
        },
        responses={
            201: AudioUploadResponseSerializer,
            200: AudioUploadResponseSerializer,
            400: StapelErrorSerializer,
            401: StapelErrorSerializer,
            403: StapelErrorSerializer,
            413: StapelErrorSerializer,
            500: StapelErrorSerializer,
        },
        examples=upload_examples("audio", "Audio"),
    )
    def post(self, request):  # noqa: R007
        """Store one recording; the waveform/duration pass runs after."""
        serializer = self.get_request_serializer_class()(data=request.data)
        serializer.is_valid(raise_exception=True)

        uploaded_file = serializer.validated_data["file"]

        error = _validate_audio_upload(uploaded_file)
        if error:
            return error

        file_hash = Audio.calculate_file_hash(uploaded_file)
        file_extension = os.path.splitext(uploaded_file.name)[1].lower()

        response_serializer_class = _for_caller(self.get_response_serializer_class(), request)

        # Owner-scoped dedup (CDN-02) — see ImageUploadView.
        existing_audio = still_there(Audio.objects.filter(
            dedup_scope_q(request.user), file_hash=file_hash
        ).first())
        if existing_audio:
            return StapelResponse(
                response_serializer_class(
                    AudioUploadResponse(
                        message="Audio already exists", audio=existing_audio
                    )
                ),
                status=status.HTTP_200_OK,
            )

        over = quota_exceeded(request.user, uploaded_file.size)
        if over:
            return StapelErrorResponse(403, ERR_403_QUOTA_EXCEEDED, over)

        # The duration + waveform pass is queued by the post_save signal
        # (models.extract_audio_metadata_on_save) — never inline: ffmpeg on a
        # request thread turns every voice message into a synchronous
        # transcode, and the recording is usable without it.
        try:
            audio = create_media(
                Audio,
                file_hash=file_hash,
                original_filename=bounds.fit_filename(
                    Audio, "original_filename", uploaded_file.name
                ),
                file_extension=bounds.fit(Audio, "file_extension", file_extension),
                mime_type=bounds.fit(
                    Audio, "mime_type", (uploaded_file.content_type or "").strip().lower()
                ),
                original=uploaded_file,
                original_size=uploaded_file.size,
                uploaded_by=request.user,
            )
        except Exception:
            return error_500_internal()

        return StapelResponse(
            response_serializer_class(
                AudioUploadResponse(
                    message="Audio uploaded successfully", audio=audio
                )
            ),
            status=status.HTTP_201_CREATED,
        )


@extend_schema(tags=["Files"])
class FileExistsView(SerializerSeamMixin, APIView):
    """API endpoint for checking if a file exists by hash."""

    permission_classes = [IsAuthenticated | IsServiceRequest]
    # A guest belongs here, and the module's own rule is why: a guest may
    # upload the one artifact it legitimately owns, its avatar
    # (``AvatarUploadView``), and this is the dedup check that PRECEDES an
    # upload — "use this before uploading to avoid duplicate uploads". Refuse
    # it and the guest uploads blind, which costs more storage, not less.
    #
    # Every lookup below is ``uploaded_by=request.user``: the answer is about
    # the caller's own rows and nobody else's, it starts no job, sends no
    # mail and stores nothing. A guest that has uploaded nothing can only
    # ever be told "no".
    #
    # Declared rather than gated because the gate is a composition
    # (``IsAuthenticated | IsServiceRequest``), which is the shape
    # ``stapel_core.adoption.W003`` exists to catch and E001/W002 cannot see.
    stapel_anonymous_access = ANONYMOUS_ALLOWED
    # Request serializer applies to the POST body variant; GET reads query params.
    request_serializer_class = FileExistsSerializer
    response_serializer_class = FileExistsResponseSerializer

    def _exists_response(self, request, file_hash):
        """Resolve ``file_hash`` for the requesting user and build the response."""
        response_serializer_class = _for_caller(self.get_response_serializer_class(), request)

        # Check if image exists
        image = still_there(
            Image.objects.filter(file_hash=file_hash, uploaded_by=request.user).first()
        )
        if image:
            return StapelResponse(
                response_serializer_class(
                    FileExistsResponse(
                        exists=True, type="image", file=ImageSerializer(image, context={"request": request}).data
                    )
                ),
                status=status.HTTP_200_OK,
            )

        # Check if video exists
        video = still_there(
            Video.objects.filter(file_hash=file_hash, uploaded_by=request.user).first()
        )
        if video:
            return StapelResponse(
                response_serializer_class(
                    FileExistsResponse(
                        exists=True, type="video", file=VideoSerializer(video, context={"request": request}).data
                    )
                ),
                status=status.HTTP_200_OK,
            )

        # Check if an audio recording exists. This branch landed with the
        # audio intake (0.21.0): a dedup check that cannot see one of the
        # kinds it is meant to precede sends the caller to re-upload bytes
        # it already holds, which is the exact cost this endpoint exists to
        # avoid.
        audio = still_there(
            Audio.objects.filter(file_hash=file_hash, uploaded_by=request.user).first()
        )
        if audio:
            return StapelResponse(
                response_serializer_class(
                    FileExistsResponse(
                        exists=True, type="audio", file=AudioSerializer(audio, context={"request": request}).data
                    )
                ),
                status=status.HTTP_200_OK,
            )

        # Check if generic file exists
        file_obj = still_there(
            File.objects.filter(file_hash=file_hash, uploaded_by=request.user).first()
        )
        if file_obj:
            return StapelResponse(
                response_serializer_class(
                    FileExistsResponse(
                        exists=True,
                        type="file",
                        file=FileModelSerializer(file_obj, context={"request": request}).data,
                    )
                ),
                status=status.HTTP_200_OK,
            )

        return StapelResponse(
            response_serializer_class(
                FileExistsResponse(exists=False, type=None, file=None)
            ),
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        operation_id="check_file_exists_get",
        summary="Check if file exists (GET)",
        description="""Check if a file with the given hash already exists in the CDN.

Use this before uploading to avoid duplicate uploads.

**How to calculate hash:**
```python
import hashlib

def calculate_file_hash(file_content: bytes) -> str:
    return hashlib.sha256(file_content).hexdigest()
```

**Response:**
- `exists: true` - file found, returns file details
- `exists: false` - file not found, `type` and `file` are null
""",
        parameters=[
            OpenApiParameter(
                name="file_hash",
                type=str,
                location=OpenApiParameter.QUERY,
                required=True,
                description="SHA-256 hash of the file (64 hex characters)",
                examples=[
                    OpenApiExample(
                        name="Example hash",
                        value="e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
                    )
                ],
            )
        ],
        responses={
            200: FileExistsResponseSerializer,
            400: StapelErrorSerializer,
            401: StapelErrorSerializer,
        },
        examples=exists_examples(),
    )
    def get(self, request):  # noqa: R007
        """
        Check if a file exists by its hash.
        Query parameter: file_hash
        """
        file_hash = request.query_params.get("file_hash")

        if not file_hash:
            return StapelErrorResponse(400, ERR_400_FILE_HASH_REQUIRED)

        return self._exists_response(request, file_hash)

    @extend_schema(
        operation_id="check_file_exists_post",
        summary="Check if file exists (POST)",
        description="""Check if a file with the given hash already exists in the CDN.

Same as GET method but accepts hash in request body.
Useful when hash is very long or contains special characters.
""",
        request=FileExistsSerializer,
        responses={
            200: FileExistsResponseSerializer,
            400: StapelErrorSerializer,
            401: StapelErrorSerializer,
        },
        examples=exists_examples(),
    )
    def post(self, request):  # noqa: R007
        """
        Check if a file exists by its hash (POST method).
        Body parameter: file_hash
        """
        serializer = self.get_request_serializer_class()(data=request.data)
        serializer.is_valid(raise_exception=True)

        file_hash = serializer.validated_data["file_hash"]

        return self._exists_response(request, file_hash)


@extend_schema(tags=["Images"])
class AvatarUploadView(SerializerSeamMixin, APIView):
    """API endpoint for uploading avatar images."""

    permission_classes = [IsAuthenticated]
    # The one upload a guest legitimately owns: the picture on its own
    # profile, which stapel-profiles already lets a guest have. Live in a real
    # consumer — a meeting app's settings screen is reachable from the header a
    # guest sees. Bounded by the image validator, MAX_IMAGE_SIZE /
    # MAX_IMAGE_PIXELS, and SHA-256 dedup (re-uploading the same bytes costs
    # no new storage), so "free to mint a session" does not mean "free to
    # fill the disk".
    stapel_anonymous_access = ANONYMOUS_ALLOWED
    parser_classes = [MultiPartParser, FormParser]
    request_serializer_class = FileUploadSerializer
    response_serializer_class = ImageUploadResponseSerializer

    @extend_schema(
        operation_id="upload_avatar",
        summary="Upload an avatar image",
        description="""Upload an avatar image file for processing.

**Same as image upload but sets type to 'avatar'.**

**Supported formats:** JPEG, PNG, GIF, WebP, BMP, HEIC, HEIF

**Maximum file size:** `STAPEL_CDN["MAX_IMAGE_SIZE"]`, 20MB by default.
Enforced before the body is hashed; over it the answer is 413.
""",
        request={
            "multipart/form-data": {
                "type": "object",
                "properties": {
                    "file": {
                        "type": "string",
                        "format": "binary",
                        "description": "Avatar image file to upload",
                    }
                },
                "required": ["file"],
            }
        },
        responses={
            201: ImageUploadResponseSerializer,
            200: ImageUploadResponseSerializer,
            400: StapelErrorSerializer,
            401: StapelErrorSerializer,
            413: StapelErrorSerializer,
            500: StapelErrorSerializer,
        },
        examples=upload_examples("image", "Avatar"),
    )
    def post(self, request):  # noqa: R007
        """Upload an avatar image file. Sets type to 'avatar'."""
        serializer = self.get_request_serializer_class()(data=request.data)
        serializer.is_valid(raise_exception=True)

        uploaded_file = serializer.validated_data["file"]

        error = _validate_image_upload(uploaded_file)
        if error:
            return error

        file_hash = Image.calculate_file_hash(uploaded_file)

        response_serializer_class = _for_caller(self.get_response_serializer_class(), request)

        # Owner-scoped dedup (CDN-02) — see ImageUploadView.
        existing_image = still_there(Image.objects.filter(
            dedup_scope_q(request.user), file_hash=file_hash, type="avatar"
        ).first())
        if existing_image and not needs_strip(existing_image, uploaded_file):
            return StapelResponse(
                response_serializer_class(
                    ImageUploadResponse(
                        message="Avatar already exists", image=existing_image
                    )
                ),
                status=status.HTTP_200_OK,
            )

        try:
            uploaded_file = sanitize_upload(uploaded_file)
            # The caller's earlier copy of these bytes was never judged clean:
            # it takes the sanitised original instead of being reused as it is.
            bound = bind_upload(existing_image, uploaded_file) if existing_image else None
        except LocationStripRefused as exc:
            return _sanitize_refusal(exc)

        if bound:
            return StapelResponse(
                response_serializer_class(
                    ImageUploadResponse(message="Avatar already exists", image=bound)
                ),
                status=status.HTTP_200_OK,
            )

        over = quota_exceeded(request.user, uploaded_file.size)
        if over:
            return StapelErrorResponse(403, ERR_403_QUOTA_EXCEEDED, over)

        file_extension = os.path.splitext(uploaded_file.name)[1].lower()

        try:
            image = create_media(
                Image,
                file_hash=file_hash,
                original_filename=bounds.fit_filename(
                    Image,
                    "original_filename",
                    getattr(uploaded_file, "client_name", uploaded_file.name),
                ),
                file_extension=bounds.fit(Image, "file_extension", file_extension),
                type="avatar",
                original=uploaded_file,
                original_size=uploaded_file.size,
                uploaded_by=request.user,
                site_key=request_site_key(request),
            )
        except LocationStripRefused as exc:
            return _sanitize_refusal(exc)
        except Exception:
            return error_500_internal()

        return StapelResponse(
            response_serializer_class(
                ImageUploadResponse(message="Avatar uploaded successfully", image=image)
            ),
            status=status.HTTP_201_CREATED,
        )


@extend_schema(tags=["Images"])
class TypedImageUploadView(SerializerSeamMixin, APIView):
    """API endpoint for uploading images with a specific type."""

    # Caller-chosen `image_type` — general-purpose intake wearing a label, so
    # it follows ImageUploadView, not AvatarUploadView. A guest that needs an
    # avatar has the dedicated route above, which is the bounded one.
    permission_classes = [IsNotAnonymousUser]
    parser_classes = [MultiPartParser, FormParser]
    request_serializer_class = FileUploadSerializer
    response_serializer_class = ImageUploadResponseSerializer

    @extend_schema(
        operation_id="upload_typed_image",
        summary="Upload an image with specific type",
        description="""Upload an image file with a caller-chosen type.

**Supported formats:** JPEG, PNG, GIF, WebP, BMP, HEIC, HEIF

**Available types:** every entry of `STAPEL_CDN["ASSET_TYPES"]` — the same
setting `TypeEnum` in this document is generated from. The zero-infra
default is `("avatar",)`; anything else answers
`error.400.invalid_image_type`.

**Maximum file size:** `STAPEL_CDN["MAX_IMAGE_SIZE"]`, 20MB by default.
Enforced before the body is hashed; over it the answer is 413.
""",
        request={
            "multipart/form-data": {
                "type": "object",
                "properties": {
                    "file": {
                        "type": "string",
                        "format": "binary",
                        "description": "Image file to upload",
                    }
                },
                "required": ["file"],
            }
        },
        responses={
            201: ImageUploadResponseSerializer,
            200: ImageUploadResponseSerializer,
            400: StapelErrorSerializer,
            401: StapelErrorSerializer,
            413: StapelErrorSerializer,
            500: StapelErrorSerializer,
        },
        examples=upload_examples("image", "Image"),
    )
    def post(self, request, image_type):  # noqa: R007
        """Upload an image file with the specified type."""
        # Validate image type
        valid_types = [choice[0] for choice in get_image_type_choices()]
        if image_type not in valid_types:
            return StapelErrorResponse(400, ERR_400_INVALID_IMAGE_TYPE)

        serializer = self.get_request_serializer_class()(data=request.data)
        serializer.is_valid(raise_exception=True)

        uploaded_file = serializer.validated_data["file"]

        error = _validate_image_upload(uploaded_file)
        if error:
            return error

        file_hash = Image.calculate_file_hash(uploaded_file)

        response_serializer_class = _for_caller(self.get_response_serializer_class(), request)

        # Owner-scoped dedup (CDN-02) — see ImageUploadView.
        existing_image = still_there(Image.objects.filter(
            dedup_scope_q(request.user), file_hash=file_hash, type=image_type
        ).first())
        if existing_image and not needs_strip(existing_image, uploaded_file):
            return StapelResponse(
                response_serializer_class(
                    ImageUploadResponse(
                        message="Image already exists", image=existing_image
                    )
                ),
                status=status.HTTP_200_OK,
            )

        try:
            uploaded_file = sanitize_upload(uploaded_file)
            # The caller's earlier copy of these bytes was never judged clean:
            # it takes the sanitised original instead of being reused as it is.
            bound = bind_upload(existing_image, uploaded_file) if existing_image else None
        except LocationStripRefused as exc:
            return _sanitize_refusal(exc)

        if bound:
            return StapelResponse(
                response_serializer_class(
                    ImageUploadResponse(message="Image already exists", image=bound)
                ),
                status=status.HTTP_200_OK,
            )

        over = quota_exceeded(request.user, uploaded_file.size)
        if over:
            return StapelErrorResponse(403, ERR_403_QUOTA_EXCEEDED, over)

        file_extension = os.path.splitext(uploaded_file.name)[1].lower()

        try:
            image = create_media(
                Image,
                file_hash=file_hash,
                original_filename=bounds.fit_filename(
                    Image,
                    "original_filename",
                    getattr(uploaded_file, "client_name", uploaded_file.name),
                ),
                file_extension=bounds.fit(Image, "file_extension", file_extension),
                type=image_type,
                original=uploaded_file,
                original_size=uploaded_file.size,
                uploaded_by=request.user,
                site_key=request_site_key(request),
            )
        except LocationStripRefused as exc:
            return _sanitize_refusal(exc)
        except Exception:
            return error_500_internal()

        return StapelResponse(
            response_serializer_class(
                ImageUploadResponse(message="Image uploaded successfully", image=image)
            ),
            status=status.HTTP_201_CREATED,
        )


@extend_schema(tags=["Images"])
class RandomImageView(SerializerSeamMixin, APIView):
    """API endpoint for getting a random image of a specific type."""

    permission_classes = [IsStaffUser]
    request_serializer_class = None  # GET only — no request body
    response_serializer_class = ImageSerializer

    @extend_schema(
        operation_id="random_image",
        summary="Get random image by type",
        description="""Get a random image of the specified type.

**Available types:** every entry of `STAPEL_CDN["ASSET_TYPES"]` — the same
setting `TypeEnum` in this document is generated from. The zero-infra
default is `("avatar",)`; anything else answers
`error.400.invalid_image_type`.

**Requires:** Staff user or API key authentication.

**Use case:** Admin UI for quickly selecting test images.
""",
        responses={
            200: ImageSerializer,
            400: StapelErrorSerializer,
            404: StapelErrorSerializer,
            401: StapelErrorSerializer,
            403: StapelErrorSerializer,
        },
    )
    def get(self, request, image_type):  # noqa: R007
        """Get a random image of the given type."""
        # Validate image type
        valid_types = [choice[0] for choice in get_image_type_choices()]
        if image_type not in valid_types:
            return StapelErrorResponse(400, ERR_400_INVALID_IMAGE_TYPE)

        # Get random image of this type
        image = (
            Image.objects.filter(
                type=image_type, is_processed=True, deleting_since__isnull=True
            )
            .order_by("?")
            .first()
        )
        if not image:
            return StapelErrorResponse(404, ERR_404_NO_IMAGES)

        return StapelResponse(
            self.get_response_serializer_class()(image, context={"request": request}),
            status=status.HTTP_200_OK,
        )


#: Legacy module-level aliases for the generic-file intake limits. The values
#: now live in the ``STAPEL_CDN`` namespace (``MAX_FILE_SIZE``,
#: ``ALLOWED_FILE_EXTENSIONS``, ``ALLOWED_FILE_MIME_TYPES``) so an operator can
#: shrink "50 MB of anything" without forking the view; these names are kept
#: for host projects importing them and are resolved at call time, not here.
MAX_GENERIC_FILE_SIZE = DEFAULTS["MAX_FILE_SIZE"]
ALLOWED_FILE_EXTENSIONS = frozenset(DEFAULTS["ALLOWED_FILE_EXTENSIONS"])
ALLOWED_MIME_TYPES = frozenset(DEFAULTS["ALLOWED_FILE_MIME_TYPES"])


#: Ref prefixes that route to `Image`. Read fresh from
#: `STAPEL_CDN["ASSET_TYPES"]` on every call — NOT a module constant.
#:
#: This was `{"product", "avatar"}` until 0.23.0: a frozen copy of a setting,
#: sitting beside `services._image_ref_prefixes()`, which had been fixed for
#: exactly this reason and whose own docstring says so. A deployment with a
#: third asset type resolved `<third>/<hash>` one way through `services` and
#: another way through this view. Same defect, same file family, twice.
#: `tests/test_asset_types_are_never_frozen.py` is the gate: it configures a
#: type no literal could contain and requires every seam to honour it.
#:
#: Imported inside the function, like every other `services` use in this
#: module — `services` imports back from here at module scope.


def _batch_resolve_media(ref_strings, for_update=False):
    """
    Batch-resolve media reference strings to model instances.

    Ref format: <prefix>/<hash>
      - product/<hash>, avatar/<hash> → Image (prefix = image type)
      - video/<hash>                  → Video
      - file/<hash>                   → File

    Returns dict: ref_str → instance (missing refs are absent).

    A ref names *content*, and owner-scoped dedup (see ``ownership``) means the
    same content can be held by more than one principal. Resolution is pinned
    to the oldest row for the content — one canonical carrier per ref — so that
    reference tracking cannot drift onto a different row between two calls and
    leave an entity's reference recorded against an object nobody looks up.
    """
    image_lookups = {}  # (type, hash) → ref_str
    video_lookups = {}  # hash → ref_str
    file_lookups = {}  # hash → ref_str

    from .services import image_ref_prefixes

    image_prefixes = image_ref_prefixes()

    for ref_str in ref_strings:
        parts = ref_str.split("/")
        if len(parts) != 2:
            continue
        prefix, file_hash = parts
        if prefix in image_prefixes:
            image_lookups[(prefix, file_hash)] = ref_str
        elif prefix == "video":
            video_lookups[file_hash] = ref_str
        elif prefix == "file":
            file_lookups[file_hash] = ref_str

    from django.db.models import Q

    result = {}

    # Batch-fetch images
    if image_lookups:
        q = Q()
        for img_type, file_hash in image_lookups:
            q |= Q(type=img_type, file_hash=file_hash)
        qs = Image.objects.filter(q).order_by("created_at", "pk")
        if for_update:
            qs = qs.select_for_update()
        for obj in qs:
            if obj.deleting_since:
                continue
            key = (obj.type, obj.file_hash)
            if key in image_lookups and image_lookups[key] not in result:
                result[image_lookups[key]] = obj

    # Batch-fetch videos
    if video_lookups:
        qs = Video.objects.filter(file_hash__in=video_lookups.keys()).order_by(
            "created_at", "pk"
        )
        if for_update:
            qs = qs.select_for_update()
        for obj in qs:
            if obj.deleting_since:
                continue
            if obj.file_hash in video_lookups and video_lookups[obj.file_hash] not in result:
                result[video_lookups[obj.file_hash]] = obj

    # Batch-fetch files
    if file_lookups:
        qs = File.objects.filter(file_hash__in=file_lookups.keys()).order_by(
            "created_at", "pk"
        )
        if for_update:
            qs = qs.select_for_update()
        for obj in qs:
            if obj.deleting_since:
                continue
            if obj.file_hash in file_lookups and file_lookups[obj.file_hash] not in result:
                result[file_lookups[obj.file_hash]] = obj

    return result


@extend_schema(tags=["Refs"])
class RefSyncView(SerializerSeamMixin, APIView):
    """Sync CDN references for media files."""

    permission_classes = [IsServiceRequest]
    request_serializer_class = RefSyncRequestSerializer
    response_serializer_class = RefSyncResponseSerializer

    @extend_schema(
        operation_id="sync_refs",
        summary="Sync media references",
        description="Add/remove reference tracking for media files. Used by other services to track which entities reference which media.",
        request=RefSyncRequestSerializer,
        responses={200: RefSyncResponseSerializer},
    )
    def post(self, request):  # noqa: R007
        serializer = self.get_request_serializer_class()(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        if not data.service or not data.entity_type or not data.entity_id:
            return StapelErrorResponse(400, ERR_400_MISSING_FIELDS)

        from .services import apply_ref_sync

        result = apply_ref_sync(
            service=data.service,
            entity_type=data.entity_type,
            entity_id=str(data.entity_id),
            old_hashes=list(data.old_hashes or []),
            new_hashes=list(data.new_hashes or []),
            owner_id=data.owner_id,
            private=data.private,
        )
        dto = RefSyncResponse(
            added=result["added"],
            removed=result["removed"],
            errors=result["errors"],
            withheld=result.get("withheld"),
        )
        return StapelResponse(
            self.get_response_serializer_class()(dto), status=status.HTTP_200_OK
        )


@extend_schema(tags=["Files"])
class GenericFileUploadView(SerializerSeamMixin, APIView):
    """API endpoint for uploading generic files (documents, archives, etc.)."""

    # 50 MB of arbitrary bytes with no type restriction — the plainest "open
    # file hosting" shape in the module.
    permission_classes = [IsNotAnonymousUser]
    parser_classes = [MultiPartParser, FormParser]
    request_serializer_class = None  # reads request.FILES["file"] directly
    response_serializer_class = FileUploadResponseSerializer

    @extend_schema(
        operation_id="upload_file",
        summary="Upload a file",
        description="Upload a generic file (document, archive, etc.).",
        request={
            "multipart/form-data": {
                "type": "object",
                "properties": {
                    "file": {
                        "type": "string",
                        "format": "binary",
                        "description": "File to upload",
                    }
                },
                "required": ["file"],
            }
        },
        responses={
            201: FileUploadResponseSerializer,
            200: FileUploadResponseSerializer,
            400: StapelErrorSerializer,
        },
        examples=upload_examples("file", "File"),
    )
    def post(self, request):  # noqa: R007
        if "file" not in request.FILES:
            return StapelErrorResponse(400, ERR_400_NO_FILE)

        uploaded_file = request.FILES["file"]

        if uploaded_file.size > cdn_settings.MAX_FILE_SIZE:
            return StapelErrorResponse(400, ERR_400_INVALID_FORMAT)

        file_extension = os.path.splitext(uploaded_file.name)[1].lower()
        if file_extension not in set(cdn_settings.ALLOWED_FILE_EXTENSIONS):
            return StapelErrorResponse(400, ERR_400_INVALID_FORMAT)

        # No `if content_type and ...`: the allowlist used to run ONLY when the
        # caller volunteered a value, so omitting the part header opted out of
        # it entirely — a gate any client could decline. An absent type is not
        # an allowed type; a caller that will not say what it is sending is
        # refused like one that names something off the list.
        content_type = (uploaded_file.content_type or "").strip().lower()
        if content_type not in set(cdn_settings.ALLOWED_FILE_MIME_TYPES):
            return StapelErrorResponse(400, ERR_400_INVALID_FORMAT)

        # Extension and Content-Type are both caller-supplied, so neither says
        # anything about the bytes. Everything under the media root is served
        # by path, and a browser that is handed markup will run it in the media
        # origin regardless of the name it was stored under — so the actual
        # leading bytes get the last word.
        if sniff_is_active_content(uploaded_file):
            return StapelErrorResponse(400, ERR_400_FILE_TYPE_NOT_ALLOWED)

        file_hash = File.calculate_file_hash(uploaded_file)

        response_serializer_class = _for_caller(self.get_response_serializer_class(), request)

        # Owner-scoped dedup (CDN-02) — see ImageUploadView.
        existing = still_there(File.objects.filter(
            dedup_scope_q(request.user), file_hash=file_hash
        ).first())
        if existing and not needs_strip(existing, uploaded_file):
            return StapelResponse(
                response_serializer_class(
                    FileUploadResponseDTO(message="File already exists", file=existing)
                ),
                status=status.HTTP_200_OK,
            )

        # An image sent as a file carries the same metadata as one sent as an
        # image. The bytes decide, not the name; everything else is stored as
        # received.
        client_name = uploaded_file.name
        try:
            uploaded_file = sanitize_file_upload(uploaded_file)
            bound = bind_upload(existing, uploaded_file) if existing else None
        except LocationStripRefused as exc:
            return _sanitize_refusal(exc)

        if bound:
            return StapelResponse(
                response_serializer_class(
                    FileUploadResponseDTO(message="File already exists", file=bound)
                ),
                status=status.HTTP_200_OK,
            )

        over = quota_exceeded(request.user, uploaded_file.size)
        if over:
            return StapelErrorResponse(403, ERR_403_QUOTA_EXCEEDED, over)

        # File.save corrects name, extension and type of a re-encoded image.
        try:
            file_obj = create_media(
                File,
                file_hash=file_hash,
                original_filename=bounds.fit_filename(File, "original_filename", client_name),
                file_extension=bounds.fit(File, "file_extension", file_extension),
                mime_type=content_type,
                original=uploaded_file,
                original_size=uploaded_file.size,
                uploaded_by=request.user,
            )
        except LocationStripRefused as exc:
            return _sanitize_refusal(exc)
        except Exception:
            return error_500_internal()

        return StapelResponse(
            response_serializer_class(
                FileUploadResponseDTO(
                    message="File uploaded successfully", file=file_obj
                )
            ),
            status=status.HTTP_201_CREATED,
        )


class DescribeThrottle(ScopedRateThrottle):
    """``ScopedRateThrottle`` whose rate comes from ``STAPEL_CDN`` (lazily).

    DRF resolves scoped rates from the global ``DEFAULT_THROTTLE_RATES``
    setting, which a library module cannot own, so the rate is read from this
    module's own namespace instead (``DESCRIBE_THROTTLE``).

    A caller with no identity gets ``DESCRIBE_ANON_THROTTLE``, and gets it
    under every guard: the view checks throttles before permissions (see
    :meth:`DescribeMediaView.check_permissions`), so the rate bounds anonymous
    hammering of the default guard as well as being the only brake left when a
    deployment opens ``DESCRIBE_PERMISSIONS`` for public media.
    """

    scope = "cdn_describe"

    def allow_request(self, request, view):
        self._request = request
        return super().allow_request(request, view)

    def get_rate(self):
        user = getattr(getattr(self, "_request", None), "user", None)
        if user is not None and not user.is_authenticated:
            anon_rate = cdn_settings.DESCRIBE_ANON_THROTTLE
            if anon_rate:
                return anon_rate
        return cdn_settings.DESCRIBE_THROTTLE


@extend_schema(tags=["Media"])
class DescribeMediaView(SerializerSeamMixin, APIView):
    """Batch render-metadata for refs the caller holds — the browser's describe.

    ``cdn.describe`` / ``cdn.describe_many`` are comm Functions, and a browser
    cannot reach the comm bus. Without this endpoint a client could only ever
    see ``render_meta`` for something it had just uploaded itself (inline in
    the upload response) or for whatever a consuming module chose to
    put into its own serializer — which is why a chat bubble holding
    somebody else's ``<prefix>/<hash>`` had nothing to draw. Same batch body
    (:func:`stapel_cdn.services.describe_refs`), same ceiling, same
    ``missing``-as-data posture as the comm Function. One difference: this
    door answers a browser, so a private or protected object's URLs reach
    only its owner or a service caller (:mod:`stapel_cdn.access`); anyone
    else gets its metadata with ``meta_reason: "not_authorized"``.

    **Guard.** ``STAPEL_CDN["DESCRIBE_PERMISSIONS"]`` at request time rather
    than pinned at import, defaulting to the seam the read endpoints use
    (signed in, guest sessions included, or an internal service call). Setting
    ``permission_classes`` on a subclass still wins — the setting is the
    default, not a ceiling. What the snapshot discloses and why that seam
    fits it is written down beside the setting in ``conf.py``.

    **Throttle.** Batch size is response size, so the rate bounds bytes, not
    just queries. A refusal is ``error.429.too_many_requests`` with
    ``retry_after`` — the envelope core's exception handler puts on every
    throttled endpoint of the fleet, with ``Retry-After`` and the param
    carrying the one number DRF computed.
    """

    #: ``None`` means "ask the settings"; a list pins the view.
    permission_classes = None
    throttle_classes = [DescribeThrottle]
    throttle_scope = "cdn_describe"
    request_serializer_class = DescribeManyRequestSerializer
    response_serializer_class = DescribeManyResponseSerializer

    def get_permissions(self):
        if self.permission_classes is not None:
            return super().get_permissions()
        from django.utils.module_loading import import_string

        return [
            import_string(dotted_path)()
            for dotted_path in (cdn_settings.DESCRIBE_PERMISSIONS or [])
        ]

    #: Set once per request, because DRF calls ``check_throttles`` after the
    #: permission check this class already threw it in front of.
    _throttles_checked = False

    def check_permissions(self, request):
        """Throttle first, then guard.

        DRF's order is permissions then throttles, which makes
        ``DESCRIBE_ANON_THROTTLE`` unreachable under the shipped guard: an
        anonymous caller is refused at the permission and never reaches a
        throttle, so the rate could only ever brake a deployment that had
        opened ``DESCRIBE_PERMISSIONS``. Checking here bounds anonymous
        hammering too, and the request is still counted exactly once.
        """
        self.check_throttles(request)
        super().check_permissions(request)

    def check_throttles(self, request):
        if self._throttles_checked:
            return
        self._throttles_checked = True
        super().check_throttles(request)

    @extend_schema(
        operation_id="describe_media",
        summary="Render metadata for a batch of media refs",
        description=f"""Resolve up to {DESCRIBE_MANY_LIMIT} media refs to the
render-metadata snapshot a UI needs to draw them with no second round trip and
no layout jump: aspect box, byte size, an inline `preview_b64` placeholder,
`preview_kind` (known even while `preview_b64` is still null, so the box can be
reserved in the right shape), and `duration_ms` for time-based media.

This is the HTTP form of the `cdn.describe_many` comm Function and returns the
identical object — the same snapshot the upload endpoints inline as
`render_meta`.

**Unknown refs are data, not an error.** A ref that was deleted, never stored,
or is malformed comes back in `missing`; the call still succeeds and the other
snapshots still arrive, so one dead attachment does not cost a page its other
thirty-nine.

**Duplicates collapse** before the {DESCRIBE_MANY_LIMIT}-ref ceiling is
applied. Over the ceiling the answer is `error.400.too_many_refs` with `count`
and `max` in the params — page the batch. The ceiling exists because every
snapshot may inline a preview, so batch size is response size.

**Private and protected objects.** URLs to their bytes are returned only to
the caller holding the ref (its uploader) or a service caller
(`STAPEL_CDN["PRIVATE_URL_AUDIENCE"]`). Anyone else gets the snapshot's
metadata with `meta_reason: "not_authorized"` and no URL, and of a private video
no `preview_b64` — the batch is not
refused, so public items in it still describe. A front end draws someone
else's private media through the service that decides who may see it.

**Keep the facts, not the URLs.** Geometry, size, duration and the preview do
not expire; a URL to a private object is signed and does.
""",
        request=DescribeManyRequestSerializer,
        responses={
            200: DescribeManyResponseSerializer,
            400: StapelErrorSerializer,
            401: StapelErrorSerializer,
            403: StapelErrorSerializer,
            429: StapelErrorSerializer,
        },
        examples=[
            OpenApiExample(
                name="Describe three attachments, one of them gone",
                request_only=True,
                value={
                    "refs": [
                        "avatar/" + "a1" * 32,
                        "video/" + "b2" * 32,
                        "product/" + "c3" * 32,
                    ]
                },
            ),
            OpenApiExample(
                name="One resolved, one missing",
                response_only=True,
                status_codes=["200"],
                value={
                    "items": {
                        "avatar/" + "a1" * 32: {
                            "ref": "avatar/" + "a1" * 32,
                            "kind": "image",
                            "mime": "image/jpeg",
                            "ext": ".jpg",
                            "bytes": 51234,
                            "width": 1600,
                            "height": 900,
                            "aspect": 1.777778,
                            "square": False,
                            "animated": False,
                            "duration_ms": None,
                            "preview_b64": "data:image/webp;base64,UklGRh...",
                            "preview_kind": "blur",
                            "poster_url": None,
                            "meta_status": "ok",
                            "meta_reason": None,
                            "variants": [],
                        }
                    },
                    "missing": ["product/" + "c3" * 32],
                },
            ),
        ],
    )
    def post(self, request):
        from .access import viewer_from_request
        from .services import DescribeBatchTooLarge, describe_refs

        serializer = self.get_request_serializer_class()(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            result = describe_refs(
                serializer.validated_data["refs"],
                viewer=viewer_from_request(request),
            )
        except DescribeBatchTooLarge as exc:
            return StapelErrorResponse(
                400,
                ERR_400_TOO_MANY_REFS,
                {"count": exc.count, "max": exc.limit},
            )

        return StapelResponse(
            self.get_response_serializer_class()(
                DescribeManyResponse(
                    items=result["items"], missing=result["missing"]
                )
            ),
            status=status.HTTP_200_OK,
        )


def _protected_file_response(path: str):
    """Stream a protected file whole; never cacheable by a shared cache."""
    from django.http import FileResponse

    from .protected import served_content_type

    response = FileResponse(
        open(path, "rb"),  # noqa: SIM115 - FileResponse closes it
        content_type=served_content_type(path),
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Robots-Tag"] = "noindex"
    return response


@extend_schema(tags=["Media"])
class SignedMediaView(APIView):
    """Serve one protected file behind a short-lived signed token.

    The token (``stapel_cdn.protected.signed_url``) is minted only for
    internal readers — ``cdn.describe`` with ``{"clean": true}`` is a comm
    Function — and names one path inside the protected tree. Anyone holding
    it may fetch until it expires: that is what lets a vision provider fetch
    the clean copy by URL. The lifetime follows the kind of the file:
    ``SIGNED_VIDEO_TTL_SECONDS`` for a private video and its poster,
    ``SIGNED_AUDIO_TTL_SECONDS`` for a recording, ``SIGNED_MEDIA_TTL_SECONDS``
    for everything else. Expired, forged and
    unknown tokens all answer the same 404.

    A generic file (a document, an archive) is served with
    ``Content-Disposition: attachment`` and its original name: a browser
    ignores ``<a download>`` on a cross-origin URL. Images, video and voice
    notes are served ``inline``.

    A single ``Range`` is answered with 206, so a player can start and seek,
    and 416 when it lies outside the file (``stapel_cdn.serving``).
    """

    stapel_anonymous_access = ANONYMOUS_ALLOWED
    permission_classes = []
    authentication_classes = []

    @extend_schema(
        operation_id="cdn_signed_media",
        summary="Fetch a protected file by signed token",
        responses={
            (200, "application/octet-stream"): bytes,
            (206, "application/octet-stream"): OpenApiResponse(
                bytes, description="The byte range a single `Range` header asked for."
            ),
            404: StapelErrorSerializer,
            416: OpenApiResponse(description="The range lies outside the file; no body."),
        },
    )
    def get(self, request, token):  # noqa: R007
        from .protected import download_name, resolve_token, served_content_type
        from .serving import respond

        stored = resolve_token(token)
        if stored is None:
            return StapelErrorResponse(404, ERR_404_MEDIA_NOT_FOUND)
        return respond(
            request, stored, content_type=served_content_type(stored.path),
            download=download_name(stored.path),
        )


@extend_schema(tags=["Images"])
class ImageOriginalView(APIView):
    """The uploader's own original, when it is kept off the public route.

    A watermarked image's original is protected (``stapel_cdn.protected``);
    the person who uploaded it may still download it, and so may an internal
    service call. Everyone else gets the same 404 as for a missing image.
    """

    permission_classes = [IsNotAnonymousUser | IsServiceRequest]

    @extend_schema(
        operation_id="cdn_image_original",
        summary="Download my original upload",
        responses={
            (200, "application/octet-stream"): bytes,
            401: StapelErrorSerializer,
            404: StapelErrorSerializer,
        },
    )
    def get(self, request, image_type, file_hash):  # noqa: R007
        rows = Image.objects.filter(
            type=image_type, file_hash=file_hash, deleting_since__isnull=True
        )
        if not IsServiceRequest().has_permission(request, self):
            rows = rows.filter(uploaded_by=request.user)
        image = rows.first()
        path = None
        if image is not None and image.original:
            try:
                path = image.original.path
            except Exception:  # noqa: BLE001 - storage without a path
                path = None
        if not path or not os.path.isfile(path):
            return StapelErrorResponse(404, ERR_404_MEDIA_NOT_FOUND)
        return _protected_file_response(path)
