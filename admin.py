"""
Admin configuration for stapel-cdn service.
"""

import contextvars
import logging
import os

from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin.utils import label_for_field
from django.contrib.admin.widgets import AdminFileWidget
from django.db import models
from django.utils.html import format_html

from .forms import ImageAdminForm
from .models import Audio, File, Image, Video

logger = logging.getLogger(__name__)

#: The admin request being rendered, so a display column can ask
#: ``stapel_cdn.access`` whether this staff member may get an object's URL.
_admin_request = contextvars.ContextVar("stapel_cdn_admin_request", default=None)


def _rendered(response):
    """Render a lazy ``TemplateResponse`` now, while the request is set:
    display columns run at render time, not when the view returns."""
    render = getattr(response, "render", None)
    if callable(render) and not getattr(response, "is_rendered", True):
        render()
    return response


def _may_link(obj) -> bool:
    """Whether the staff member being answered may get ``obj``'s URLs."""
    from .access import may_receive_urls, viewer_from_request

    return may_receive_urls(obj, viewer_from_request(_admin_request.get()))


#: Shown where a link would be, for a viewer who may not have it.
WITHHELD = "private (link withheld)"


class StoredFileWidget(AdminFileWidget):
    """The admin's file input. It links the current file only for a viewer who
    may have its URL; the others can still upload a replacement."""

    def render(self, name, value, attrs=None, renderer=None):
        # Decided before Django asks the file for its URL.
        instance = getattr(value, "instance", None) if value else None
        if instance is None or _may_link(instance):
            return super().render(name, value, attrs, renderer)
        return format_html(
            '<p class="file-upload">{}</p>{}', WITHHELD, super().render(name, None, attrs, renderer)
        )


class ViewerAdminMixin:
    """Shows a stored file's link only to those ``stapel_cdn.access`` admits.

    Keeps the rendering request in :data:`_admin_request` for the length of
    the changelist and change-form views, rendering included (reset
    afterwards). On the change page of an object whose URLs the viewer may not
    have, every file field says so in place of its link: an editable one
    through :class:`StoredFileWidget`, a read-only one through
    :meth:`_without_links`.
    """

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if isinstance(db_field, models.FileField):
            kwargs.setdefault("widget", StoredFileWidget)
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        return self._without_links(request, obj, fields, fields)

    def get_fieldsets(self, request, obj=None):
        fieldsets = super().get_fieldsets(request, obj)
        # Everything is read-only for a viewer without the change permission.
        readonly = (
            super().get_readonly_fields(request, obj)
            if self.has_change_permission(request, obj) else None
        )
        return [
            (name, {**options, "fields": self._without_links(request, obj, options["fields"], readonly)})
            for name, options in fieldsets
        ]

    def _without_links(self, request, obj, fields, readonly):
        """``fields`` with each read-only file field (``readonly`` None: every
        file field) replaced by a display without a link, where the viewer may
        not have ``obj``'s URLs."""
        from .access import may_receive_urls, viewer_from_request

        if obj is None or may_receive_urls(obj, viewer_from_request(request)):
            return fields
        files = {
            f.name for f in self.opts.get_fields()
            if isinstance(f, models.FileField) and (readonly is None or f.name in readonly)
        }

        def shown(entry):
            if isinstance(entry, (list, tuple)):
                return [shown(e) for e in entry]
            return self._withheld_display(entry) if entry in files else entry

        return [shown(entry) for entry in fields]

    def _withheld_display(self, name):
        """The read-only display of the file field ``name`` without its link.
        One object per field: Django compares the entries of the two lists."""
        displays = self.__dict__.setdefault("_withheld_displays", {})
        if name not in displays:
            def display(obj):
                return WITHHELD if getattr(obj, name) else self.get_empty_value_display()

            display.__name__ = name
            display.short_description = label_for_field(name, self.model, self)
            displays[name] = display
        return displays[name]

    def changelist_view(self, request, extra_context=None):
        token = _admin_request.set(request)
        try:
            return _rendered(super().changelist_view(request, extra_context))
        finally:
            _admin_request.reset(token)

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        token = _admin_request.set(request)
        try:
            return _rendered(super().changeform_view(request, object_id, form_url, extra_context))
        finally:
            _admin_request.reset(token)


