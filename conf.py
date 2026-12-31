"""
Settings for stapel-cdn, resolved through ``stapel_core.conf.AppSettings``.

Configure via a ``STAPEL_CDN`` dict in Django settings::

    STAPEL_CDN = {
        "ASSET_TYPES": ("avatar", "banner"),
        "THUMBNAIL_SIZES": [16, 32, 64, 120],
        "PREVIEW_SIZES": [160, 240, 480, 560, 720, 1080],
        "MAX_IMAGE_SIZE": 20 * 1024 * 1024,
        "ENABLED_SUBMODULES": ("images", "video", "recordings"),
    }

Resolution order per key: ``settings.STAPEL_CDN`` dict → flat Django
setting of the same name → environment variable → built-in default.

``ASSET_TYPES`` is the **same** ``STAPEL_CDN`` namespace and key that
``stapel_core.django.cdn.conf`` reads on the client side (cdn-modularity.md
§2.1/§5) — a host project adds a type once, in one dict, and both the
client-side ``CdnImageField`` validation and this server's ``Image.type``
choices agree on what's legal. Default ``("avatar",)`` — the
zero-infrastructure default, the one CDN type every project plausibly has;
marketplace-specific types (``product``/``chat``/``review``) are not baked
in, a host project adds them explicitly. (The legacy ``IMAGE_TYPES`` key —
0.7.x and earlier — is gone; it accepted ``(value, label)`` pairs, but
those were never anything but ``str(value).capitalize()``, so the plain
string form carries the same information with one less shape to support.)
"""
import os

from stapel_core.conf import AppSettings

#: Single source of truth for ``Image.type`` — shared with
#: ``stapel_core.django.cdn.conf.DEFAULT_ASSET_TYPES`` (same key, same
#: default, same namespace: ``STAPEL_CDN["ASSET_TYPES"]``).
DEFAULT_ASSET_TYPES = ("avatar",)

#: The type ``POST /upload/image/`` stores. That endpoint's type is fixed
#: rather than caller-chosen (``TypedImageUploadView`` is the caller-chosen
#: one), and until 0.23.0 the fixed value was the string literal
#: ``"product"`` — a value that is not in ``DEFAULT_ASSET_TYPES``, so on the
#: shipped config the endpoint had no reachable 2xx at all and on a config
#: that added ``"product"`` it answered a type the emitted ``TypeEnum`` (also
#: generated from ``ASSET_TYPES``) did not admit. Wrong under both, in
#: opposite directions.
#:
#: The request's ``type`` field wins. ``None`` means the sole ``ASSET_TYPES``
#: entry; with several entries there is no default and a request that names
#: no type is refused (``error.400.image_type_required``) — guessing the first
#: entry stored listing photos as avatars.
DEFAULT_UPLOAD_TYPE = None

#: Media submodules with an optional system-binary dependency, enabled by
#: default. ``images`` is core (every Image save needs pyvips — the
#: E-check fires unconditionally, cdn-modularity.md §3), so it needs no
#: opt-in; ``video``/``recordings`` are VPS/prod submodules a host project
#: turns on explicitly once it actually stores that media kind — turning
#: one on is what makes the corresponding ffmpeg-missing system check
#: (tag ``stapel_cdn``) fire instead of silently staying green.
DEFAULT_ENABLED_SUBMODULES = ("images",)

#: Thumbnail tiers (images-and-cdn.md §2.1/§3.4): min-side resize, no w/h
#: branches, no watermark, high-priority queue. 16 is the micro tier — the
#: same file is inlined as ``preview_b64`` in the cdn.describe snapshot.
DEFAULT_THUMBNAIL_SIZES = (16, 32, 64, 120)

#: Preview tiers (images-and-cdn.md §2.1/§3.2): each tier generates TWO
#: branches — ``{T}w.webp`` (width == T) and ``{T}h.webp`` (height == T) —
#: so the limiting axis of any slot is served without upscaling. Square
#: images (within a 1px epsilon) generate only the w-branch and are marked
#: ``square`` in the render metadata (§3.3 dedup).
DEFAULT_PREVIEW_SIZES = (160, 240, 480, 560, 720, 1080)

#: Combined ladder — thumbnail + preview tiers, ascending. Kept for the
#: ``variant_<size>_url`` model property generation and admin display.
DEFAULT_VARIANT_SIZES = DEFAULT_THUMBNAIL_SIZES + DEFAULT_PREVIEW_SIZES

