"""
Models for stapel-cdn service.
Uses pyvips for all image processing (supports JPEG, PNG, HEIC, etc.)
"""

import hashlib
import logging
import os
import re

from django.conf import settings
from django.db import models, transaction
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone

from . import bounds, decoders, forksafety, renditions
from .conf import DEFAULT_VARIANT_SIZES, cdn_settings
from .storage import cdn_storage, video_storage
from .stripping import mark_for, stored_filename, stored_mime

logger = logging.getLogger(__name__)


#: ``Image.variants_status`` values — the two answers the API gives to "do
#: the ``variant_*_url``s in this payload point at anything yet?".
VARIANTS_PENDING = "pending"
VARIANTS_READY = "ready"
VARIANTS_STATUSES = (VARIANTS_PENDING, VARIANTS_READY)

#: Names the preview/thumbnail pipeline writes into ``<type>/<hash>/``:
#: ``120.webp`` (thumbnail tiers) and ``720w.webp`` / ``720h.webp`` (preview
#: branches). See ``services.ImageProcessingService``.
_VARIANT_NAME_RE = re.compile(r"^\d+[wh]?\.webp$", re.IGNORECASE)


def _safe_original_name(filename: str) -> str:
    """Keep a client-supplied name out of the generated-variant namespace.

    The original and every generated variant share one content-addressed
    directory. A caller that names its upload ``720w.webp`` would land exactly
    where the preview pipeline writes, and ``OverwriteStorage`` lets the last
    writer win — so anyone holding the bytes of an object (its hash *is* those
    bytes) could replace a variant that is being served for it with content of
    their own choosing. Reserved names get a prefix; nothing else is touched.
    """
    base = os.path.basename(filename or "")
    return f"original_{base}" if _VARIANT_NAME_RE.match(base) else base


def _private_prefix() -> str:
    """``STAPEL_CDN["PRIVATE_MEDIA_PREFIX"]``, normalised to ``""`` or ``"x/"``.

    One prefix an operator can deny on the public media route, instead of
    having to enumerate every non-image type that must not be world-readable.
    """
    from .protected import private_prefix

    return private_prefix()


# THE FILENAME IS PART OF THE STORED PATH, AND THE STORED PATH IS A COLUMN.
#
# Each of these builds `<prefix>/<hash>/<filename>` and hands it to a
# `FileField` with a `max_length`. The prefix is fixed and the hash is 64
# characters, so the filename is the only variable — and it is chosen by
# whoever uploads the file. `Video.original` was `max_length=100` against a
# 71-character prefix, which left 29 characters for a name: a video called
# `holiday-video-from-summer.mp4` overflowed the column and the upload
# answered 500. `bounds.fit_stored_name` does the arithmetic the four of us
# were each doing wrong by not doing it at all, reading the limit off the
# field so it cannot drift from the column.


def image_upload_path(instance, filename):
    """Generate upload path for images: <type>/<hash>/<filename>

    An image its site watermarks keeps its original off the public route:
    ``<protected>/<type>/<hash>/<filename>`` (stapel_cdn.protected).
    """
    from .protected import protected_rel_dir
    from .watermarks import watermark_spec_for

    folder = (
        f"{protected_rel_dir(instance)}/"
        if watermark_spec_for(instance) is not None
        else f"{instance.type}/{instance.file_hash}/"
    )
    return bounds.fit_stored_name(
        folder,
        _safe_original_name(filename),
        Image,
        "original",
    )


def video_upload_path(instance, filename):
    """``<private>/video/<hash>/<filename>`` for a new video, ``video/<hash>/`` where
    ``VIDEO_BEFORE_CLAIM`` says so. A variant, and an original that replaces
    another, go where the row is (``video_place``)."""
    from . import video_place

    if instance.pk is None and video_place.governed(instance):
        folder = video_place.tree_dir(instance.file_hash, video_place.before_claim())
    elif instance._original_replaced and video_place.is_movable(instance):
        # Not cleaned: video_place.settle does that before it is public.
        folder = video_place.tree_dir(instance.file_hash, video_place.PRIVATE)
    elif getattr(instance.original, "_committed", True):
        folder = renditions.poster_dir(instance)
    else:
        row = Video.objects.filter(pk=instance.pk).first()
        folder = renditions.poster_dir(row or instance)
    return bounds.fit_stored_name(f"{folder}/", filename, Video, "original")


def file_upload_path(instance, filename):
    """Generate upload path for files: <private>/file/<hash>/<filename>

    Documents and archives are the payloads the audit calls out as "may not be
    intended public", so they carry the private prefix.
    """
    return bounds.fit_stored_name(
        f"{_private_prefix()}file/{instance.file_hash}/", filename, File, "original"
    )


def audio_upload_path(instance, filename):
    """Generate upload path for audio recordings: <private>/audio/<hash>/<filename>"""
    return bounds.fit_stored_name(
        f"{_private_prefix()}audio/{instance.file_hash}/", filename, Audio, "original"
    )


def get_image_type_choices():
    """Image type choices from conf (``STAPEL_CDN["ASSET_TYPES"]``).

    Accepts either (value, label) pairs or plain strings — kept for hosts
    that still pass pairs, though the canonical form (cdn-modularity.md
    §2.1) is a flat tuple of strings shared with the client-side
    ``stapel_core.django.cdn`` config under the same key.
    Referenced as a callable by the ``Image.type`` field so overriding
    ASSET_TYPES never produces a model/migration change.
    """
    choices = []
    for entry in cdn_settings.ASSET_TYPES:
        if isinstance(entry, str):
            choices.append((entry, entry.capitalize()))
        else:
            value, label = entry
            choices.append((value, label))
    return choices


def get_default_upload_type():
    """The type ``POST /upload/image/`` stores when the caller names none.

    ``STAPEL_CDN["DEFAULT_UPLOAD_TYPE"]`` when a deployment names one, else
    the ONLY ``ASSET_TYPES`` entry when there is exactly one. With two or more
    types and nothing named there is no default: guessing the first entry
    stored listing photos as avatars (0.28.0), so the caller must name the
    type (the request's ``type`` field) and the endpoint answers
    ``error.400.image_type_required`` otherwise.

    Returns ``None`` when there is no unambiguous default.
    """
    named = cdn_settings.DEFAULT_UPLOAD_TYPE
    if named:
        return named
    choices = get_image_type_choices()
    return choices[0][0] if len(choices) == 1 else None


def _replaces_original(row, save_kwargs) -> bool:
    """Whether this ``save()`` of an existing row writes a new original."""
    fields = save_kwargs.get("update_fields")
    return bool(
        row.pk
        and row.original
        and not getattr(row.original, "_committed", True)
        and (fields is None or "original" in fields)
    )


def _sanitize_replacement(row, save_kwargs, facts) -> None:
    """Sanitise the new original of an existing row like a first upload, and
    make ``update_fields`` carry the columns that describe it."""
    row.location_stripped_at = mark_for(row, clean=row._sanitize_original())
    if save_kwargs.get("update_fields") is not None:
        save_kwargs["update_fields"] = {
            *save_kwargs["update_fields"], *facts, "location_stripped_at",
        }