def original_link_html(obj):
    """The admin's original-file link, or why there is none.

    A private or protected object is linked only for a viewer
    ``stapel_cdn.access`` admits — its owner, or staff when
    ``PRIVATE_URL_AUDIENCE`` is ``"owner_and_staff"``.
    """
    if not obj.original:
        return "-"
    size_str = f" ({format_file_size(obj.original_size)})"
    if not _may_link(obj):
        return format_html("{}{}", WITHHELD, size_str)
    url = obj.original.url
    return format_html('<a href="{}" target="_blank">{}</a>{}', url, url, size_str)


def format_file_size(size_bytes):
    """Format file size in human-readable format."""
    if size_bytes is None:
        return ""
    for unit in ["B", "KB", "MB"]:
        if size_bytes < 1024.0:
            return f"{size_bytes:.1f}{unit}"
        size_bytes /= 1024.0
    return f"{size_bytes:.1f}GB"


class OrphanFilter(admin.SimpleListFilter):
    """Filter for orphan media (empty refs)."""

    title = "orphan status"
    parameter_name = "orphan"

    def lookups(self, request, model_admin):
        return [("yes", "Orphans (no refs)"), ("no", "Referenced")]

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.filter(refs=[])
        if self.value() == "no":
            return queryset.exclude(refs=[])
        return queryset


#: ``<app_label>.<codename>`` of the permission that shows an image's source
#: metadata. Superusers hold it implicitly; nobody else until granted.
SOURCE_METADATA_PERMISSION = "cdn.view_image_source_metadata"


def may_view_source_metadata(request) -> bool:
    user = getattr(request, "user", None)
    return bool(user is not None and user.is_active and user.has_perm(SOURCE_METADATA_PERMISSION))


def private_field_names() -> frozenset:
    """Every ``PRIVATE_FIELDS`` entry of this app's models."""
    names = set()
    for model in (Image, Video, File, Audio):
        names.update(getattr(model, "PRIVATE_FIELDS", ()) or ())
    return frozenset(names)


def touches_private_field(path) -> bool:
    """Whether a lookup / ordering / search path names a private field at any
    hop (``source_metadata__exif__x``, ``-source_metadata``,
    ``^image__source_metadata``). Conservative: a segment equal to any
    private name is refused whichever model it resolves on."""
    if not isinstance(path, str):
        return False
    private = private_field_names()
    return any(part in private for part in path.lstrip("-^=@").split("__"))


class PrivateFieldsAdminMixin:
    """No admin path reads a ``PRIVATE_FIELDS`` column except the
    permission-gated, audited change-page display.

    A changelist query parameter is a lookup the admin runs for whoever may
    open the list: ``?source_metadata__exif__ifd3-GPSLatitude__startswith=5``
    filters rows by the hidden value, and repeating it one character at a
    time reads the value out. So every lookup, ordering, sort column, search
    field, list filter and ``_to_field`` that touches a private field is
    refused here, for every user including superusers; the dedicated
    :class:`HasLocationFilter` (its own parameter, permission-gated and
    audited) is the only filter over it.
    """

    def lookup_allowed(self, lookup, value, request=None):
        if touches_private_field(lookup):
            return False
        return super().lookup_allowed(lookup, value, request)

    def to_field_allowed(self, request, to_field):
        if touches_private_field(to_field):
            return False
        return super().to_field_allowed(request, to_field)

    def get_search_fields(self, request):
        return [f for f in super().get_search_fields(request) if not touches_private_field(f)]

    def get_ordering(self, request):
        return [f for f in (super().get_ordering(request) or ()) if not touches_private_field(f)]

    def get_list_display(self, request):
        return [f for f in super().get_list_display(request) if not touches_private_field(f)]

    def get_sortable_by(self, request):
        return [f for f in super().get_sortable_by(request) if not touches_private_field(f)]

    def get_list_filter(self, request):
        def private(entry):
            field = entry[0] if isinstance(entry, (list, tuple)) else entry
            return touches_private_field(field)

        return [f for f in super().get_list_filter(request) if not private(f)]


