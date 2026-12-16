# CONFIG.MD — stapel-cdn

Config registry for **stapel-cdn** (`static-scaffold-and-config.md` §2). One
row per configuration key the module reads, its **source**, what it is for,
whether it is required, and its default. `env` = an environment variable, the
`STAPEL_CDN` settings dict or a flat setting; a `bool`/`int`/`float` key is
read back from the environment in its default's type (stapel-core 0.93+).
`settings` = the `STAPEL_CDN` dict or a flat setting only: container-shaped
keys (stapel-core refuses a bare env string for them, `conf.E002`) and the
`WATERMARK` import string (never read from the environment, `conf.W001`).

Every key is read through `cdn_settings` (`stapel_cdn.conf.AppSettings`,
namespace `STAPEL_CDN`). Resolution order per key: `settings.STAPEL_CDN`
dict → a flat Django setting of the same name → environment variable → the
default below.

`ASSET_TYPES` is shared with the client-side `stapel_core.django.cdn`
package under the **same** `STAPEL_CDN["ASSET_TYPES"]` key
(cdn-modularity.md §2.1/§5) — a host project sets it once and both the
`CdnImageField` validation (client) and `Image.type` choices (this server)
agree on what's legal. `ENABLED_SUBMODULES` is the opt-in registry for the
`video`/`recordings` submodules (cdn-modularity.md §2.2/§3) — turning one on
is what makes `checks.check_submodule_binaries`'s ffmpeg probe for that
submodule active. `images` is enabled by default and gates two probes: `E001` (no libvips at
all — it is the only image decoder the library has since 0.10) and `E004` (libvips present but
blind to a format `ALLOWED_IMAGE_EXTENSIONS` declares allowed). A deployment running stapel-cdn
as passthrough file storage drops `images` from the tuple and is not asked to install libvips.

## stapel-cdn