class Image(models.Model):
    """Model for storing images with multiple resolution variants."""

    #: Columns the data audit (``cdn_claims_audit``) must not read as refs held
    #: outside a claim. ``variants_meta`` stores the CDN's own derived variant
    #: URLs (``/<type>/<hash>/<tier>.webp``), ``refs`` the holders' claim keys.
    CDN_EXEMPT_FIELDS = {
        "variants_meta": "the CDN's own variant URLs, derived from this row, not a holder's ref",
        "refs": "claim keys of the holders of this row (service/entity_type/entity_id), not refs",
        "old_name": "a stored name of this row's own file, until it is deleted, not a holder's ref",
        "source_metadata": "text the uploaded file carried (EXIF/XMP/IPTC), not a holder's ref",
        "reencode_report": "the sanitiser's own geometry/byte counts, not a holder's ref",
        "processing_log": "the pipeline's own log, which names files of this row, not a holder's ref",
    }

    #: Columns that must never leave the server: no serializer, describe
    #: snapshot, comm Function or file. tests/test_source_metadata.py walks
    #: every public surface of the package against this tuple.
    PRIVATE_FIELDS = ("source_metadata",)

    #: Text columns staff may read that can say something about the uploader;
    #: emptied together with ``PRIVATE_FIELDS`` when the row loses its owner.
    OWNER_TEXT_FIELDS = ("processing_log",)

    # File identification
    file_hash = models.CharField(
        max_length=64, db_index=True, help_text="SHA-256 hash of the original file"
    )
    original_filename = models.CharField(max_length=255)
    file_extension = models.CharField(max_length=10)
    type = models.CharField(
        max_length=10,
        choices=get_image_type_choices,
        default="product",
        help_text=(
            "Image type — validated against STAPEL_CDN['ASSET_TYPES'] "
            "(default ('avatar',); the historical 'product' default value "
            "here is only in scope for host projects that still add it)."
        ),
    )

    # Original file and metadata
    original = models.FileField(
        upload_to=image_upload_path,
        max_length=500,
        storage=cdn_storage,
        help_text="Original uploaded image",
    )
    original_width = models.IntegerField(default=0)
    original_height = models.IntegerField(default=0)
    original_size = models.BigIntegerField(help_text="File size in bytes")

    # Processing status
    is_processed = models.BooleanField(
        default=False, help_text="Whether variants have been generated"
    )
    #: When the variant ladder finished generating — stamped by
    #: ``tasks.generate_previews`` in the same save that flips
    #: ``is_processed``. NULL while the row is still pending (or if the
    #: generation task failed), which is what makes ``variants_status``
    #: answerable at all: a row created a millisecond ago and a row whose
    #: worker died are otherwise identical from the API.
    variants_ready_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
        help_text="When variant generation completed; null while pending",
    )
    processing_log = models.TextField(
        blank=True, default="", help_text="Log of processing operations"
    )

    # Per-variant geometry, filled by the processing pipeline
    # (images-and-cdn.md §5/§6 item 3): list of
    # {"tier": int, "branch": "w"|"h"|None, "url": str,
    #  "width": int, "height": int}. branch is None for thumbnail-class
    # (min-side) tiers; square images carry only the w-branch (§3.3).
    variants_meta = models.JSONField(
        default=list,
        blank=True,
        help_text="Generated variants: [{tier, branch, url, width, height}]",
    )

    # Inline blur-up placeholder — the micro thumbnail tier as a data URI,
    # stamped by the SAME libvips pass that writes 16.webp (services.
    # ImageProcessingService.generate_thumbnails_only keeps the encoded
    # buffer rather than re-reading the file). Bounded by
    # STAPEL_CDN["MICRO_PREVIEW_MAX_BYTES"]; empty means "not generated" or
    # "refused", and meta_reason below says which.
    preview_b64 = models.TextField(
        blank=True,
        default="",
        help_text="Inline blur-up placeholder: data:image/webp;base64,...",
    )
    meta_reason = models.CharField(
        max_length=32,
        blank=True,
        default="",
        help_text=(
            "Named reason the render metadata is incomplete "
            "(stapel_cdn.metadata.REASONS); empty when nothing degraded."
        ),
    )

    # The site the upload arrived on: the brand key of its stapel_core.sites
    # registry entry (or its host when the entry has no brand). Selects the
    # per-site watermark (STAPEL_CDN["WATERMARKS"]); empty when unknown.
    site_key = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="Site (brand key) the upload arrived on; empty when unknown",
    )

    # Reference tracking
    refs = models.JSONField(
        default=list,
        blank=True,
        help_text="List of references: service/entity_type/entity_id",
    )

    # What the upload carried before the re-encode stripped it (EXIF incl.
    # GPS, XMP, IPTC; stapel_cdn.source_metadata). Personal data: written
    # once at upload, shown only in the admin behind
    # `cdn.view_image_source_metadata`, never serialised, never in a file.
    # NULL = not captured (setting off, or stored before 0.35).
    source_metadata = models.JSONField(
        null=True,
        blank=True,
        editable=False,
        help_text="Original upload metadata (EXIF/GPS/XMP/IPTC); admin only, never served",
    )
    # What the sanitiser did: source vs stored geometry and bytes, the
    # quality ladder steps (stapel_cdn.source_metadata.ReencodeReport).
    reencode_report = models.JSONField(
        null=True,
        blank=True,
        editable=False,
        help_text="Re-encode of the original: source/stored size, quality, attempts",
    )

    # When the stored original was known to carry no metadata; NULL = not
    # judged yet (stored before 0.35.2 or with STRIP_LOCATION_METADATA off).
    # Written by the upload and by `cdn_strip_location_metadata`, whose normal
    # run visits only NULL rows (stapel_cdn.stripping).
    location_stripped_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="When the stored original was known metadata-free; null = not judged yet",
    )
    # When the command last started on this row: failed groups go to the back
    # of the queue, and two runs never take the same group.
    location_strip_attempted_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="When cdn_strip_location_metadata last started on this row",
    )

    # User tracking
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="uploaded_images",
    )

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # The unclaimed-media clock. Stamped at upload (an upload starts claimed
    # by nobody), cleared while ``refs`` is non-empty, restamped the moment
    # the LAST ref is detached (``services.apply_ref_sync``) — so the TTL in
    # ``STAPEL_CDN["UNCLAIMED_TTL_HOURS"]`` counts from when the object
    # BECAME unreferenced, never from ``created_at``. ``services.
    # sweep_unclaimed`` reaps rows past it: zero-ref AND expired, bytes+row.
    unreferenced_since = models.DateTimeField(
        null=True,
        blank=True,
        default=timezone.now,
        db_index=True,
        help_text=(
            "When this object last became zero-ref; NULL while anything "
            "references it. The sweep TTL counts from here."
        ),
    )
    # When the LAST ref was released; NULL while something holds the object and
    # on one nothing ever claimed. ``collection.collect_released`` deletes only
    # rows that have it, so uploads from before claims existed are safe.
    released_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="When the last reference was released; null = held, or never claimed",
    )
    # Committed before the first file goes (``erasure._destroy``), never undone.
    # The files may already be gone, so nothing may claim or reuse such a row.
    deleting_since = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="When the deletion of this object started; a later run finishes it",
    )
    # Set when references met bytes that nothing ever claimed on this one row
    # (``collection.keep``). Somebody may use those without a claim, so a later
    # release starts no clock: the row stays until its owner is erased.
    uncollectable_since = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="When it was joined with bytes nothing ever claimed; not collected since",
    )
    # What the holders said about their claims, ``{ref key: bool}``: whether the
    # owner a claim declared is this row's uploader. A key that is missing
    # declared nobody. No ids: the row must not name a user its
    # ``uploaded_by`` no longer does.
    declared_claims = models.JSONField(
        null=True,
        blank=True,
        editable=False,
        help_text="Claims that declared an owner: whether it is the uploader of this row",
    )
    # The same moment as ``released_at`` when the last claim released was the
    # uploader's own (``collection.release``). Both scheduled jobs delete a
    # released object only while the two are equal.
    owner_released_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="When the uploader's own claim was the last to be released; null = not so",
    )
    # Set while the file is being given a name of our own because its uploader is
    # gone: the stored name that still has to be deleted (``erasure.make_nameless``).
    old_name = models.CharField(
        max_length=500,
        null=True,
        blank=True,
        editable=False,
        help_text="Stored name of a person who is gone, still to be deleted; null = none",
    )

    class Meta:
        db_table = "cdn_image"
        verbose_name = "Image"
        verbose_name_plural = "Images"
        ordering = ["-created_at"]
        permissions = [
            (
                "view_image_source_metadata",
                "Can view the original metadata (EXIF/GPS) of uploaded images",
            ),
        ]
        indexes = [
            models.Index(fields=["file_hash"]),
            models.Index(fields=["created_at"]),
            models.Index(fields=["is_processed"]),
            # The strip command's queue; empty once every row is judged.
            models.Index(
                fields=["id"],
                name="cdn_image_unstripped",
                condition=models.Q(location_stripped_at__isnull=True),
            ),
            # The released-object collector's queue.
            models.Index(
                fields=["unreferenced_since"],
                name="cdn_image_released",
                condition=models.Q(released_at__isnull=False),
            ),
        ]
        constraints = [
            # One row per (content, type, owner). Identical bytes held by two
            # principals are two rows over one content-addressed blob: dedup is
            # scoped to the owner (``ownership.dedup_scope_q``), so a second
            # owner has to be able to record its own object rather than inherit
            # the first one's identity, filename and reference list.
            #
            # Split in two because SQL counts NULLs as distinct: the partial
            # constraint keeps the service-owned pool (``uploaded_by IS NULL``,
            # written by ``cdn.import_from_url``) at exactly one row per
            # (content, type), which a plain three-column constraint would not.
            models.UniqueConstraint(
                fields=["file_hash", "type", "uploaded_by"],
                name="cdn_image_hash_type_owner_unique",
                condition=models.Q(uploaded_by__isnull=False),
            ),
            models.UniqueConstraint(
                fields=["file_hash", "type"],
                name="cdn_image_hash_type_service_unique",
                condition=models.Q(uploaded_by__isnull=True),
            ),
        ]

    def __str__(self):
        return f"Image: {self.file_hash[:8]}... ({self.original_filename})"

    @property
    def variants_status(self):
        """``"pending"`` until the variant ladder exists, then ``"ready"``.

        Derived from ``is_processed`` rather than stored beside it: two
        columns for one fact drift, and the fact already has an owner. This
        is the *name* the API answers under — ``variant_*_url`` is computed
        from the hash and is therefore returned in full at row creation,
        long before any of those files exist. Without this field a 201 and a
        finished image are byte-identical to a caller, which is how a fleet
        served 404s from a successful upload for weeks.
        """
        return VARIANTS_READY if self.is_processed else VARIANTS_PENDING

    def get_variant_url(self, size, branch=None):
        """URL for a variant tier (int or str). All WebP.

        Thumbnail-class tiers (``STAPEL_CDN["THUMBNAIL_SIZES"]``, min-side
        resize) have no branches: ``{tier}.webp``. Preview-class tiers are
        branched (images-and-cdn.md §3.2): ``{tier}w.webp`` / ``{tier}h.webp``
        — ``branch`` defaults to ``"w"`` (square images store only the
        w-branch, §3.3).
        """
        tier = int(size)
        thumbnails = {int(s) for s in cdn_settings.THUMBNAIL_SIZES}
        suffix = "" if tier in thumbnails else (branch or "w")
        from .renditions import image_public_dir, preview_name, thumbnail_name

        name = thumbnail_name(tier) if not suffix else preview_name(tier, suffix)
        return f"{settings.MEDIA_URL}{image_public_dir(self)}/{name}"

    @property
    def variant_urls(self):
        """Mapping ``size -> URL`` for all configured tiers.

        Thumbnail tiers map to their min-side file, preview tiers to the
        w-branch. Full per-branch geometry lives in ``variants_meta``.
        """
        sizes = list(cdn_settings.THUMBNAIL_SIZES) + list(cdn_settings.PREVIEW_SIZES)
        return {int(size): self.get_variant_url(size) for size in sizes}

    @staticmethod
    def calculate_file_hash(file):
        """Calculate SHA-256 hash of a file."""
        hash_sha256 = hashlib.sha256()
        for chunk in file.chunks():
            hash_sha256.update(chunk)
        file.seek(0)  # Reset file pointer after reading
        return hash_sha256.hexdigest()

    def save(self, *args, **kwargs):
        """Override save to automatically extract metadata from uploaded file."""
        # Only process if this is a new object and we have an original file
        if not self.pk and self.original:
            # Calculate file hash
            if not self.file_hash:
                self.file_hash = self.calculate_file_hash(self.original)

            # Get filename and extension. Both are client-chosen and both land
            # in bounded columns — `.aaaa…` repeated is a legal extension.
            if not self.original_filename:
                self.original_filename = bounds.fit_filename(
                    type(self), "original_filename", self.original.name
                )

            if not self.file_extension:
                self.file_extension = bounds.fit(
                    type(self),
                    "file_extension",
                    os.path.splitext(self.original.name)[1].lower(),
                )

            # Get file size
            if not self.original_size:
                self.original_size = self.original.size

            self.location_stripped_at = mark_for(self, clean=self._sanitize_original())

            # Get image dimensions using pyvips (supports HEIC/HEIF).
            #
            # cdn-modularity.md §0.3: this used to be a single broad
            # `except Exception: pass` that silently substituted 1x1
            # placeholder dimensions — indistinguishable, from the outside,
            # from a deliberately tiny image. Without libvips installed
            # (the "images" extra's system dependency), EVERY image in the
            # deployment silently got 1x1 dimensions, discovered only
            # postmortem in production. Split into two honest, loud paths:
            # missing library (a deploy/config problem — see also
            # checks.check_submodule_binaries E001) vs. a genuinely
            # unreadable file (corrupt upload, unsupported format) — both
            # still fall back to the 1x1 placeholder (process_image can
            # retry later), but now always with an ERROR log naming which
            # image and why, instead of a quiet pass.
            # Read from the FILE OBJECT, not self.original.path.
            #
            # The path is where the file is ABOUT to live: FileField writes it
            # to storage during super().save() below, which has not run yet. So
            # `new_from_file(self.original.path)` opened a filename that did not
            # exist and every image uploaded through the API — every format, not
            # just the HEIC that got this looked at — fell into the "unreadable
            # file" branch and was stored 1x1. The honest-logging split
            # (§0.3) landed and worked exactly as designed: it logged an ERROR
            # per upload naming the image and the reason. Nothing was reading
            # the logs, so the placeholder shipped anyway. The file object is
            # open right here and is what the validator already decoded.
            if not self.original_width or not self.original_height:
                extension = self.file_extension or os.path.splitext(
                    self.original.name
                )[1].lower()
                try:
                    dimensions = decoders.decode_dimensions(self.original, extension)
                except forksafety.LibvipsUnusableAfterFork:
                    raise  # a broken worker, not an unreadable file: no 1x1 placeholder
                except Exception as exc:
                    logger.error(
                        "libvips failed to read dimensions for image %r "
                        "(type=%s): %r. Falling back to 1x1 placeholder "
                        "dimensions; process_image may retry later.",
                        self.original_filename or (self.original and self.original.name),
                        self.type,
                        exc,
                    )
                    dimensions = None
                else:
                    if dimensions is None:
                        logger.error(
                            "pyvips is not installed — cannot read dimensions "
                            "for image %r (type=%s). Install the system libvips "
                            "library and `pip install stapel-cdn[images]`. "
                            "Falling back to 1x1 placeholder dimensions.",
                            self.original_filename
                            or (self.original and self.original.name),
                            self.type,
                        )
                if dimensions:
                    self.original_width, self.original_height = dimensions
                else:
                    self.original_width = self.original_width or 1
                    self.original_height = self.original_height or 1
        elif _replaces_original(self, kwargs):
            _sanitize_replacement(self, kwargs, (
                "file_extension", "original_size", "original_width",
                "original_height", "reencode_report", "source_metadata",
            ))

        super().save(*args, **kwargs)

    def _sanitize_original(self) -> bool:
        """Replace the pending upload with its metadata-free re-encode.

        Runs before the FileField writes the bytes, so an upload carrying
        geolocation never reaches storage; a file that cannot be re-encoded
        raises ``LocationStripRefused`` (a ``ValidationError``) and nothing is
        stored. ``file_hash`` keeps naming the bytes the client sent (the
        ``file/exists/`` lookup key); extension, size and dimensions describe
        the stored file (HEIC/AVIF become JPEG). Returns whether the original
        is now known to be clean.
        """
        if not cdn_settings.STRIP_LOCATION_METADATA:
            return False
        if getattr(self.original, "_committed", True):
            return False  # already in storage (a path, not a pending upload)
        from .geostrip import sanitize_upload

        pending = getattr(self.original, "file", None)
        if getattr(pending, "_stapel_sanitized", False):
            clean = pending.sanitized  # the route sanitised it before locking
        else:
            pending = sanitize_upload(self.original.file)
            self.original = pending
            clean = pending.sanitized
        self.file_extension = clean.extension
        self.original_size = len(clean.data)
        self.original_width, self.original_height = clean.width, clean.height
        self.reencode_report = clean.report
        if self.source_metadata is None:
            from .source_metadata import for_row

            # Only an owned row keeps what the file carried: the owner's
            # erasure clears it. An ownerless row keeps at most the import
            # provenance.
            self.source_metadata = for_row(clean.source_metadata, owned=self.uploaded_by_id is not None)
        return True