class HasLocationFilter(admin.SimpleListFilter):
    """Images whose source metadata carried a GPS position.

    Offered only to holders of ``cdn.view_image_source_metadata``; without it
    the parameter filters nothing. Every use is sent to the access-audit sink
    as ``cdn.source_metadata_filtered`` (once per value per request; a facet
    count runs both values and records both).
    """

    title = "location in source metadata"
    parameter_name = "has_location"

    def lookups(self, request, model_admin):
        return [("yes", "Has location"), ("no", "No location")]

    def queryset(self, request, queryset):
        if not may_view_source_metadata(request):
            return queryset
        value = self.value()
        if value not in ("yes", "no"):
            return queryset
        self._audit(request, value)
        located = queryset.model.objects.filter(source_metadata__derived__has_key="gps")
        if self.value() == "yes":
            return queryset.filter(pk__in=located.values("pk"))
        if self.value() == "no":
            # NOT IN, not NOT(has_key): the JSON lookup is NULL (not false)
            # on rows without the key, and NOT NULL excludes them on Postgres.
            return queryset.exclude(pk__in=located.values("pk"))
        return queryset

    @staticmethod
    def _audit(request, value):
        from .source_metadata import record_source_metadata_filter

        done = getattr(request, "_stapel_cdn_location_filter_audited", None)
        if done is None:
            done = set()
            try:
                request._stapel_cdn_location_filter_audited = done
            except AttributeError:
                pass
        if value in done:
            return
        done.add(value)
        record_source_metadata_filter(request.user, HasLocationFilter.parameter_name, value)


def source_metadata_html(obj):
    """Escaped, read-only rendering of ``obj.source_metadata``."""
    import json

    meta = obj.source_metadata
    if meta is None:
        return "not captured"
    derived = meta.get("derived") or {} if isinstance(meta, dict) else {}
    gps = derived.get("gps") or {}
    camera = derived.get("camera") or {}
    summary = format_html(
        "<p>Location: {}<br>Captured at: {}<br>Camera: {}</p>",
        f"{gps.get('lat')}, {gps.get('lon')}" if gps else "none",
        derived.get("captured_at") or "unknown",
        " ".join(str(v) for v in (camera.get("make"), camera.get("model")) if v) or "unknown",
    )
    body = json.dumps(meta, indent=2, ensure_ascii=False, sort_keys=True)
    return format_html(
        '{}<pre style="white-space: pre-wrap; max-height: 40em; overflow: auto;">{}</pre>',
        summary,
        body,
    )