| Key | Source | Purpose | Required | Default |
|-----|--------|---------|----------|---------|
| ASSET_TYPES | settings | axis: `Image.type` choices — open, host-extendable (shared with client-side `stapel_core.django.cdn`). | no | `("avatar",)` |
| DEFAULT_UPLOAD_TYPE | env | the type `POST /upload/image/` stores when the request names none (`type` field). `None` means the sole `ASSET_TYPES` entry; with several entries the caller must name the type (400 `error.400.image_type_required`). A value not in `ASSET_TYPES` makes the endpoint answer 400 and raises `stapel_cdn.assets.W014` at boot. | no | `None` |
| ENABLED_SUBMODULES | settings | axis: which of `images`/`video`/`recordings` this deployment turns on — gates the ffmpeg system-check probes for `video`/`recordings`. | no | `("images",)` |
| MEDIA_KINDS | settings | axis: open media-kind registry, merged over `stapel_cdn.kinds.BUILTIN_MEDIA_KINDS` (`image`, `gif`, `video`, `audio`, `file`). An entry replaces a builtin, `None` removes one. Entry shape: `{"model": "image"\|"video"\|"audio"\|"file", "extensions": (...), "asset_types": (...), "preview": "blur"\|"poster"\|"waveform"\|None, "animated": bool}`. Stickers or any later kind are a dict literal here, not a release. Malformed entries → `checks.W009`. | no | `{}` |
| MICRO_PREVIEW_MAX_BYTES | env | Byte ceiling for ONE inline preview, measured on the finished `data:` URI (base64 expansion included — exactly what lands in a JSON payload). A 16px WebP LQIP is ~300-800 B, a 240x40 waveform strip ~1.5-3 KB, so 4 KiB is ~5x headroom and bounds a 40-attachment chat page at ~160 KB. Enforced by **downgrade-then-refuse**, never truncation: WebP quality ladder → smaller waveform strip → no preview at all with `meta_reason: "preview_over_budget"`. Applied on **read** too, so lowering it takes effect for rows stamped earlier. An unusable value falls back to this default (`checks.W011`). | no | `4096` |
| DESCRIBE_PERMISSIONS | settings | permission classes (dotted paths, ALL must pass) of `POST /cdn/api/v1/describe/`. Default is the seam the read endpoints use: signed in (guest sessions included) **or** an internal service call. The endpoint answers for refs the caller did not upload — that is the case it exists for — and the snapshot it returns carries no uploader identity, filename or `refs[]`, which is why it is not owner-scoped the way `FileExistsView` is. Tighten to `["stapel_core.django.api.permissions.IsServiceRequest"]` to keep describe service-side; open to `["rest_framework.permissions.AllowAny"]` for public media, and then `DESCRIBE_ANON_THROTTLE` is the only brake. An entry that does not import → `checks.E005`; an EMPTY list means no guard at all (DRF reads no permission classes as "everyone passes") → `checks.W012`. | no | `["stapel_cdn.permissions.IsAuthenticatedOrService"]` |
| DESCRIBE_THROTTLE | env | throttle rate of `POST /describe/` (DRF `ScopedRateThrottle`, scope `cdn_describe`). Batch size IS response size here — 50 snapshots x `MICRO_PREVIEW_MAX_BYTES` at the ceiling — so this rate bounds bytes, not just queries. Unparseable → `checks.E005` (the rate is read per request, so it would 500 every call). | no | `60/min` |
| DESCRIBE_ANON_THROTTLE | env | throttle rate applied to anonymous callers of `POST /describe/`. The view checks throttles **before** permissions, so this brakes anonymous callers under the default `DESCRIBE_PERMISSIONS` (which refuses them) as well as being the only brake once the guard is opened. Empty means that class of caller is unthrottled, not broken; unparseable → `checks.E005`. | no | `10/min` |
| WAVEFORM_SIZES | settings | Waveform strip geometry (pixels), best first; each is rendered and encoded until one fits `MICRO_PREVIEW_MAX_BYTES`. | no | `((240, 40), (120, 32))` |
| WAVEFORM_COLOR | env | Ink colour passed to ffmpeg's `showwavespic` filter. | no | `"#3f7fbf"` |
| POSTER_FRAME_AT | env | Second the video poster frame is lifted from. 0 takes the first frame, which on real footage is often a black fade-in. | no | `1.0` |
| POSTER_MAX_WIDTH | env | Max width of the derived poster written to `MEDIA_ROOT/video/<hash>/poster.webp`. The inline micro poster is separate. | no | `720` |
| MEDIA_TOOL_TIMEOUT | env | Wall-clock ceiling (seconds) on any single ffprobe/ffmpeg call. A tool that hangs degrades with `meta_reason: "tool_timeout"` instead of pinning a worker. | no | `30.0` |
| THUMBNAIL_SIZES | settings | min-side thumbnail tiers (no w/h branches). | no | `(16, 32, 64, 120)` |
| PREVIEW_SIZES | settings | preview tiers (w/h branches each). | no | `(160, 240, 480, 560, 720, 1080)` |
| MAX_IMAGE_SIZE | env | upload size cap for images, bytes — checked on the uploaded bytes only. The stored re-encode has its own budget, `MAX_STORED_IMAGE_SIZE`. | no | `20 * 1024 * 1024` |
| ALLOWED_IMAGE_EXTENSIONS | settings | accepted image file extensions. Must be decodable by the deployment's libvips — `checks.E004` fails the boot when this advertises a format that build cannot read, rather than letting an uploader be told their file is invalid. The default is what a stock `stapel-cdn[images]` install decodes, so it passes E004 with nothing configured; widen it only alongside a libvips build that reads the added format (`.bmp` needs the ImageMagick module — libvips has no native BMP reader). | no | `.jpg .jpeg .png .gif .webp .avif .heic .heif` |
| ALLOWED_VIDEO_EXTENSIONS | settings | accepted video file extensions. `.3gp` and `.m4v` are what phone cameras write. | no | `.mp4 .webm .mov .avi .mkv .3gp .m4v` |
| MAX_VIDEO_SIZE | env | upload size cap for videos, bytes — enforced before the body is hashed. | no | `100 * 1024 * 1024` |
| ALLOWED_AUDIO_EXTENSIONS | settings | accepted audio file extensions (`AudioUploadView`; passthrough storage always accepts these). `.webm` is what a browser's MediaRecorder produces. | no | `.webm .ogg .opus .m4a .mp3 .wav .flac .aac` |
| MAX_IMAGE_PIXELS | env | decompression-bomb cap — an upload wider*taller than this is refused from the header, before any pixel is decoded, with `400 error.400.image_too_many_pixels` (`width`, `height`, `max` in the params; logged at WARNING). Exact since 0.10 (Pillow used to only raise above *2x* the configured number). | no | `50_000_000` |
| MAX_AUDIO_SIZE | env | upload size cap for audio recordings, bytes; checked before the body is hashed. | no | `50 * 1024 * 1024` |
| REQUIRE_DECODER | env | whether image storage requires a working decoder. With no libvips the pixel cap and the decode never run, so `True` refuses the upload (503) instead; `False` keeps the signature-only passthrough. | no | `True` |
| WATERMARK | settings | dotted path to (or a) callable `(pyvips.Image) -> pyvips.Image` applied to preview variants; empty disables watermarking. | no | `""` |
| WATERMARK_TEXT | env | text rendered by the built-in `stapel_cdn.watermarks.text_watermark` engine. | no | `""` |
| WATERMARKS | settings | per-site logo watermarks: site key (the `stapel_core.sites` brand key recorded in `Image.site_key`) -> `{PATH, POSITION, SCALE, MAX_HEIGHT, MARGIN, OPACITY}`; wins over WATERMARK for that image. | no | `{}` |
| WATERMARK_DEFAULT_SITE | env | spec key for images with no recorded site; empty leaves them clean. | no | `""` |
| WATERMARK_MIN_SIDE | env | renditions whose shorter side is below this stay clean. | no | `240` |
| WATERMARK_ASSET_TYPES | settings | image types that get the per-site watermark; empty = all. | no | `()` |
| WATERMARK_KEEP_CLEAN | env | also write each watermarked rendition clean, under the protected tree (`<PROTECTED_MEDIA_PREFIX>/<type>/<hash>/clean/`); internal readers get a signed `clean_url` from `cdn.describe` with `{"clean": true}`. | no | `True` |
| PROTECTED_MEDIA_PREFIX | env | where the original of a watermarked image and its clean copies are stored. **Deny this prefix on the public media route**; it is served only through signed links and the uploader's own `images/<type>/<hash>/original/` download. | no | `"protected"` |
| SIGNED_MEDIA_TTL_SECONDS | env | lifetime of a signed protected-media link (`media/signed/<token>/`). | no | `900` |
| IMPORT_FROM_URL_MAX_BYTES | env | `cdn.import_from_url` body size cap, bytes. | no | `10 * 1024 * 1024` |
| IMPORT_FROM_URL_TIMEOUT | env | `cdn.import_from_url` connect/read timeout, seconds. | no | `5.0` |
| IMPORT_FROM_URL_MAX_REDIRECTS | env | `cdn.import_from_url` max redirect hops (each re-validated: scheme + DNS + IP). | no | `3` |
| IMPORT_FROM_URL_RATE | env | `cdn.import_from_url` per-caller fixed-window quota (`N/s\|m\|h\|d`). | no | `10/h` |
| DEDUP_SCOPE | env | axis: who a content-hash lookup may match — `owner` (only the calling principal's rows) or `global` (deployment-wide pool; opt-in, warned about by `checks.W006`). | no | `owner` |
| MAX_OBJECTS_PER_OWNER | env | per-owner object ceiling across images + videos + files. `"unlimited"` opts out explicitly; any other unusable value fails closed to this default (`checks.W007`). | no | `1000` |
| MAX_BYTES_PER_OWNER | env | per-owner byte ceiling across images + videos + files. Same `"unlimited"` opt-out and same fail-closed rule. | no | `2 * 1024 * 1024 * 1024` |
| MAX_FILE_SIZE | env | upload size cap for the generic (non-image, non-video) intake, bytes. | no | `50 * 1024 * 1024` |
| ALLOWED_FILE_EXTENSIONS | settings | accepted generic-file extensions. | no | `.pdf .doc .docx .xls .xlsx .ppt .pptx .txt .csv .zip .rar .7z .gz` |
| ALLOWED_FILE_MIME_TYPES | settings | accepted generic-file `Content-Type` values. An upload that declares none is refused; `application/octet-stream` is deliberately NOT shipped (it is any client's word for "anything") — a host intaking opaque binaries adds it back. | no | the document/archive list in `conf.py` |
| THUMBNAILS_QUEUE | env | celery queue for `tasks.generate_thumbnails`. `None` sends with **no** `queue` option, so the task lands on the app's own default queue and a vanilla single-queue worker drains it. Set it only in a fleet that shards queues per service, to the name that fleet's worker consumes (`-Q`). Was the hardcoded literal `"thumbnails"` through 0.14 — a deployment setting `CELERY_TASK_DEFAULT_QUEUE` had zero consumers on it and every generated variant URL 404'd forever. `checks.W008` reports a value nothing Django-visible corroborates. | no | `None` |
| PREVIEWS_QUEUE | env | celery queue for `tasks.generate_previews`. Same rule, same history (the literal was `"previews"`), same `checks.W008`. | no | `None` |
| RETRY_UNPROCESSED_SCHEDULE | settings | crontab kwargs for the `retry_unprocessed` safety net, consumed by `tasks.get_cdn_beat_schedule()`. Nothing schedules itself: a host that never wires the returned dict into `CELERY_BEAT_SCHEDULE` never runs it. | no | `{"minute": "*/5"}` |
| UNCLAIMED_TTL_HOURS | env | hours an upload may stay claimed by nothing before `services.sweep_unclaimed` reaps it, bytes and row. The clock is `unreferenced_since` — stamped at upload, cleared while `refs` is non-empty, restamped when the LAST ref is detached — so the TTL counts from when the object became unreferenced, never from `created_at`, and referenced media is never swept regardless of age. 48 h survives a weekend-long draft. An unusable value fails closed to this default. | no | `48` |
| SWEEP_UNCLAIMED_SCHEDULE | settings | crontab kwargs for the unclaimed-media sweep, consumed by `tasks.get_cdn_beat_schedule()` alongside `RETRY_UNPROCESSED_SCHEDULE`. Nothing schedules itself; `checks.W013` warns when this process runs beat for other work and the sweep entry is absent (a host may sweep from cron via `manage.py cdn_sweep_unclaimed` instead). | no | `{"minute": "0"}` |
| STRIP_LOCATION_METADATA | env | remove all image metadata (EXIF/GPS, XMP, IPTC, ...) from every original before it is stored, by re-encoding it with libvips keeping only the ICC profile (orientation baked in): JPEG->JPEG q95, PNG->PNG lossless, WebP->WebP, GIF->GIF/PNG, HEIC/AVIF->JPEG. Variants are ICC-only too. An image that cannot be re-encoded is refused (`error.400.image_not_sanitizable`), never stored as sent. `file_hash` stays the hash of the uploaded bytes. Existing originals: `manage.py cdn_strip_location_metadata [--dry-run]`. | no | `True` |
| PRESERVE_SOURCE_METADATA | env | keep what an upload carried (EXIF incl. GPS, XMP, IPTC; read in the sanitiser child, bounded to 64 KiB of JSON, binary blobs replaced by size markers) on `Image.source_metadata` for operators: admin only, behind the `cdn.view_image_source_metadata` permission (superusers implicitly), each view sent to the `STAPEL_ACCESS["AUDIT_SINK"]`; never in a file, serializer, describe snapshot or comm answer. Cleared when the owner is erased; in the subject's GDPR export. `False` keeps nothing. Needs `STRIP_LOCATION_METADATA` on. | no | `True` |
| MAX_STORED_PIXELS | env | largest stored original in pixels (width*height): a larger image is downscaled in the sanitiser child (orientation first, lanczos3). A pixel budget, not a long-edge cap, so a panorama keeps its detail. `0` / `None` / `"none"` keeps full resolution. | no | `24_000_000` |
| MAX_STORED_IMAGE_SIZE | env | byte budget of the stored (re-encoded) original; `None` = `MAX_IMAGE_SIZE`. Over it, JPEG/WebP quality steps 95 -> 90 -> 85 -> 80, then the image is downscaled (at most 3 steps). `413 error.413.file_too_large` remains only for what still does not fit (lossless/animated), logged with every attempt. | no | `None` |
| IMPORT_SANITIZE_QUEUE_WAIT_S | env | `SANITIZE_QUEUE_WAIT_S` for `cdn.import_from_url` (provider avatars at sign-in): when every decoder slot stays busy that long the import fails with code `sanitizer_busy` and the caller goes on without the avatar. | no | `1` |
| SANITIZE_PYTHON | settings | interpreter that runs the sanitising child (`python -I -m stapel_cdn._sanitize_worker`). `None` = `sys.executable` when it is a python, else `sys.prefix/bin/python`. **Set it under uWSGI / mod_wsgi**, where `sys.executable` is the server binary. | no | `None` |
| SANITIZE_TIMEOUT_S | settings | seconds before a decode is killed and the upload refused. Keep it below the web server's request timeout (gunicorn default 30 s). | no | `20` |
| SANITIZE_MAX_CONCURRENCY | settings | simultaneous child decoders per process; when all are busy an upload waits `SANITIZE_QUEUE_WAIT_S`, then gets a retryable `503 error.503.image_sanitizer_busy`. | no | `2` |
| SANITIZE_QUEUE_WAIT_S | settings | seconds an upload waits for a free decoder slot before the retryable `503 error.503.image_sanitizer_busy` (carries `Retry-After`). | no | `10` |
| PRIVATE_MEDIA_PREFIX | env | path prefix for non-image originals, so an operator has one prefix to deny on the public media route. Empty keeps the flat layout. | no | `private` |
| PRIVATE_MEDIA_URLS | env | the URL handed out for an object under `PRIVATE_MEDIA_PREFIX` (serializers, describe snapshots, admin). `"signed"`: a short-lived app-served link (`media/signed/<token>/`, `SIGNED_MEDIA_TTL_SECONDS`), so the prefix can be denied on the public media route. `"public"`: `MEDIA_URL` + path, readable by anyone who learns it (`checks.W016`). Any other value is `"signed"`. Protected names are signed whatever this says. | no | `"signed"` |
| PRIVATE_URL_AUDIENCE | env | who an HTTP path of this library (`POST /describe/`, upload and `file/exists` answers, `images/<type>/random`, the admin) hands a URL to a private or protected object's bytes. `"owner"`: the principal holding the ref, or a service caller (`X-API-KEY`); everyone else gets the metadata with `meta_reason: "not_authorized"` and no URL. `"owner_and_staff"`: staff as well. `"any"`: whoever the endpoint's guard admits — the behaviour up to 0.30.0 (`checks.W017`). Any other value is `"owner"` (`checks.W017` names it). The comm Functions `cdn.describe` / `cdn.describe_many` answer services and are not affected. | no | `"owner"` |