def _variant_url_property(size):
    """Build a ``variant_<size>_url`` property delegating to get_variant_url."""

    def getter(self):
        return self.get_variant_url(size)

    getter.__name__ = f"variant_{size}_url"
    getter.__doc__ = f"URL of the {size}px WebP variant."
    return property(getter)


# Keep the historical `variant_16_url` ... `variant_1080_url` property names
# working for the default sizes (generated from conf defaults).
for _size in DEFAULT_VARIANT_SIZES:
    setattr(Image, f"variant_{_size}_url", _variant_url_property(_size))
del _size


class OriginalVideo(models.fields.files.FieldFile):
    """The original of a video: notes that another one was stored, also by
    ``row.original.save(...)``, for :meth:`Video.save`."""

    def save(self, name, content, save=True):
        if not self.instance._state.adding:
            self.instance._original_replaced = True
        super().save(name, content, save)


class Video(models.Model):
    """Model for storing videos with multiple resolution variants."""

    #: See ``Image.CDN_EXEMPT_FIELDS``: ``refs`` holds the holders' claim keys.
    CDN_EXEMPT_FIELDS = {
        "refs": "claim keys of the holders of this row (service/entity_type/entity_id), not refs",
        "old_name": "a stored name of this row's own file, until it is deleted, not a holder's ref",
    }

    # File identification
    file_hash = models.CharField(
        max_length=64,
        db_index=True,
        help_text="SHA-256 hash of the original file",
    )
    original_filename = models.CharField(max_length=255)
    file_extension = models.CharField(max_length=10)

    # Original file and metadata
    original = models.FileField(
        # 500, like every sibling here. It was 100 — Django's default — against
        # an upload_to that builds `video/<64-char sha256>/<filename>`, so the
        # prefix alone spent 71 of it and any basename over 29 characters
        # overflowed the column. `bounds.fit_stored_name` stops that being a
        # 500; this stops it being a truncated name.
        upload_to=video_upload_path,
        storage=video_storage,
        max_length=500,
        help_text="Original uploaded video",
    )
    original_width = models.IntegerField(null=True, blank=True)
    original_height = models.IntegerField(null=True, blank=True)
    original_size = models.BigIntegerField(help_text="File size in bytes")
    duration = models.FloatField(null=True, blank=True, help_text="Duration in seconds")

    # Resolution variants (auto-generated with watermark)
    # Note: Video processing will be implemented later with ffmpeg
    variant_16 = models.FileField(
        upload_to=video_upload_path,
        storage=video_storage,
        max_length=100,
        blank=True,
        null=True,
        help_text="16px height variant (no watermark)",
    )
    variant_32 = models.FileField(
        upload_to=video_upload_path,
        storage=video_storage,
        max_length=100,
        blank=True,
        null=True,
        help_text="32px height variant (no watermark)",
    )
    variant_64 = models.FileField(
        upload_to=video_upload_path,
        storage=video_storage,
        max_length=100,
        blank=True,
        null=True,
        help_text="64px height variant (no watermark)",
    )
    variant_160 = models.FileField(
        upload_to=video_upload_path,
        storage=video_storage,
        max_length=100,
        blank=True,
        null=True,
        help_text="160px height variant with watermark",
    )
    variant_240 = models.FileField(
        upload_to=video_upload_path,
        storage=video_storage,
        max_length=100,
        blank=True,
        null=True,
        help_text="240px height variant with watermark",
    )
    variant_480 = models.FileField(
        upload_to=video_upload_path,
        storage=video_storage,
        max_length=100,
        blank=True,
        null=True,
        help_text="480px height variant with watermark",
    )
    variant_720 = models.FileField(
        upload_to=video_upload_path,
        storage=video_storage,
        max_length=100,
        blank=True,
        null=True,
        help_text="720px height variant with watermark",
    )
    variant_1080 = models.FileField(
        upload_to=video_upload_path,
        storage=video_storage,
        max_length=100,
        blank=True,
        null=True,
        help_text="1080px height variant with watermark",
    )
    variant_1440 = models.FileField(
        upload_to=video_upload_path,
        storage=video_storage,
        max_length=100,
        blank=True,
        null=True,
        help_text="1440px height variant with watermark",
    )
    variant_2160 = models.FileField(
        upload_to=video_upload_path,
        storage=video_storage,
        max_length=100,
        blank=True,
        null=True,
        help_text="2160px height variant with watermark",
    )

    # Processing status. Since 0.16.0 this means the metadata pass actually
    # produced measured facts (ffprobe dimensions/duration, and a poster
    # frame when ffmpeg could extract one) — NOT merely "the pass was
    # called". A deployment with no ffmpeg leaves it False and names the
    # reason in meta_reason, so the backfill command and retry_unprocessed
    # can pick the row up once the binary exists.
    is_processed = models.BooleanField(
        default=False, help_text="Whether metadata/variants have been generated"
    )

    # Inline poster placeholder (micro frame) + the reason metadata is
    # incomplete, same contract as Image above.
    preview_b64 = models.TextField(
        blank=True,
        default="",
        help_text="Inline poster placeholder: data:image/webp;base64,...",
    )
    meta_reason = models.CharField(
        max_length=32,
        blank=True,
        default="",
        help_text=(
            "Named reason the render metadata is incomplete "
            "(stapel_cdn.metadata.REASONS); empty when nothing degraded."
        ),
    )
    # Whether a full-size poster frame exists on disk. The URL is derived
    # from <hash>, so it is well-formed long before the file is — the same
    # trap variants_status exists for on Image (a 201 whose URLs 404).
    has_poster = models.BooleanField(
        default=False,
        help_text="Whether the poster frame file has been written",
    )

    # Reference tracking
    refs = models.JSONField(
        default=list,
        blank=True,
        help_text="List of references: service/entity_type/entity_id",
    )

    # User tracking
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="uploaded_videos",
    )

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # The unclaimed-media clock. Stamped at upload (an upload starts claimed
    # by nobody), cleared while ``refs`` is non-empty, restamped the moment
    # the LAST ref is detached (``services.apply_ref_sync``) — so the TTL in
    # ``STAPEL_CDN["UNCLAIMED_TTL_HOURS"]`` counts from when the object
    # BECAME unreferenced, never from ``created_at``. ``services.
    # sweep_unclaimed`` reaps rows past it: zero-ref AND expired, bytes+row.
    unreferenced_since = models.DateTimeField(
        null=True,
        blank=True,
        default=timezone.now,
        db_index=True,
        help_text=(
            "When this object last became zero-ref; NULL while anything "
            "references it. The sweep TTL counts from here."
        ),
    )
    # When the LAST ref was released; NULL while something holds the object and
    # on one nothing ever claimed. ``collection.collect_released`` deletes only
    # rows that have it, so uploads from before claims existed are safe.
    released_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="When the last reference was released; null = held, or never claimed",
    )
    # Committed before the first file goes (``erasure._destroy``), never undone.
    # The files may already be gone, so nothing may claim or reuse such a row.
    deleting_since = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="When the deletion of this object started; a later run finishes it",
    )
    # Set when references met bytes that nothing ever claimed on this one row
    # (``collection.keep``). Somebody may use those without a claim, so a later
    # release starts no clock: the row stays until its owner is erased.
    uncollectable_since = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="When it was joined with bytes nothing ever claimed; not collected since",
    )
    # What the holders said about their claims, ``{ref key: bool}``: whether the
    # owner a claim declared is this row's uploader. A key that is missing
    # declared nobody. No ids: the row must not name a user its
    # ``uploaded_by`` no longer does.
    declared_claims = models.JSONField(
        null=True,
        blank=True,
        editable=False,
        help_text="Claims that declared an owner: whether it is the uploader of this row",
    )
    # The same moment as ``released_at`` when the last claim released was the
    # uploader's own (``collection.release``). Both scheduled jobs delete a
    # released object only while the two are equal.
    owner_released_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="When the uploader's own claim was the last to be released; null = not so",
    )
    # Set while the file is being given a name of our own because its uploader is
    # gone: the stored name that still has to be deleted (``erasure.make_nameless``).
    old_name = models.CharField(
        max_length=500,
        null=True,
        blank=True,
        editable=False,
        help_text="Stored name of a person who is gone, still to be deleted; null = none",
    )

    # When the stored original was made without its metadata (``video_clean``);
    # null = stored as it came, or stored before 0.38.0.
    location_stripped_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="When the stored original was written without metadata; null = it was not",
    )
    # ``{ref key: "public" | "private" | "held"}``: what each claim means for the
    # place of the files (``video_place``). Null on a row stored before 0.38.0,
    # or by a process of an earlier release: that one stays where it is.
    claim_visibility = models.JSONField(
        null=True,
        blank=True,
        editable=False,
        help_text="What each claim means for the place of the files; null = they stay where they are",
    )
    private_claimed_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="When a claim first kept this video private; null = none did",
    )
    # The row public claims without proof are shown from (``video_place.is_copy``).
    # Only this library sets it, and only such a row is renamed, moved without an
    # uploader or deleted with its last claim. Null on every row a host made.
    public_copy_since = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="When cdn made this row the public copy of the video; null = it is somebody's file",
    )

    class Meta:
        db_table = "cdn_video"
        verbose_name = "Video"
        verbose_name_plural = "Videos"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["file_hash"]),
            models.Index(fields=["created_at"]),
            models.Index(fields=["is_processed"]),
            models.Index(
                fields=["unreferenced_since"],
                name="cdn_video_released",
                condition=models.Q(released_at__isnull=False),
            ),
        ]
        # Per-owner uniqueness, for the reason spelled out on Image.Meta:
        # owner-scoped dedup means two principals may hold the same bytes.
        # Rows without an uploader are not limited, only the copies cdn makes: each
        # user row that is deleted leaves one (SET_NULL), beside any other.
        constraints = [
            models.UniqueConstraint(
                fields=["file_hash", "uploaded_by"],
                name="cdn_video_hash_owner_unique",
                condition=models.Q(uploaded_by__isnull=False),
            ),
            models.UniqueConstraint(
                fields=["file_hash"],
                name="cdn_video_public_copy_unique",
                condition=models.Q(public_copy_since__isnull=False),
            ),
        ]

    def __str__(self):
        return f"Video: {self.file_hash[:8]}... ({self.original_filename})"

    #: Filename of the derived poster frame, under the video's hash dir.
    POSTER_FILENAME = renditions.POSTER_FILENAME

    @property
    def poster_path(self):
        """Filesystem path of the derived poster frame (may not exist yet)."""
        return os.path.join(
            renditions.absolute(renditions.poster_dir(self)), self.POSTER_FILENAME
        )

    @property
    def poster_url(self):
        """URL of the poster frame, or ``None`` while none has been written.

        Deliberately not a bare derived string: every URL in this package
        that was computed from ``<hash>`` alone shipped well-formed in a 201
        and 404'd until a worker caught up. ``has_poster`` is the fact; this
        property refuses to name a file that fact says does not exist. Signed
        when the video is in the private tree (``protected.stored_url``).
        """
        from .protected import stored_url

        if not self.has_poster:
            return None
        name = f"{renditions.poster_dir(self)}/{self.POSTER_FILENAME}"
        return stored_url(name, f"{settings.MEDIA_URL}{name}")

    @staticmethod
    def calculate_file_hash(file):
        """Calculate SHA-256 hash of a file."""
        hash_sha256 = hashlib.sha256()
        for chunk in file.chunks():
            hash_sha256.update(chunk)
        file.seek(0)  # Reset file pointer after reading
        return hash_sha256.hexdigest()

    def save(self, *args, **kwargs):
        """Override save to automatically extract metadata from uploaded file."""
        import os

        if not self.pk and self.original and not self.original._committed:
            if self.claim_visibility is None:
                self.claim_visibility = {}  # the claims decide about it (video_place)

        # Only process if this is a new object and we have an original file
        if not self.pk and self.original:
            # Calculate file hash
            if not self.file_hash:
                self.file_hash = self.calculate_file_hash(self.original)

            # Get filename and extension. Both are client-chosen and both land
            # in bounded columns — `.aaaa…` repeated is a legal extension.
            if not self.original_filename:
                self.original_filename = bounds.fit_filename(
                    type(self), "original_filename", self.original.name
                )

            if not self.file_extension:
                self.file_extension = bounds.fit(
                    type(self),
                    "file_extension",
                    os.path.splitext(self.original.name)[1].lower(),
                )

            # Get file size
            if not self.original_size:
                self.original_size = self.original.size

        replaced = self._note_replaced_original(kwargs.get("update_fields"))
        if replaced and kwargs.get("update_fields") is not None:
            kwargs["update_fields"] = {*kwargs["update_fields"], "location_stripped_at"}
        super().save(*args, **kwargs)
        self._original_replaced = False
        if replaced:
            from .video_place import settle_later

            settle_later(self)  # cleaned, and back where the claims want it
            transaction.on_commit(self._follow_the_file)

    def _follow_the_file(self) -> None:
        """Know where the file is by now: another ``save()`` of this instance must not
        write the name it had before the move."""
        if type(self).objects.filter(pk=self.pk).exists():
            self.refresh_from_db(fields=["original", "old_name", "original_size", "location_stripped_at"])

    #: Set from the moment another original is stored until the row is saved.
    _original_replaced = False

    def _note_replaced_original(self, update_fields) -> bool:
        """Whether this save gives a stored row another original. The mark of the file
        that goes, ``location_stripped_at``, does not hold for it."""
        if self._state.adding or not self.original:
            return False
        if update_fields is not None and "original" not in update_fields:
            return False
        if self.original._committed and not self._original_replaced:
            if self.location_stripped_at is None:
                return False
            stored = type(self).objects.filter(pk=self.pk).values_list("original", flat=True).first()
            if stored in (None, self.original.name):
                return False
        self._original_replaced, self.location_stripped_at = True, None
        return True