@admin.register(Image)
class ImageAdmin(PrivateFieldsAdminMixin, ViewerAdminMixin, admin.ModelAdmin):
    """Admin interface for Image model."""

    form = ImageAdminForm
    list_display = [
        "preview_thumbnail",
        "file_hash_short",
        "type",
        "original_filename",
        "dimensions",
        "file_size_display",
        "refs_count",
        "is_processed",
        "uploaded_by",
        "created_at",
    ]
    list_filter = ["type", "is_processed", OrphanFilter, "created_at"]
    search_fields = ["file_hash", "original_filename", "uploaded_by__username"]
    actions = ["regenerate_variants_async", "regenerate_sync"]
    readonly_fields = [
        "file_hash",
        "original_filename",
        "file_extension",
        "original_width",
        "original_height",
        "original_size",
        "original_link",
        "variant_16_link",
        "variant_32_link",
        "variant_64_link",
        "variant_120_link",
        "variant_160_link",
        "variant_240_link",
        "variant_480_link",
        "variant_560_link",
        "variant_720_link",
        "variant_1080_link",
        "is_processed",
        "processing_log",
        "refs",
        "uploaded_by",
        "created_at",
        "updated_at",
    ]

    fieldsets = (
        ("Original File", {"fields": ("original", "original_link")}),
        (
            "File Information",
            {
                "fields": (
                    "file_hash",
                    "original_filename",
                    "file_extension",
                    "original_width",
                    "original_height",
                    "original_size",
                )
            },
        ),
        (
            "Variant URLs",
            {
                "fields": (
                    "variant_1080_link",
                    "variant_720_link",
                    "variant_560_link",
                    "variant_480_link",
                    "variant_240_link",
                    "variant_160_link",
                    "variant_120_link",
                    "variant_64_link",
                    "variant_32_link",
                    "variant_16_link",
                )
            },
        ),
        ("References", {"fields": ("refs",)}),
        ("Processing Status", {"fields": ("is_processed", "processing_log")}),
        ("User Information", {"fields": ("uploaded_by",)}),
        ("Timestamps", {"fields": ("created_at", "updated_at")}),
    )

    # -- source metadata (personal data) and the re-encode report ----------

    def get_fieldsets(self, request, obj=None):
        fieldsets = list(super().get_fieldsets(request, obj))
        if obj is None:
            return fieldsets
        fieldsets.append(("Re-encode", {"fields": ("reencode_report_display",)}))
        if may_view_source_metadata(request):
            fieldsets.append(
                (
                    "Source metadata (personal data, never served)",
                    {"fields": ("source_metadata_display",)},
                )
            )
        return fieldsets

    def get_readonly_fields(self, request, obj=None):
        fields = list(super().get_readonly_fields(request, obj))
        fields.append("reencode_report_display")
        if may_view_source_metadata(request):
            fields.append("source_metadata_display")
        return fields

    def get_list_filter(self, request):
        filters = list(super().get_list_filter(request))
        if may_view_source_metadata(request):
            filters.append(HasLocationFilter)
        return filters

    @admin.display(description="Re-encode report")
    def reencode_report_display(self, obj):
        import json

        if obj.reencode_report is None:
            return "-"
        return format_html("<pre>{}</pre>", json.dumps(obj.reencode_report, indent=2, sort_keys=True))

    @admin.display(description="Source metadata")
    def source_metadata_display(self, obj):
        from .source_metadata import record_source_metadata_access

        request = _admin_request.get()
        if not may_view_source_metadata(request):
            return "permission required"
        record_source_metadata_access(request.user, obj)
        return source_metadata_html(obj)

    def save_model(self, request, obj, form, change):
        """Automatically set uploaded_by to current user if not set."""
        if not obj.uploaded_by_id:
            obj.uploaded_by = request.user
        super().save_model(request, obj, form, change)

    @admin.display(description="")
    def preview_thumbnail(self, obj):
        """Display small preview thumbnail."""
        if obj.is_processed:
            return format_html(
                '<img src="{}" style="max-height: 40px; max-width: 60px;" />',
                obj.variant_64_url,
            )
        return "-"

    @admin.display(description="Hash")
    def file_hash_short(self, obj):
        """Display shortened file hash."""
        return f"{obj.file_hash[:8]}..."

    @admin.display(description="Dimensions")
    def dimensions(self, obj):
        """Display image dimensions."""
        return f"{obj.original_width}x{obj.original_height}"

    @admin.display(description="Size")
    def file_size_display(self, obj):
        """Display file size in human-readable format."""
        size = obj.original_size
        for unit in ["B", "KB", "MB", "GB"]:
            if size < 1024.0:
                return f"{size:.1f} {unit}"
            size /= 1024.0
        return f"{size:.1f} TB"

    @admin.display(description="Refs")
    def refs_count(self, obj):
        count = len(obj.refs) if obj.refs else 0
        return count or "-"

    def _get_variant_file_size(self, obj, variant_name):
        """Get file size of a variant (filename derived from the URL —
        thumbnails are ``{tier}.webp``, previews ``{tier}w.webp``)."""
        try:
            filename = os.path.basename(obj.get_variant_url(variant_name))
            file_path = os.path.join(
                settings.MEDIA_ROOT, obj.type, obj.file_hash, filename
            )
            if os.path.exists(file_path):
                return os.path.getsize(file_path)
        except Exception:
            pass
        return None

    def _variant_link_with_size(self, obj, variant_name):
        """Display variant URL with file size."""
        url = obj.get_variant_url(variant_name)
        size = self._get_variant_file_size(obj, variant_name)
        size_str = f" ({format_file_size(size)})" if size else ""
        return format_html('<a href="{}" target="_blank">{}</a>{}', url, url, size_str)

    @admin.display(description="Original URL")
    def original_link(self, obj):
        """Display original file URL with size."""
        return original_link_html(obj)

    @admin.display(description="16px")
    def variant_16_link(self, obj):
        return self._variant_link_with_size(obj, "16")

    @admin.display(description="32px")
    def variant_32_link(self, obj):
        return self._variant_link_with_size(obj, "32")

    @admin.display(description="64px")
    def variant_64_link(self, obj):
        return self._variant_link_with_size(obj, "64")

    @admin.display(description="120px")
    def variant_120_link(self, obj):
        return self._variant_link_with_size(obj, "120")

    @admin.display(description="160px")
    def variant_160_link(self, obj):
        return self._variant_link_with_size(obj, "160")

    @admin.display(description="240px")
    def variant_240_link(self, obj):
        return self._variant_link_with_size(obj, "240")

    @admin.display(description="480px")
    def variant_480_link(self, obj):
        return self._variant_link_with_size(obj, "480")

    @admin.display(description="560px")
    def variant_560_link(self, obj):
        return self._variant_link_with_size(obj, "560")

    @admin.display(description="720px")
    def variant_720_link(self, obj):
        return self._variant_link_with_size(obj, "720")

    @admin.display(description="1080px")
    def variant_1080_link(self, obj):
        return self._variant_link_with_size(obj, "1080")

    @admin.action(description="Regenerate variants (Async via Celery)")
    def regenerate_variants_async(self, request, queryset):
        """Regenerate image variants asynchronously using Celery."""
        from .tasks import process_image_async

        success_count = 0
        error_count = 0

        for image in queryset:
            try:
                # Reset processed flag to allow reprocessing
                image.is_processed = False
                image.processing_log = ""
                # The thumbnail task skips tiers recorded here. A render of
                # this image already in flight writes them back, and the queued
                # one is then a no-op (known limit, CHANGELOG).
                image.variants_meta = [
                    e for e in image.variants_meta or [] if e.get("branch") is not None
                ]
                image.save(
                    update_fields=["is_processed", "processing_log", "variants_meta"]
                )

                # Queue async task
                process_image_async.delay(image.id)
                success_count += 1
            except Exception as e:
                error_count += 1
                self.message_user(
                    request,
                    f"Error queuing image {image.file_hash[:8]}: {str(e)}",
                    level=messages.ERROR,
                )

        if success_count > 0:
            self.message_user(
                request,
                f"Successfully queued {success_count} image(s) for regeneration.",
                level=messages.SUCCESS,
            )
        if error_count > 0:
            self.message_user(
                request,
                f"Failed to queue {error_count} image(s).",
                level=messages.WARNING,
            )

    @admin.action(description="Regenerate sync (with timing)")
    def regenerate_sync(self, request, queryset):
        """Regenerate image variants synchronously with detailed timing."""
        import time

        from .services import ImageProcessingService

        for image in queryset:
            try:
                start = time.perf_counter()
                ImageProcessingService.process_image(image)
                total_time = int((time.perf_counter() - start) * 1000)

                # Reload to get processing_log
                image.refresh_from_db()

                # Show summary with breakdown
                self.message_user(
                    request,
                    f"{image.file_hash[:8]} ({image.original_width}x{image.original_height}): {total_time}ms\n{image.processing_log}",
                    level=messages.SUCCESS,
                )
            except Exception as e:
                import traceback

                self.message_user(
                    request,
                    f"{image.file_hash[:8]}: Error - {e}\n{traceback.format_exc()}",
                    level=messages.ERROR,
                )