#: Media-kind overlay (``kinds.py``): merge-over-builtins, ``None`` removes
#: a builtin kind. Empty by default — the shipped kinds (image, gif, video,
#: audio, file) cover everything this library stores today, and stickers or
#: any later kind are a dict literal in a host's settings, not a release.
DEFAULT_MEDIA_KINDS: dict = {}

DEFAULTS = {
    "ASSET_TYPES": DEFAULT_ASSET_TYPES,
    "DEFAULT_UPLOAD_TYPE": DEFAULT_UPLOAD_TYPE,
    "ENABLED_SUBMODULES": DEFAULT_ENABLED_SUBMODULES,
    # --- render metadata (the attachment a UI can draw with no round trip) ---
    # Open registry of media kinds — what an attachment IS, and therefore
    # what its inline preview holds (blur / poster / waveform / nothing).
    # Merged over stapel_cdn.kinds.BUILTIN_MEDIA_KINDS; a malformed entry is
    # reported by checks.W009 rather than raising inside a request.
    "MEDIA_KINDS": DEFAULT_MEDIA_KINDS,
    # Byte ceiling for ONE inline preview, measured on the finished `data:`
    # URI — i.e. exactly what lands in a JSON payload, base64 expansion
    # included. 4 KiB: a 16px WebP LQIP is ~300-800 B as a data URI and a
    # 240x40 waveform strip ~1.5-3 KB, so the default is roughly 5x headroom
    # over a real preview and still bounds a 40-attachment chat page at
    # ~160 KB worst case.
    #
    # Enforced by downgrade-then-refuse, never truncation (metadata.
    # encode_preview): re-encode down the WebP quality ladder, re-render a
    # waveform smaller, and if it still does not fit — no preview at all,
    # with meta_reason "preview_over_budget". A truncated base64 string is a
    # broken image everywhere; a null with a named reason is a placeholder
    # every consumer already draws. Also applied on READ, so lowering this
    # takes effect for rows stamped before the change.
    "MICRO_PREVIEW_MAX_BYTES": 4096,
    # --- POST /describe/ (the batch snapshot a browser asks for) ----------
    # Permission classes of the describe endpoint (dotted paths, ALL must
    # pass — DRF semantics). The default is the same seam the read endpoints
    # use: signed in (guest sessions included) or an internal service call.
    #
    # What the endpoint discloses, and why that seam is the right one: a
    # ref is <prefix>/<sha256>, so naming one is already evidence the caller
    # was given it — the snapshot is geometry, duration and a 16px preview,
    # and it carries NO uploader identity, filename or refs[] (that is why
    # FileExistsView, which returns the whole row, stays owner-scoped and
    # this does not). Describe deliberately answers for refs the caller did
    # not upload: a chat attachment someone else sent is the case it exists
    # for. A deployment that will not accept that sets this to
    # ["stapel_core.django.api.permissions.IsServiceRequest"] and keeps
    # describe service-side; one with public media opens it to
    # ["rest_framework.permissions.AllowAny"], and DESCRIBE_ANON_THROTTLE is
    # then the only brake.
    "DESCRIBE_PERMISSIONS": ["stapel_cdn.permissions.IsAuthenticatedOrService"],
    # DRF throttle rate for the describe endpoint (ScopedRateThrottle scope
    # "cdn_describe"). Batch size is response size: at the ceiling this is
    # 50 snapshots x MICRO_PREVIEW_MAX_BYTES per call, so the rate bounds
    # bytes, not just queries.
    "DESCRIBE_THROTTLE": "60/min",
    # Rate applied to ANONYMOUS callers of describe. Reachable under every
    # guard: the view checks throttles BEFORE permissions, so this bounds
    # anonymous hammering of the default (which refuses those callers) as
    # well as being the only brake left once a deployment opens
    # DESCRIBE_PERMISSIONS. DRF's own order made it unreachable — a caller
    # refused at the permission never reaches a throttle — which is a
    # setting that reads like a limit and is not one.
    "DESCRIBE_ANON_THROTTLE": "10/min",
    # Waveform strip geometry (pixels) for voice messages, best first. Each
    # entry is tried in order until one fits MICRO_PREVIEW_MAX_BYTES.
    "WAVEFORM_SIZES": ((240, 40), (120, 32)),
    # Waveform ink colour passed to ffmpeg's showwavespic filter. A neutral
    # slate that reads on both light and dark bubbles; hosts that theme
    # their chat set their own.
    "WAVEFORM_COLOR": "#3f7fbf",
    # Second (in seconds) the video poster frame is lifted from. 0 takes the
    # first frame, which on a lot of real footage is a black fade-in.
    "POSTER_FRAME_AT": 1.0,
    # Max width of the derived poster file written to
    # MEDIA_ROOT/video/<hash>/poster.webp. The inline micro poster is
    # separate (and tiny) — this is the real image a player shows before
    # playback starts.
    "POSTER_MAX_WIDTH": 720,
    # Wall-clock ceiling (seconds) on any single ffprobe/ffmpeg call
    # (probes.py). A media tool that hangs must degrade with the named
    # reason "tool_timeout", not pin a worker.
    "MEDIA_TOOL_TIMEOUT": 30.0,
    "THUMBNAIL_SIZES": DEFAULT_THUMBNAIL_SIZES,
    "PREVIEW_SIZES": DEFAULT_PREVIEW_SIZES,
    # Upload size cap for images (bytes) — 20 MB.
    "MAX_IMAGE_SIZE": 20 * 1024 * 1024,
    # The default is exactly what a stock `pip install stapel-cdn[images]`
    # can decode: the pyvips[binary] wheel bundles libvips with jpeg, png,
    # gif, webp and libheif (which covers .heic/.heif/.avif) — nothing else.
    # It carried ".bmp" until 0.17.1, and libvips has NO native BMP reader:
    # bmpload does not exist, magickload does, but the ImageMagick module is
    # not in those wheels. So the shipped default advertised a format the
    # shipped decoder could not read, and checks.E004 — correctly — failed
    # `manage.py check` on a stock host that had configured nothing.
    # A default must be decodable by the deployment it defaults into.
    # E004 keeps its job for the other direction: a deployment that WIDENS
    # this list (.bmp via ImageMagick, .tif, .svg, .jxl, .jp2) is told at
    # boot whether its own libvips build can honour what it just declared,
    # instead of telling an uploader their file is invalid.
    "ALLOWED_IMAGE_EXTENSIONS": (
        ".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif", ".heic", ".heif",
    ),
    # `.3gp` and `.m4v` are what phone cameras and older phone galleries
    # write; `metadata.VIDEO_MIME_TYPES` names the type of every entry here.
    "ALLOWED_VIDEO_EXTENSIONS": (
        ".mp4", ".webm", ".mov", ".avi", ".mkv", ".3gp", ".m4v",
    ),
    # Upload size cap for videos (bytes) — 100 MB. The number is not new: the
    # endpoint's own OpenAPI description has always told callers "Maximum file
    # size: 100MB". Nothing enforced it, so the documented limit and the real
    # one disagreed by infinity — the whole body was read and SHA-256'd before
    # any bound was consulted, and the per-owner byte quota was the only
    # ceiling underneath (itself opt-out-able). Now the documentation and the
    # gate are the same value.
    "MAX_VIDEO_SIZE": 100 * 1024 * 1024,
    # Upload extensions for the recordings (audio) submodule — passthrough
    # storage always accepts these; ffmpeg-audio compression (once
    # implemented) is gated by "recordings" in ENABLED_SUBMODULES.
    #
    # ACTIVE as of 0.21.0. This key was reserved (and CFG006-silenced) for as
    # long as the `Audio` model had no intake in this library — the comment
    # said "once an audio path lands HERE, drop the noqa", and
    # `AudioUploadView` is that path. `_validate_audio_upload` reads this
    # allowlist before the body is hashed, exactly as the image and video
    # gates read theirs.
    #
    # `.webm` leads because it is what the browser produces: a
    # MediaRecorder voice message is WebM/Opus by default in Chrome and
    # Firefox, so an audio allowlist without it refuses the only recorder a
    # chat client actually has. It is deliberately shared with
    # ALLOWED_VIDEO_EXTENSIONS — the container is the same, the endpoint the
    # caller chose is what decides which model the bytes become.
    "ALLOWED_AUDIO_EXTENSIONS": (
        ".webm", ".ogg", ".opus", ".m4a", ".mp3", ".wav", ".flac", ".aac",
    ),
    # Decompression-bomb cap: an upload whose width*height exceeds this is
    # refused. libvips reads the dimensions from the header without decoding,
    # so the bomb costs nothing to refuse. NB 0.10 made this the exact cap its
    # name always claimed: Pillow used to only raise above *2x* this number, so
    # the effective ceiling was quietly double the configured one.
    "MAX_IMAGE_PIXELS": 50_000_000,
    # Whether image storage requires a working decoder in this deployment.
    #
    # With no libvips at all, `decoders.decode_dimensions` returns None and the
    # upload gate degrades to a magic-byte signature: MAX_IMAGE_PIXELS is never
    # reached, and nothing confirms the file decodes as the image it claims to
    # be. That passthrough posture is documented and deliberate (checks.E001 is
    # red in such a deployment), but it is a posture, not a default — storing
    # bytes you cannot verify has to be the thing somebody chose. True refuses
    # the upload with error.503.image_decoder_unavailable instead; set False to
    # keep the signature-only passthrough.
    "REQUIRE_DECODER": True,
    # Upload size cap for audio recordings (bytes) — 50 MB. Active as of
    # 0.21.0 with ALLOWED_AUDIO_EXTENSIONS above: `AudioUploadView` consults
    # it BEFORE reading the body for the SHA-256, so the documented ceiling
    # and the enforced one are the same number from the first release of the
    # endpoint (the video path shipped with them disagreeing by infinity —
    # see MAX_VIDEO_SIZE).
    "MAX_AUDIO_SIZE": 50 * 1024 * 1024,
    # Watermark engine: dotted path to (or directly a) callable
    # ``(pyvips.Image) -> pyvips.Image`` applied to preview variants.
    # Empty (the default) disables watermarking entirely. The built-in
    # reference engine is "stapel_cdn.watermarks.text_watermark", which
    # renders WATERMARK_TEXT in the bottom-right corner; host projects
    # supply their own callable for designed watermarks.
    "WATERMARK": "",
    "WATERMARK_TEXT": "",
    # Per-site logo watermarks (0.26.0). Maps a site key — the brand key of
    # the stapel_core.sites registry entry the upload arrived on, recorded in
    # Image.site_key — to a spec:
    #
    #   {"PATH": "/abs/mark.png",     # RGBA PNG, drawn as-is (bake opacity in)
    #    "POSITION": "bottom-right",  # bottom-left / top-right / top-left / center
    #    "SCALE": 0.24,               # mark width as a fraction of the rendition width
    #    "MAX_HEIGHT": 0.10,          # ...never taller than this fraction of its height
    #    "MARGIN": 0.028,             # inset, fraction of the shorter side
    #    "OPACITY": 1.0}              # extra multiplier on the PNG's own alpha
    #
    # Empty (the default) = no per-site watermark; WATERMARK above still
    # applies. When a site has a spec it wins over WATERMARK for that image.
    "WATERMARKS": {},
    # Spec key for images with no recorded site (service-side imports, rows
    # uploaded before 0.26.0). Empty = those images are not watermarked.
    "WATERMARK_DEFAULT_SITE": "",
    # Renditions whose shorter side is below this are left clean: a mark
    # scaled onto a small tile is noise. Thumbnails are never watermarked.
    "WATERMARK_MIN_SIDE": 240,
    # Image types that get the per-site watermark. Empty = every type.
    "WATERMARK_ASSET_TYPES": (),
    # Also write each watermarked rendition clean, under the protected tree
    # (PROTECTED_MEDIA_PREFIX/<type>/<hash>/clean/<tier><branch>.webp). Never
    # on the public route: cdn.describe with {"clean": true} — service callers
    # only — hands out a short-lived signed `clean_url` for it.
    "WATERMARK_KEEP_CLEAN": True,
    # Where stored-but-not-public image bytes live: the original of a
    # watermarked image and the clean copies of its renditions. The operator
    # DENIES this prefix on the public media route (a deny rule, not an
    # allowlist — nothing else moves). Served only via signed URLs and the
    # uploader's own original download.
    "PROTECTED_MEDIA_PREFIX": "protected",
    # Lifetime of a signed protected-media URL (seconds). Long enough for a
    # vision provider to fetch it, short enough that a leaked one dies fast.
    # What is played has its own (the next two).
    "SIGNED_MEDIA_TTL_SECONDS": 900,
    # Lifetime of a signed link to a video in the private tree and to its
    # poster. A player fetches the file in parts while it plays, so a pause has
    # to fit in. Whoever holds the link can open it for that long, also after
    # the message it was in is deleted.
    "SIGNED_VIDEO_TTL_SECONDS": 3600,
    # The same for a recording. None: 3600, or SIGNED_MEDIA_TTL_SECONDS where
    # the host has set that, to whatever value.
    "SIGNED_AUDIO_TTL_SECONDS": None,
    # Scheme and host put before every signed link, for a site on another
    # origin than this API ("https://api.example.com"). Empty: the link is
    # relative to the host that answers (checks.W030, checks.I031).
    "SIGNED_URL_BASE": "",
    # An nginx `internal` location over MEDIA_ROOT, e.g. "/_cdn_files/". When
    # set, the signed route checks the link and answers with X-Accel-Redirect,
    # and nginx sends the bytes and answers ranges. Only behind such an nginx:
    # without it the answer is empty.
    "SIGNED_MEDIA_ACCEL_PREFIX": "",
    # --- cdn.import_from_url (SSRF-hardened egress fetcher) ---------------
    # Body size cap for a fetched image (bytes). Aborts the stream mid-flight
    # once crossed — kept below MAX_IMAGE_SIZE since avatars are small and a
    # tighter cap shrinks the DoS surface of the outbound fetch.
    "IMPORT_FROM_URL_MAX_BYTES": 10 * 1024 * 1024,
    # Connect/read timeout (seconds) for the fetch.
    "IMPORT_FROM_URL_TIMEOUT": 5.0,
    # Max redirect hops; each hop is re-validated (scheme + DNS + IP).
    "IMPORT_FROM_URL_MAX_REDIRECTS": 3,
    # Per-caller fixed-window quota ("N/s|m|h|d") — open-proxy defence.
    "IMPORT_FROM_URL_RATE": "10/h",
    # --- ownership, dedup scoping and per-owner quotas -------------------
    # Scope of content-hash deduplication on every intake path.
    #
    #   "owner"  — a hash lookup only ever matches objects the *calling*
    #              principal already owns. The default.
    #   "global" — accepted, and the same as "owner" since 0.37 (checks.W006).
    #
    # Every uploader of the same bytes has a row of their own; the bytes are
    # stored once.
    "DEDUP_SCOPE": "owner",
    # Per-owner storage ceilings across images + videos + files. The defaults
    # are deliberately generous rather than absent: an identity that costs one
    # POST to mint must not have an unbounded quota, and a real user is
    # nowhere near these numbers.
    #
    # Removing a ceiling takes the literal string "unlimited". It used to take
    # 0 — and, because the code read `int(setting or 0)`, also None, "" and a
    # missing key, so three ways of *saying nothing* meant "no ceiling". A
    # value that is neither "unlimited" nor a positive number falls back to
    # the default below and is reported by checks.W007.
    "MAX_OBJECTS_PER_OWNER": 1000,
    "MAX_BYTES_PER_OWNER": 2 * 1024 * 1024 * 1024,
    # --- celery routing for the variant pipeline -------------------------
    # Which queue the two variant-generation tasks are sent to.
    #
    # None (the default) sends nothing: the task carries no `queue` option and
    # lands on the app's own default queue, so a vanilla single-queue worker
    # (`celery -A app worker`) consumes it with no configuration at all.
    #
    # These were literals — `@shared_task(queue="thumbnails")` and
    # `queue="previews")` — baked into tasks.py. Any deployment that shards
    # work per service by setting CELERY_TASK_DEFAULT_QUEUE (and running one
    # worker per queue, which is the ordinary way to shard) had zero consumers
    # on "thumbnails" and "previews". Nothing failed: the upload returned 201
    # with the full ladder of variant URLs, the messages sat in queues no
    # process was listening on, and every one of those URLs 404'd forever.
    # A fleet's image pipeline was dead for as long as it took somebody to
    # open an avatar.
    #
    # A fleet that does shard sets these explicitly to the queue names its
    # workers consume; `checks.W008` reports the case where they name a queue
    # this process has no in-process evidence anybody consumes.
    "THUMBNAILS_QUEUE": None,
    "PREVIEWS_QUEUE": None,
    # Cadence of the `retry_unprocessed` safety net, as crontab kwargs, for
    # hosts that wire `tasks.get_cdn_beat_schedule()` into CELERY_BEAT_SCHEDULE.
    # The task is what picks up an image whose variant messages were lost;
    # nothing here schedules itself.
    "RETRY_UNPROCESSED_SCHEDULE": {"minute": "*/5"},
    # --- unclaimed-media TTL (the media reference counter's grace) -------
    # Hours an upload may stay claimed by NOTHING before `services.
    # sweep_unclaimed` reaps it — bytes and row. The clock is the
    # `unreferenced_since` stamp: set at upload, cleared while `refs` is
    # non-empty, restamped the moment the last ref is detached — so the TTL
    # counts from when the object became unreferenced, never from
    # created_at, and referenced media is never swept regardless of age.
    # 48 h is a weekend-long draft: an upload attached to nothing survives
    # a Friday-evening form abandoned until Monday morning. An unusable
    # value (0, negative, not a number, over 1000 years) is an Error at start
    # (checks.E028) and the sweep refuses to run.
    "UNCLAIMED_TTL_HOURS": 48,
    # Cadence of the sweep, as crontab kwargs, consumed by
    # `tasks.get_cdn_beat_schedule()` alongside RETRY_UNPROCESSED_SCHEDULE.
    # Nothing schedules itself: a host wires the returned dict into
    # CELERY_BEAT_SCHEDULE (or runs `manage.py cdn_sweep_unclaimed` from
    # cron). checks.W013 warns when this process runs beat for other work
    # and the sweep entry is absent. Hourly is plenty against a 48 h TTL.
    "SWEEP_UNCLAIMED_SCHEDULE": {"minute": "0"},
    # --- released media (`collection.collect_released`) -------------------
    # Hours an object is kept after its LAST reference was released. Unlike
    # the sweep above, the collector never touches an object nothing ever
    # claimed, so it is safe in a deployment older than claims. 8 days: longer
    # than the 7 between two full `cdn_claims_sync` scans, so a claim lost in
    # delivery is asserted again before the file goes. Files of an erased
    # account do not wait for it. An unusable value is an Error at start
    # (checks.E028) and nothing is deleted by age.
    "RELEASED_TTL_HOURS": 192,
    # Whether released objects are deleted at all. False: neither job takes one,
    # whatever its age; `collect_released` still finishes erasures, so keep it
    # scheduled.
    "COLLECT_RELEASED": True,
    # Cadence of the collector, as crontab kwargs, consumed by
    # `tasks.get_cdn_collect_beat_schedule()`. Nothing schedules itself;
    # checks.W023 warns when this process runs beat without it.
    "COLLECT_RELEASED_SCHEDULE": {"minute": "30"},
    # Holders ("<service>/<entity_type>", as in `refs`) that legitimately keep
    # a file after the account that uploaded it is erased, also when they claimed
    # it in that account's name, e.g. a workspace logo. Such a file stays without
    # its uploader and file name and is listed in the erasure's receipt. A claim
    # without a proven owner holds a file in any case (stapel_cdn.claims).
    "ERASURE_RETAINED_REFS": (),
    # --- location privacy ------------------------------------------------
    # Re-encode every image original BEFORE it is written so no metadata of
    # the upload (EXIF incl. GPS, XMP, IPTC, ...) reaches storage
    # (`geostrip.sanitize_image`), and encode every variant without metadata.
    # Orientation is baked into the pixels. `file_hash` stays the hash of the
    # bytes the client sent (the `file/exists/` lookup key).
    # Files: an image sent to the generic route is re-encoded too, by its bytes.
    # Existing originals: `manage.py cdn_strip_location_metadata` (background).
    "STRIP_LOCATION_METADATA": True,
    # Keep what the upload carried (EXIF/GPS/XMP/IPTC, read in the sanitiser
    # child, bounded to 64 KiB of JSON; without the location, see the next
    # key) on `Image.source_metadata` for
    # operators: admin only, behind the `cdn.view_image_source_metadata`
    # permission, never in a file or an API response. Erased with the row and
    # cleared when the owner is erased. False keeps nothing. Only effective
    # while STRIP_LOCATION_METADATA is on (otherwise the file keeps it).
    "PRESERVE_SOURCE_METADATA": True,
    # Keep the location in that copy as well: GPS tags, the XMP packet, IPTC
    # places (`source_metadata.without_location` is the exact list).
    # checks.W024 warns while it is on. Copies stored earlier are cleaned by
    # `manage.py cdn_drop_source_location --apply`, not by this setting.
    "PRESERVE_SOURCE_LOCATION": False,
    # Days a row keeps its source metadata. None keeps it while the image
    # exists. Once set, `tasks.purge_source_metadata` (beat entry from
    # `get_cdn_beat_schedule()`, cadence SOURCE_METADATA_PURGE_SCHEDULE) or
    # `manage.py cdn_purge_source_metadata` clears it on older rows; the
    # image and its re-encode report stay.
    "SOURCE_METADATA_RETENTION_DAYS": None,
    "SOURCE_METADATA_PURGE_SCHEDULE": {"minute": "17", "hour": "3"},
    # Largest stored original, in pixels (width * height). A larger image is
    # downscaled in the sanitiser child (orientation first, lanczos3) to fit;
    # 24 MP is 6000x4000 at 3:2, 5657x4243 at 4:3 — what a 24 MP camera
    # writes and well above any rendition this library serves (1080 px).
    # A pixel budget rather than a long-edge cap, so a panorama keeps its
    # detail. 0 / None / "none" keeps every original at full resolution.
    "MAX_STORED_PIXELS": 24_000_000,
    # Byte budget of a stored (re-encoded) original. None means
    # MAX_IMAGE_SIZE. Over it, lossy stills step quality 95 -> 90 -> 85 -> 80,
    # lossless PNG/WebP are re-encoded at maximum compression, then a still is
    # downscaled (at most 3 steps); animations are never resized (animated
    # lossy WebP gets the quality steps). A 413 remains for what is still
    # over it, logged with every attempt.
    "MAX_STORED_IMAGE_SIZE": None,
    # The decode runs in a child interpreter. `SANITIZE_PYTHON` names it
    # (default: sys.executable when that is a python, else sys.prefix/bin/python;
    # under uWSGI / mod_wsgi sys.executable is the server, so set it there).
    # `SANITIZE_TIMEOUT_S` kills a decode that runs longer (keep it under the
    # web server's request timeout, gunicorn's default is 30 s).
    # `SANITIZE_MAX_CONCURRENCY` bounds simultaneous child decoders per process;
    # when all slots are busy the upload is refused with a retryable 503.
    "SANITIZE_PYTHON": None,
    "SANITIZE_TIMEOUT_S": 20,
    "SANITIZE_MAX_CONCURRENCY": 2,
    # Seconds an upload waits for a free decoder slot before the retryable 503.
    "SANITIZE_QUEUE_WAIT_S": 10,
    # The same wait for `cdn.import_from_url` (provider avatars at sign-in):
    # short, because the caller is usually inside a login and an avatar is
    # optional — when every slot stays busy the import fails with code
    # `sanitizer_busy` and the caller goes on without it.
    "IMPORT_SANITIZE_QUEUE_WAIT_S": 1,
    # Wall-clock budget of one `cdn.import_from_url` (fetch + sanitise), in
    # seconds: the caller is usually a sign-in. Checked between network
    # reads (each bounded by IMPORT_FROM_URL_TIMEOUT) and passed to the
    # sanitiser as its timeout; over it the import fails with code
    # `deadline_exceeded` and the caller goes on without the avatar.
    "IMPORT_DEADLINE_S": 5.0,
    # --- generic (non-image, non-video) intake ---------------------------
    # Upload size cap for GenericFileUploadView (bytes).
    "MAX_FILE_SIZE": 50 * 1024 * 1024,
    "ALLOWED_FILE_EXTENSIONS": (
        ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
        ".txt", ".csv", ".zip", ".rar", ".7z", ".gz",
    ),
    # A Content-Type the caller declares is not evidence, so this list is a
    # narrowing device, not a verdict — which is exactly why
    # "application/octet-stream" is NOT in it. It is the universal "some
    # bytes" type any client may declare for anything, so shipping it in the
    # default allowlist reduced the gate to a no-op by construction: every
    # payload the list was written to exclude passes it by naming it. A host
    # that genuinely intakes opaque binaries adds it back explicitly.
    "ALLOWED_FILE_MIME_TYPES": (
        "application/pdf",
        "application/msword",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.ms-excel",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.ms-powerpoint",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "text/plain",
        "text/csv",
        "application/zip",
        "application/x-rar-compressed",
        "application/x-7z-compressed",
        "application/gzip",
    ),
    # Path prefix under which non-image originals (documents, archives,
    # audio) are stored, so an operator has ONE prefix to deny on the public
    # media route / bucket policy instead of having to enumerate types.
    # Empty keeps the historical flat layout; only NEW uploads move, stored
    # rows keep the path recorded in the database.
    "PRIVATE_MEDIA_PREFIX": "private",
    # The URL this library hands out for an object under PRIVATE_MEDIA_PREFIX
    # (serializers, describe snapshots, admin). "signed": a short-lived signed
    # link served by the app (media/signed/<token>/, SIGNED_*_TTL_SECONDS),
    # so the operator can deny the prefix on the public media route. "public":
    # MEDIA_URL + path, readable by anyone who learns it — only for a
    # deployment that means its private objects to be world-readable
    # (checks.W016). Any other value is "signed".
    "PRIVATE_MEDIA_URLS": "signed",
    # Where a new video is until a holder claims it: "private" (the uploader has
    # signed links) or "public", for a host whose own code shows videos without
    # claiming them. Any other value is "private". Videos stored before 0.38.0
    # stay where they are.
    "VIDEO_BEFORE_CLAIM": "private",
    # Services whose claim (cdn.refs_sync) keeps a video private. The claim of
    # any other service publishes it for as long as it lasts; "private" in the
    # claim goes before both lists.
    "PRIVATE_CLAIM_SERVICES": ("chat",),
    # Services whose claim leaves a video where it is.
    "NEUTRAL_CLAIM_SERVICES": ("moderation",),
    # Seconds one video may take to be written without its metadata. The upload
    # waits for it.
    "VIDEO_CLEAN_TIMEOUT": 120,
    # True: a video that cannot be written without its metadata here (no ffmpeg)
    # is refused with 503. False: it is stored as it came, and the answer says
    # "metadata_removed": false (checks.W033).
    "VIDEO_REQUIRE_CLEAN": False,
    # A public claim that does not prove its uploader is shown from a copy without a
    # name ("copy"). "withhold": not of a video that has had a private claim; its
    # ref comes back in "withheld". Any other value is "withhold" (checks.E029).
    "VIDEO_PUBLISH_UNPROVEN": "copy",
    # Who an HTTP path of this library hands a URL to a private or protected
    # object's bytes to (stapel_cdn.access): "owner" — the principal holding
    # the ref, or a service caller; "owner_and_staff" — staff as well;
    # "any" — whoever the endpoint's guard admits (checks.W017). Any other
    # value is "owner". It holds for the viewer_id of the comm Functions as
    # well; with "any" they give the URLs of a private object to every call.
    "PRIVATE_URL_AUDIENCE": "owner",
}