# Not a field class of its own: migrations need not know.
Video._meta.get_field("original").attr_class = OriginalVideo


class File(models.Model):
    """Model for storing generic files (documents, archives, etc.)."""

    #: See ``Image.CDN_EXEMPT_FIELDS``: ``refs`` holds the holders' claim keys.
    CDN_EXEMPT_FIELDS = {
        "refs": "claim keys of the holders of this row (service/entity_type/entity_id), not refs",
        "old_name": "a stored name of this row's own file, until it is deleted, not a holder's ref",
    }

    # File identification
    file_hash = models.CharField(
        max_length=64,
        db_index=True,
        help_text="SHA-256 hash of the original file",
    )
    original_filename = models.CharField(max_length=255)
    file_extension = models.CharField(max_length=10)
    mime_type = models.CharField(max_length=100, blank=True, default="")

    # Original file and metadata
    original = models.FileField(
        upload_to=file_upload_path,
        max_length=500,
        storage=cdn_storage,
        help_text="Original uploaded file",
    )
    original_size = models.BigIntegerField(help_text="File size in bytes")

    # When the stored original was known to carry no metadata; NULL = not
    # judged yet (stored before 0.35.2 or with STRIP_LOCATION_METADATA off).
    # Written by the upload and by `cdn_strip_location_metadata`, whose normal
    # run visits only NULL rows (stapel_cdn.stripping).
    location_stripped_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="When the stored original was known metadata-free; null = not judged yet",
    )
    # When the command last started on this row: failed groups go to the back
    # of the queue, and two runs never take the same group.
    location_strip_attempted_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="When cdn_strip_location_metadata last started on this row",
    )

    # Reference tracking
    refs = models.JSONField(
        default=list,
        blank=True,
        help_text="List of references: service/entity_type/entity_id",
    )

    # User tracking
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="uploaded_files",
    )

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # The unclaimed-media clock. Stamped at upload (an upload starts claimed
    # by nobody), cleared while ``refs`` is non-empty, restamped the moment
    # the LAST ref is detached (``services.apply_ref_sync``) — so the TTL in
    # ``STAPEL_CDN["UNCLAIMED_TTL_HOURS"]`` counts from when the object
    # BECAME unreferenced, never from ``created_at``. ``services.
    # sweep_unclaimed`` reaps rows past it: zero-ref AND expired, bytes+row.
    unreferenced_since = models.DateTimeField(
        null=True,
        blank=True,
        default=timezone.now,
        db_index=True,
        help_text=(
            "When this object last became zero-ref; NULL while anything "
            "references it. The sweep TTL counts from here."
        ),
    )
    # When the LAST ref was released; NULL while something holds the object and
    # on one nothing ever claimed. ``collection.collect_released`` deletes only
    # rows that have it, so uploads from before claims existed are safe.
    released_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="When the last reference was released; null = held, or never claimed",
    )
    # Committed before the first file goes (``erasure._destroy``), never undone.
    # The files may already be gone, so nothing may claim or reuse such a row.
    deleting_since = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="When the deletion of this object started; a later run finishes it",
    )
    # Set when references met bytes that nothing ever claimed on this one row
    # (``collection.keep``). Somebody may use those without a claim, so a later
    # release starts no clock: the row stays until its owner is erased.
    uncollectable_since = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="When it was joined with bytes nothing ever claimed; not collected since",
    )
    # What the holders said about their claims, ``{ref key: bool}``: whether the
    # owner a claim declared is this row's uploader. A key that is missing
    # declared nobody. No ids: the row must not name a user its
    # ``uploaded_by`` no longer does.
    declared_claims = models.JSONField(
        null=True,
        blank=True,
        editable=False,
        help_text="Claims that declared an owner: whether it is the uploader of this row",
    )
    # The same moment as ``released_at`` when the last claim released was the
    # uploader's own (``collection.release``). Both scheduled jobs delete a
    # released object only while the two are equal.
    owner_released_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="When the uploader's own claim was the last to be released; null = not so",
    )
    # Set while the file is being given a name of our own because its uploader is
    # gone: the stored name that still has to be deleted (``erasure.make_nameless``).
    old_name = models.CharField(
        max_length=500,
        null=True,
        blank=True,
        editable=False,
        help_text="Stored name of a person who is gone, still to be deleted; null = none",
    )

    class Meta:
        db_table = "cdn_file"
        verbose_name = "File"
        verbose_name_plural = "Files"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["file_hash"]),
            models.Index(fields=["created_at"]),
            # The strip command's queue; empty once every row is judged.
            models.Index(
                fields=["id"],
                name="cdn_file_unstripped",
                condition=models.Q(location_stripped_at__isnull=True),
            ),
            # The released-object collector's queue.
            models.Index(
                fields=["unreferenced_since"],
                name="cdn_file_released",
                condition=models.Q(released_at__isnull=False),
            ),
        ]
        # Per-owner uniqueness, for the reason spelled out on Image.Meta.
        constraints = [
            models.UniqueConstraint(
                fields=["file_hash", "uploaded_by"],
                name="cdn_file_hash_owner_unique",
                condition=models.Q(uploaded_by__isnull=False),
            ),
            models.UniqueConstraint(
                fields=["file_hash"],
                name="cdn_file_hash_service_unique",
                condition=models.Q(uploaded_by__isnull=True),
            ),
        ]

    def __str__(self):
        return f"File: {self.file_hash[:8]}... ({self.original_filename})"

    @staticmethod
    def calculate_file_hash(file):
        """Calculate SHA-256 hash of a file."""
        hash_sha256 = hashlib.sha256()
        for chunk in file.chunks():
            hash_sha256.update(chunk)
        file.seek(0)
        return hash_sha256.hexdigest()

    def save(self, *args, **kwargs):
        """Override save to automatically extract metadata."""
        if not self.pk and self.original:
            if not self.file_hash:
                self.file_hash = self.calculate_file_hash(self.original)
            if not self.original_filename:
                self.original_filename = bounds.fit_filename(
                    type(self), "original_filename", self.original.name
                )
            if not self.file_extension:
                self.file_extension = bounds.fit(
                    type(self),
                    "file_extension",
                    os.path.splitext(self.original.name)[1].lower(),
                )
            if self.original_size is None:
                self.original_size = self.original.size
            self.location_stripped_at = mark_for(self, clean=self._sanitize_original())
        elif _replaces_original(self, kwargs):
            _sanitize_replacement(self, kwargs, (
                "file_extension", "original_size", "mime_type", "original_filename",
            ))
        super().save(*args, **kwargs)

    def _sanitize_original(self) -> bool:
        """Re-encode an image that arrives as a generic file (``Image``'s rule).

        The bytes decide (``geostrip.sanitize_file_upload``); documents,
        archives and every other format are stored as received. Returns whether
        the original is known to need no further look.
        """
        if not cdn_settings.STRIP_LOCATION_METADATA:
            return False
        if getattr(self.original, "_committed", True):
            return False  # already in storage (a path, not a pending upload)
        from .geostrip import sanitize_file_upload

        pending = getattr(self.original, "file", None)
        if not getattr(pending, "_stapel_sanitized", False):
            stored = sanitize_file_upload(pending)
            if stored is pending:
                return True  # not an image
            self.original = pending = stored
        clean = pending.sanitized
        self.file_extension = clean.extension
        self.original_size = len(clean.data)
        self.mime_type = stored_mime(clean.extension)
        self.original_filename = bounds.fit_filename(
            type(self), "original_filename",
            stored_filename(self.original_filename, clean.extension),
        )
        return True