@admin.register(Video)
class VideoAdmin(PrivateFieldsAdminMixin, ViewerAdminMixin, admin.ModelAdmin):
    """Admin interface for Video model."""

    list_display = [
        "file_hash_short",
        "original_filename",
        "dimensions",
        "duration_display",
        "file_size_display",
        "refs_count",
        "is_processed",
        "uploaded_by",
        "created_at",
    ]
    list_filter = ["is_processed", OrphanFilter, "created_at"]
    search_fields = ["file_hash", "original_filename", "uploaded_by__username"]
    readonly_fields = [
        "file_hash",
        "original_filename",
        "file_extension",
        "original_width",
        "original_height",
        "original_size",
        "duration",
        "variant_16",
        "variant_32",
        "variant_64",
        "variant_160",
        "variant_240",
        "variant_480",
        "variant_720",
        "variant_1080",
        "variant_1440",
        "variant_2160",
        "is_processed",
        "refs",
        "uploaded_by",
        "created_at",
        "updated_at",
    ]

    fieldsets = (
        ("Original File", {"fields": ("original",)}),
        (
            "File Information",
            {
                "fields": (
                    "file_hash",
                    "original_filename",
                    "file_extension",
                    "original_width",
                    "original_height",
                    "original_size",
                    "duration",
                )
            },
        ),
        (
            "Variants",
            {
                "fields": (
                    "variant_16",
                    "variant_32",
                    "variant_64",
                    "variant_160",
                    "variant_240",
                    "variant_480",
                    "variant_720",
                    "variant_1080",
                    "variant_1440",
                    "variant_2160",
                )
            },
        ),
        ("References", {"fields": ("refs",)}),
        ("Processing Status", {"fields": ("is_processed",)}),
        ("User Information", {"fields": ("uploaded_by",)}),
        ("Timestamps", {"fields": ("created_at", "updated_at")}),
    )

    def save_model(self, request, obj, form, change):
        """Automatically set uploaded_by to current user if not set."""
        from .video_place import is_copy

        if not obj.uploaded_by_id and not is_copy(obj):
            obj.uploaded_by = request.user
        super().save_model(request, obj, form, change)

    @admin.display(description="Hash")
    def file_hash_short(self, obj):
        """Display shortened file hash."""
        return f"{obj.file_hash[:8]}..."

    @admin.display(description="Dimensions")
    def dimensions(self, obj):
        """Display video dimensions."""
        if obj.original_width and obj.original_height:
            return f"{obj.original_width}x{obj.original_height}"
        return "N/A"

    @admin.display(description="Refs")
    def refs_count(self, obj):
        count = len(obj.refs) if obj.refs else 0
        return count or "-"

    @admin.display(description="Duration")
    def duration_display(self, obj):
        """Display duration in human-readable format."""
        if obj.duration:
            minutes, seconds = divmod(int(obj.duration), 60)
            return f"{minutes}:{seconds:02d}"
        return "N/A"

    @admin.display(description="Size")
    def file_size_display(self, obj):
        """Display file size in human-readable format."""
        size = obj.original_size
        for unit in ["B", "KB", "MB", "GB"]:
            if size < 1024.0:
                return f"{size:.1f} {unit}"
            size /= 1024.0
        return f"{size:.1f} TB"