cdn_settings = AppSettings(
    "STAPEL_CDN",
    defaults=DEFAULTS,
    import_strings=("WATERMARK",),
    # The quotas take the word "unlimited" as well as a number; ownership.py
    # parses the string itself. So does collection.py for its switch: core's
    # answer to a value that is no boolean is the default, which is to delete.
    env_raw=("MAX_OBJECTS_PER_OWNER", "MAX_BYTES_PER_OWNER", "COLLECT_RELEASED"),
)



def host_has_set(key: str) -> bool:
    """Whether the host gave ``key`` a value, the default's own value included:
    in ``STAPEL_CDN``, as a flat Django setting or in the environment. ``None``
    and a blank string are no value (an env template leaves ``KEY=`` behind)."""
    from django.conf import settings

    overrides = getattr(settings, cdn_settings.namespace, None) or {}
    if key in overrides:
        value = overrides[key]
    elif hasattr(settings, key):
        value = getattr(settings, key)
    else:
        value = next(filter(None, map(os.environ.get, cdn_settings.env_var_names(key))), None)
    return value is not None and bool(str(value).strip())


__all__ = [
    "cdn_settings",
    "host_has_set",
    "DEFAULTS",
    "DEFAULT_ASSET_TYPES",
    "DEFAULT_UPLOAD_TYPE",
    "DEFAULT_ENABLED_SUBMODULES",
    "DEFAULT_MEDIA_KINDS",
    "DEFAULT_THUMBNAIL_SIZES",
    "DEFAULT_PREVIEW_SIZES",
    "DEFAULT_VARIANT_SIZES",
]