class Audio(models.Model):
    """Model for storing audio recordings ("recordings" submodule).

    cdn-modularity.md §7.2/coordinator decision: storage is always
    available (passthrough, like ``File`` — no extra required), separate
    from compression. ``is_compressed`` stays ``False`` until a real
    ffmpeg-audio pipeline replaces the current no-op ``AudioProcessingService``
    stub (see ``services.AudioProcessingService`` — same "documented
    stub, not a promise" pattern as ``VideoProcessingService``); enabling
    compression is an explicit opt-in (``"recordings"`` in
    ``STAPEL_CDN["ENABLED_SUBMODULES"]``) that turns on
    ``checks.check_submodule_binaries``'s ffmpeg probe for this submodule.
    """

    #: See ``Image.CDN_EXEMPT_FIELDS``: ``refs`` holds the holders' claim keys.
    CDN_EXEMPT_FIELDS = {
        "refs": "claim keys of the holders of this row (service/entity_type/entity_id), not refs",
        "old_name": "a stored name of this row's own file, until it is deleted, not a holder's ref",
    }

    # File identification
    # NOT globally unique — see Meta.constraints. 0.15's per-owner ownership
    # rework (migration 0005) took the global uniqueness off Image, Video and
    # File and replaced it with a per-owner pair, because owner-scoped dedup
    # means two principals legitimately hold the same bytes. Audio was left
    # behind: it had no intake, so nothing could ever hit the constraint, and
    # nothing did — until 0.21.0 gave it one, at which point two members
    # sending the same voice clip was an IntegrityError, i.e. a 500 on a
    # perfectly ordinary request.
    file_hash = models.CharField(
        max_length=64,
        db_index=True,
        help_text="SHA-256 hash of the original file",
    )
    original_filename = models.CharField(max_length=255)
    file_extension = models.CharField(max_length=10)
    mime_type = models.CharField(max_length=100, blank=True, default="")

    # Original file and metadata
    original = models.FileField(
        upload_to=audio_upload_path,
        max_length=500,
        storage=cdn_storage,
        help_text="Original uploaded audio recording (always stored as-is)",
    )
    original_size = models.BigIntegerField(help_text="File size in bytes")
    duration = models.FloatField(null=True, blank=True, help_text="Duration in seconds")

    # Compression status — distinct from Image/Video's is_processed: audio
    # is immediately usable (passthrough) the moment it's stored, so this
    # tracks whether the (optional, ffmpeg-gated) compression pass has run,
    # not whether the recording is "ready".
    is_compressed = models.BooleanField(
        default=False,
        help_text="Whether ffmpeg-audio compression has run (opt-in submodule)",
    )

    # The rendered waveform strip as a data URI — what a voice message shows
    # in a chat bubble, alongside `duration`. Produced by ffmpeg's
    # showwavespic filter and re-encoded to WebP within
    # STAPEL_CDN["MICRO_PREVIEW_MAX_BYTES"]; empty means "not generated" or
    # "refused", with meta_reason naming which.
    preview_b64 = models.TextField(
        blank=True,
        default="",
        help_text="Inline waveform strip: data:image/webp;base64,...",
    )
    meta_reason = models.CharField(
        max_length=32,
        blank=True,
        default="",
        help_text=(
            "Named reason the render metadata is incomplete "
            "(stapel_cdn.metadata.REASONS); empty when nothing degraded."
        ),
    )

    # Reference tracking
    refs = models.JSONField(
        default=list,
        blank=True,
        help_text="List of references: service/entity_type/entity_id",
    )

    # User tracking
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="uploaded_audio",
    )

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # The unclaimed-media clock. Stamped at upload (an upload starts claimed
    # by nobody), cleared while ``refs`` is non-empty, restamped the moment
    # the LAST ref is detached (``services.apply_ref_sync``) — so the TTL in
    # ``STAPEL_CDN["UNCLAIMED_TTL_HOURS"]`` counts from when the object
    # BECAME unreferenced, never from ``created_at``. ``services.
    # sweep_unclaimed`` reaps rows past it: zero-ref AND expired, bytes+row.
    unreferenced_since = models.DateTimeField(
        null=True,
        blank=True,
        default=timezone.now,
        db_index=True,
        help_text=(
            "When this object last became zero-ref; NULL while anything "
            "references it. The sweep TTL counts from here."
        ),
    )
    # When the LAST ref was released; NULL while something holds the object and
    # on one nothing ever claimed. ``collection.collect_released`` deletes only
    # rows that have it, so uploads from before claims existed are safe.
    released_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="When the last reference was released; null = held, or never claimed",
    )
    # Committed before the first file goes (``erasure._destroy``), never undone.
    # The files may already be gone, so nothing may claim or reuse such a row.
    deleting_since = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="When the deletion of this object started; a later run finishes it",
    )
    # Set when references met bytes that nothing ever claimed on this one row
    # (``collection.keep``). Somebody may use those without a claim, so a later
    # release starts no clock: the row stays until its owner is erased.
    uncollectable_since = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="When it was joined with bytes nothing ever claimed; not collected since",
    )
    # What the holders said about their claims, ``{ref key: bool}``: whether the
    # owner a claim declared is this row's uploader. A key that is missing
    # declared nobody. No ids: the row must not name a user its
    # ``uploaded_by`` no longer does.
    declared_claims = models.JSONField(
        null=True,
        blank=True,
        editable=False,
        help_text="Claims that declared an owner: whether it is the uploader of this row",
    )
    # The same moment as ``released_at`` when the last claim released was the
    # uploader's own (``collection.release``). Both scheduled jobs delete a
    # released object only while the two are equal.
    owner_released_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="When the uploader's own claim was the last to be released; null = not so",
    )
    # Set while the file is being given a name of our own because its uploader is
    # gone: the stored name that still has to be deleted (``erasure.make_nameless``).
    old_name = models.CharField(
        max_length=500,
        null=True,
        blank=True,
        editable=False,
        help_text="Stored name of a person who is gone, still to be deleted; null = none",
    )

    class Meta:
        db_table = "cdn_audio"
        verbose_name = "Audio"
        verbose_name_plural = "Audio"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["file_hash"]),
            models.Index(fields=["created_at"]),
            models.Index(
                fields=["unreferenced_since"],
                name="cdn_audio_released",
                condition=models.Q(released_at__isnull=False),
            ),
        ]
        # Per-owner uniqueness, for the reason spelled out on Image.Meta:
        # owner-scoped dedup means two principals may hold the same bytes.
        constraints = [
            models.UniqueConstraint(
                fields=["file_hash", "uploaded_by"],
                name="cdn_audio_hash_owner_unique",
                condition=models.Q(uploaded_by__isnull=False),
            ),
            models.UniqueConstraint(
                fields=["file_hash"],
                name="cdn_audio_hash_service_unique",
                condition=models.Q(uploaded_by__isnull=True),
            ),
        ]

    def __str__(self):
        return f"Audio: {self.file_hash[:8]}... ({self.original_filename})"

    @staticmethod
    def calculate_file_hash(file):
        """Calculate SHA-256 hash of a file."""
        hash_sha256 = hashlib.sha256()
        for chunk in file.chunks():
            hash_sha256.update(chunk)
        file.seek(0)
        return hash_sha256.hexdigest()

    def save(self, *args, **kwargs):
        """Override save to automatically extract metadata. Passthrough —
        no processing is required for storage to be usable (cdn-modularity.md
        §7.2: "recordings: always storable")."""
        if not self.pk and self.original:
            if not self.file_hash:
                self.file_hash = self.calculate_file_hash(self.original)
            if not self.original_filename:
                self.original_filename = bounds.fit_filename(
                    type(self), "original_filename", self.original.name
                )
            if not self.file_extension:
                self.file_extension = bounds.fit(
                    type(self),
                    "file_extension",
                    os.path.splitext(self.original.name)[1].lower(),
                )
            if self.original_size is None:
                self.original_size = self.original.size
        super().save(*args, **kwargs)