@admin.register(File)
class FileAdmin(PrivateFieldsAdminMixin, ViewerAdminMixin, admin.ModelAdmin):
    """Admin interface for File model."""

    list_display = [
        "file_hash_short",
        "original_filename",
        "file_extension",
        "file_size_display",
        "refs_count",
        "uploaded_by",
        "created_at",
    ]
    list_filter = [OrphanFilter, "created_at"]
    search_fields = ["file_hash", "original_filename", "uploaded_by__username"]
    readonly_fields = [
        "file_hash",
        "original_filename",
        "file_extension",
        "mime_type",
        "original_size",
        "original_link",
        "refs",
        "uploaded_by",
        "created_at",
        "updated_at",
    ]

    fieldsets = (
        ("Original File", {"fields": ("original", "original_link")}),
        (
            "File Information",
            {
                "fields": (
                    "file_hash",
                    "original_filename",
                    "file_extension",
                    "mime_type",
                    "original_size",
                )
            },
        ),
        ("References", {"fields": ("refs",)}),
        ("User Information", {"fields": ("uploaded_by",)}),
        ("Timestamps", {"fields": ("created_at", "updated_at")}),
    )

    def save_model(self, request, obj, form, change):
        if not obj.uploaded_by_id:
            obj.uploaded_by = request.user
        super().save_model(request, obj, form, change)

    @admin.display(description="Hash")
    def file_hash_short(self, obj):
        return f"{obj.file_hash[:8]}..."

    @admin.display(description="Size")
    def file_size_display(self, obj):
        size = obj.original_size
        for unit in ["B", "KB", "MB", "GB"]:
            if size < 1024.0:
                return f"{size:.1f} {unit}"
            size /= 1024.0
        return f"{size:.1f} TB"

    @admin.display(description="Refs")
    def refs_count(self, obj):
        count = len(obj.refs) if obj.refs else 0
        return count or "-"

    @admin.display(description="Original URL")
    def original_link(self, obj):
        return original_link_html(obj)