class ErasedUpload(models.Model):
    """An object that an erasure still has to delete: something references it,
    or the transaction of the request has not committed (``stapel_cdn.marks``).

    A table rather than a column: one object can be what two erasures wait for.
    """

    kind = models.CharField(max_length=10, help_text="image / video / file / audio")
    object_id = models.BigIntegerField(help_text="Primary key of the media row")
    subject = models.CharField(
        max_length=64, db_index=True,
        help_text="Name of the erased subject, salted (ErasureSalt)",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "cdn_erased_upload"
        constraints = [
            models.UniqueConstraint(
                fields=["kind", "object_id", "subject"], name="cdn_erased_upload_unique"
            ),
        ]

    def __str__(self):
        return f"{self.kind} {self.object_id} of an erasure"


class ErasureSalt(models.Model):
    """The one row (pk 1) whose random salt names the subjects of open erasures.

    In the database and not derived from ``SECRET_KEY``: a key can be rotated
    while an erasure is open, and the marks have to be found again after it.
    """

    salt = models.CharField(max_length=64, editable=False)

    class Meta:
        db_table = "cdn_erasure_salt"

    def __str__(self):
        return "Erasure salt"


class PendingErasure(models.Model):
    """An erasure request whose receipt waits for the subject's last object
    (``stapel_cdn.marks.settle``). Deleted when the receipt is sent."""

    #: See ``Image.CDN_EXEMPT_FIELDS``. The key of a ``file`` erasure is a ref.
    CDN_EXEMPT_FIELDS = {
        "subject_key": "the subject an erasure request named, not a holder's ref",
        "counts": "what an erasure removed so far, not a holder's ref",
    }

    correlation_id = models.CharField(max_length=255)
    subject = models.CharField(max_length=64, db_index=True, help_text="As in ErasedUpload")
    subject_type = models.CharField(max_length=32)
    subject_key = models.CharField(
        max_length=255, help_text="The key the request named; the receipt has to repeat it"
    )
    counts = models.JSONField(default=dict, help_text="What the erasure removed so far")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "cdn_pending_erasure"
        constraints = [
            models.UniqueConstraint(
                fields=["correlation_id", "subject"], name="cdn_pending_erasure_unique"
            ),
        ]

    def __str__(self):
        return f"Pending erasure {self.correlation_id}"


class StorageIdentity(models.Model):
    """The id the marker file of a storage must carry (``stapel_cdn.storage_identity``).

    A process whose storage has another one, or none, does not see the storage
    the files are served from, and deletes nothing.
    """

    key = models.CharField(
        max_length=16, primary_key=True, help_text="media (MEDIA_ROOT) / default"
    )
    marker = models.CharField(max_length=32, editable=False)
    trees = models.JSONField(
        default=list, editable=False,
        help_text="Prefixes of the trees that carry the marker; an empty string is the public one",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "cdn_storage_identity"

    def __str__(self):
        return f"Identity of the {self.key} storage"


def enqueue_image_processing(image_id) -> None:
    """Queue the rendition pipeline for one image; a dead broker is logged."""
    try:
        from .tasks import process_image_async

        process_image_async.delay(image_id)
    except Exception as e:
        logger.error(
            "Could not enqueue processing for image %s (broker down?): %s. "
            "The stapel_cdn.tasks.retry_unprocessed beat entry "
            "(get_cdn_beat_schedule) picks it up once the broker is back; "
            "`manage.py regenerate_media --ids %s` does it now.",
            image_id, e, image_id,
        )


# Signals for automatic variant generation
@receiver(post_save, sender=Image)
def generate_image_variants_on_save(sender, instance, created, **kwargs):
    """
    Trigger image variant generation when an Image is created.

    Async only: falling back to synchronous processing would run the full
    pyvips pipeline inside the upload request whenever the broker is down —
    a trivial CPU DoS. Unprocessed images are picked up later by the
    ``tasks.retry_unprocessed`` beat task (or ``manage.py regenerate_media``).
    """
    if created and instance.original and not instance.is_processed:
        # After commit: the upload runs inside the sibling-group lock's
        # transaction, and a worker must not look for a row that is not
        # visible yet.
        transaction.on_commit(lambda: enqueue_image_processing(instance.id))


@receiver(post_save, sender=Video)
def generate_video_variants_on_save(sender, instance, created, **kwargs):
    """
    Automatically generate video variants when a Video is created.
    Uses post_save signal to ensure the original file is saved first.
    """
    # Only process if:
    # 1. It's a new instance (created=True)
    # 2. The original file exists
    # 3. Variants haven't been generated yet
    if created and instance.original and not instance.is_processed:
        from .services import VideoProcessingService

        # Process in a try-except to avoid breaking the save operation
        try:
            VideoProcessingService.process_video(instance)
        except Exception as e:
            # Log the error but don't break the save
            import logging

            logger = logging.getLogger(__name__)
            logger.error(
                f"Failed to generate variants for video {instance.file_hash}: {str(e)}"
            )


@receiver(post_save, sender=Audio)
def extract_audio_metadata_on_save(sender, instance, created, **kwargs):
    """Queue the duration + waveform pass for a new recording.

    Async only, exactly like the image path: ffmpeg inside the upload
    request would transcode on a request thread, and a recording is already
    usable without this (passthrough storage, cdn-modularity.md §7.2). A row
    the broker never accepted is picked up by ``retry_unprocessed``.
    """
    if created and instance.original and not instance.preview_b64:
        def _enqueue():
            try:
                from .tasks import process_audio_async

                process_audio_async.delay(instance.id)
            except Exception as exc:
                logger.error(
                    "Could not enqueue metadata extraction for audio %s (broker "
                    "down?): %s. `manage.py cdn_backfill_media_meta` picks it up.",
                    instance.id, exc,
                )

        transaction.on_commit(_enqueue)