@admin.register(Audio)
class AudioAdmin(PrivateFieldsAdminMixin, ViewerAdminMixin, admin.ModelAdmin):
    """Admin interface for the Audio model ("recordings" submodule).

    Passthrough storage, like FileAdmin — ``is_compressed`` reflects the
    optional ffmpeg-audio pass (cdn-modularity.md §7.2), not readiness:
    an uncompressed recording is already fully usable.
    """

    list_display = [
        "file_hash_short",
        "original_filename",
        "duration_display",
        "file_size_display",
        "is_compressed",
        "refs_count",
        "uploaded_by",
        "created_at",
    ]
    list_filter = ["is_compressed", OrphanFilter, "created_at"]
    search_fields = ["file_hash", "original_filename", "uploaded_by__username"]
    readonly_fields = [
        "file_hash",
        "original_filename",
        "file_extension",
        "mime_type",
        "original_size",
        "duration",
        "original_link",
        "is_compressed",
        "refs",
        "uploaded_by",
        "created_at",
        "updated_at",
    ]

    fieldsets = (
        ("Original File", {"fields": ("original", "original_link")}),
        (
            "File Information",
            {
                "fields": (
                    "file_hash",
                    "original_filename",
                    "file_extension",
                    "mime_type",
                    "original_size",
                    "duration",
                )
            },
        ),
        ("References", {"fields": ("refs",)}),
        ("Processing Status", {"fields": ("is_compressed",)}),
        ("User Information", {"fields": ("uploaded_by",)}),
        ("Timestamps", {"fields": ("created_at", "updated_at")}),
    )

    def save_model(self, request, obj, form, change):
        if not obj.uploaded_by_id:
            obj.uploaded_by = request.user
        super().save_model(request, obj, form, change)

    @admin.display(description="Hash")
    def file_hash_short(self, obj):
        return f"{obj.file_hash[:8]}..."

    @admin.display(description="Duration")
    def duration_display(self, obj):
        if obj.duration:
            minutes, seconds = divmod(int(obj.duration), 60)
            return f"{minutes}:{seconds:02d}"
        return "N/A"

    @admin.display(description="Size")
    def file_size_display(self, obj):
        size = obj.original_size
        for unit in ["B", "KB", "MB", "GB"]:
            if size < 1024.0:
                return f"{size:.1f} {unit}"
            size /= 1024.0
        return f"{size:.1f} TB"

    @admin.display(description="Refs")
    def refs_count(self, obj):
        count = len(obj.refs) if obj.refs else 0
        return count or "-"

    @admin.display(description="Original URL")
    def original_link(self, obj):
        return original_link_html(obj)
