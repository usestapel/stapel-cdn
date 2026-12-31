# stapel-cdn — MODULE.md

Agent-facing map of this module: what it provides, its fork-free extension points, and
anti-patterns. Use it to classify a desired change as **app-layer override** (do it in
the host project via an extension point below) vs **upstream contribution** (change this
package via the contribution pipeline — see `docs/stdlib-contribution-pipeline.md` and
system-design §8.6 in the platform docs). Stapel modules never import each other; all
customization must be possible **without forking**.

Package: `stapel-cdn` (PyPI) · Django app: `stapel_cdn` (app label `cdn`) ·
Depends on `stapel-core` only · Optional extras: `images` (pyvips — the one image decoder,
system check), `video`/`recordings` (ffmpeg — a system binary, not a pip package; these
extras are opt-in markers, paired with `STAPEL_CDN["ENABLED_SUBMODULES"]`), `files` (no
extra needed — passthrough), `s3` (reserved: **S3 is not connected**, the extra installs
boto3 and changes nothing; not part of `all`). See the submodule table below and
`CONFIG.MD` for the full settings registry.

## What this module provides

- **Models** (`stapel_cdn.models`): `Image`, `Video`, `File`, `Audio` — content-addressed
  media, deduplicated by SHA-256 `file_hash`. Each carries a `refs` JSONField tracking
  `service/entity_type/entity_id` back-references from other modules' entities.
  `uploaded_by` FKs `settings.AUTH_USER_MODEL`. `Audio` (the "recordings" submodule,
  cdn-modularity.md §7.2) is passthrough storage always available — no extra required;
  `is_compressed` tracks the separate, still-unimplemented ffmpeg-audio compression pass
  (`services.AudioProcessingService.compress_audio`, a documented stub — never silently
  marks a recording compressed). `AudioProcessingService.extract_metadata` is real:
  duration + the base64 waveform strip a voice message renders with.
  `Image`/`Video`/`Audio` each carry `preview_b64` (the inline placeholder) and
  `meta_reason` (the named reason one is missing); `Video` adds `has_poster`.
- **HTTP API** (`stapel_cdn.urls` → v1 canon `/cdn/api/v1/...`, api-versioning.md §2;
  the URL set itself lives in `stapel_cdn.urls_v1`): `upload/image/`, `upload/avatar/`,
  `upload/video/`, `upload/audio/`, `upload/file/`, `images/<type>/upload/`, `images/<type>/random/`,
  `file/exists/` (GET and POST), `describe/` (batch render metadata for refs the caller
  holds but did not necessarily upload — the browser's half of `cdn.describe_many`;
  settings-guarded and throttled, see **The render-metadata contract** below),
  `refs/sync/` (service-to-service, `IsServiceRequest`).
- **Image processing pipeline** (`stapel_cdn.services.ImageProcessingService`): libvips
  via `pyvips` — aspect-friendly tier semantics (images-and-cdn.md): thumbnail tiers
  (16/32/64/120) are **min-side** resized (`MEDIA_ROOT/<type>/<hash>/<size>.webp`),
  preview tiers (160/240/480/560/720/1080) generate **two branches** per tier —
  `{T}w.webp` (width == T) and `{T}h.webp` (height == T) — with an independent ladder
  downscale per branch and no upscaling anywhere. Square images (±1px) generate only
  the w-branch (`square` flag in the render metadata marks branches equivalent).
  Per-variant geometry `{tier, branch, url, width, height}` is persisted in
  `Image.variants_meta`. Embedded-thumbnail fast path (HEIC `heifload(thumbnail=True)`,
  JPEG `shrink=8`), optional watermark via a pluggable engine (off by default). Runs
  async on Celery queues `thumbnails` (high priority) and `previews`;
  `retry_unprocessed` task re-queues stuck images, videos and recordings;
  `collect_released` deletes media their uploader released, `sweep_unclaimed`
  reaps what nothing claimed past its TTL (see *Background work*).
  `manage.py regenerate_media` wipes generated variants and re-runs the pipeline
  (the operational relaunch step — no compatibility file layouts are kept);
  narrow it with `--type`, `--ids 1,2 --ids 3`, `--uploaded-by <user id>` and
  `--ref <service>/<entity_type>/<entity_id>` (a trailing `/` matches a prefix);
  `--dry-run` prints the exact selection;
  **Location privacy** (`stapel_cdn.geostrip`, `STAPEL_CDN["STRIP_LOCATION_METADATA"]`,
  default on): `Image.save()` replaces the upload with a libvips re-encode that
  keeps only the ICC profile (orientation baked in; HEIC/AVIF become JPEG), decoded
  in a child process (`_sanitize_worker.py`) with a timeout, and refuses what it
  cannot re-encode (`error.400.image_not_sanitizable`). Every variant is ICC-only
  (`ImageProcessingService._save_bare`). `file_hash` keeps naming the uploaded
  bytes. `File.save()` does the same for an image sent as a generic file, decided by
  its bytes (`geostrip.sanitize_file_upload`: full resolution, no byte budget, no
  source metadata kept). **Boundary of the guarantee:** JPEG, PNG, WebP, GIF, HEIC,
  HEIF and AVIF originals; documents, archives, TIFF, JPEG XL, video and audio are
  stored as received, whatever location their container or an embedded photo carries.
  **Already stored originals:** `location_stripped_at` on `Image` and `File` says when
  a row's original was known clean; NULL means nobody has judged it
  (`stapel_cdn.stripping`). An upload that matches a NULL row replaces that row's
  original with the sanitised one instead of reusing it (`stripping.bind_upload`).
  `manage.py cdn_strip_location_metadata` judges and repairs the NULL rows, their
  renditions, then marks them, so a second run has nothing to do. It deletes a file
  only when no media row of any group points at it (names are compared as files, so
  `IMG.JPG` and `IMG.jpg` on a case-insensitive volume are one), and files that never had a row
  (temporary ones, images with metadata) only in the group's own directory
  (`<type>/<hash>/`, protected and private forms included); a converted original never
  takes another file's name (the group fails instead). It is a **background or one-off deploy command, never a bootstrap step**: the
  first run after the upgrade is a full pass at seconds per image. `--limit N` and
  `--time-budget SECONDS` bound a run, `--all` revisits everything, `--only
  images|files`, `--dry-run` counts and writes nothing, `--fail-on-error` sets the exit
  code; the last stdout line (`cdn_strip_location_metadata summary: groups=...
  remaining=...`) is stable and carries counts only. It is safe next to live traffic:
  decoding and rendering hold no lock, files are replaced atomically, renditions are
  overwritten in place, and the only lock is the sibling-group row lock for the moment
  of a file copy. A started group is
  claimed for an hour (`CLAIM_SECONDS`): other runs skip it. Stopped anywhere, a run
  after that finishes the group; a failed group is released when its run ends. It
  replaces originals irreversibly, an animated PNG by its first frame, and by default
  copies what it removes, except the location, to `Image.source_metadata` first
  (`PRESERVE_SOURCE_METADATA`, `PRESERVE_SOURCE_LOCATION`). Code that writes `original` with `QuerySet.update()` must
  set `location_stripped_at=None` in the same update; code that writes an unjudged file
  into a group's directory calls `stripping.unmark_group` first. Bounds:
  `SANITIZE_TIMEOUT_S`, `SANITIZE_MAX_CONCURRENCY`, `SANITIZE_PYTHON` (set it under
  uWSGI/mod_wsgi); the child sees a minimal environment (no application secrets).
  **Stored size** (0.35): `MAX_IMAGE_SIZE` is checked on the uploaded bytes only; the
  child downscales anything over `MAX_STORED_PIXELS` (default 24 MP, orientation first;
  `0` keeps full resolution) and, while over `MAX_STORED_IMAGE_SIZE` (default
  `MAX_IMAGE_SIZE`), steps lossy quality 95 -> 90 -> 85 -> 80, re-encodes a lossless
  PNG at maximum compression, tries a lossless WebP at maximum compression and then
  down the lossy ladder, then downscales a still (at most 3 steps); animated images
  are never resized, so an animated image still over the budget is the 413 that
  remains (and so is a PNG already at maximum compression that a downscale cannot
  bring under it within the time budget). What it did is `Image.reencode_report`. `cdn_strip_location_metadata` keeps
  the resolution of old originals unless `--apply-stored-size-policy`.
  **Source metadata** (0.35, `stapel_cdn.source_metadata`): the same child reads every
  EXIF/GPS/XMP/IPTC field libvips exposes into bounded JSON (64 KiB, blobs as
  `{"omitted": "<n> bytes"}`, derived `gps`/`captured_at`/`camera`), validated by
  pydantic in the parent and stored on `Image.source_metadata`. `Image.PRIVATE_FIELDS`
  names it; `tests/test_source_metadata.py` walks every serializer, URL, comm Function,
  contract document and stored file for it, `tests/test_admin_private_fields.py` every
  admin changelist lookup. Never add it to a serializer seam. Deleting a user directly
  (admin "delete user", `user.delete()`, a queryset `delete()`) bypasses the GDPR
  providers and `uploaded_by` is `SET_NULL`, so a `pre_delete` receiver on the user
  model and its proxies (`erasure.clear_private_fields_on_user_delete`) first clears
  every `PRIVATE_FIELDS` column and `processing_log` on that user's media rows, inside the delete's
  transaction. Not covered: a raw SQL `DELETE`, `QuerySet._raw_delete()` or anything
  else that sends no `pre_delete`; run `erasure.clear_private_fields_of_owner(user_id)`
  before such a delete.

  *Privacy posture, plainly.* With the defaults (`PRESERVE_SOURCE_METADATA` on,
  `PRESERVE_SOURCE_LOCATION` off, `SOURCE_METADATA_RETENTION_DAYS` unset) this library
  **keeps the time every owned photo was taken, the camera, author and caption, for as
  long as the image exists**, so that operators can answer for content, **and not the
  place** (0.36; `source_metadata.without_location` is the exact list: the EXIF GPS
  directory, tags and comments that embed another metadata block or mention a position,
  the maker note and any other dump of bytes, the whole XMP packet, the IPTC place datasets 26, 27, 90, 92, 95, 100, 101,
  `derived.gps`). Free text such as a caption may still name a place. Copies stored
  before 0.36 keep all of it; `manage.py cdn_drop_source_location --apply` removes the
  position from them and nothing else (`location_fields`: GPS tags of EXIF, GPS and
  place properties of XMP, text chunks that are such a field, the IPTC place datasets,
  `derived.gps`; `names_location` is the definition both share). `PRESERVE_SOURCE_LOCATION=true` keeps it (`checks.W024`). The served file never
  carries any of it. Readers: holders
  of `cdn.view_image_source_metadata` (superusers implicitly) on the image change page
  and through the "location in source metadata" list filter — both audited to
  `STAPEL_ACCESS["AUDIT_SINK"]` (`cdn.source_metadata_viewed`,
  `cdn.source_metadata_filtered`); no other admin lookup, ordering, search or filter
  may touch it, for anyone (`admin.PrivateFieldsAdminMixin`, 400) — and the subject's
  own GDPR export. Only rows with an owner hold it (the owner's account erasure clears
  it on kept rows and deletes the rest); ownerless rows — `cdn.import_from_url`
  avatars, service uploads, rows whose owner was erased — keep at most the `import`
  provenance (hosts, content type, redirect count), never the file's EXIF. To hold
  less: `SOURCE_METADATA_RETENTION_DAYS=<n>` clears it on rows older than n days
  (`tasks.purge_source_metadata` via `get_cdn_beat_schedule()`, or
  `manage.py cdn_purge_source_metadata` from cron; `checks.W021`), and
  `PRESERVE_SOURCE_METADATA=false` keeps none. Residual: `validate_image_file` still reads
  image headers (dimensions, pixel cap) in the web process before the child runs;
  that read is header-only and was there before 0.34. `checks.W018` warns when HEIC is
  allowed but this libvips cannot decode HEVC (iPhone uploads would be refused).
  Refusals blame the file only when the child judged it (exit 3, exit 5 for the pixel
  cap) or crashed on it (SIGSEGV, SIGABRT, SIGBUS); a sanitiser that cannot run (no
  pyvips/libvips in `SANITIZE_PYTHON`: exit 4; cannot start; any other exit) answers
  `503 error.503.image_decoder_unavailable` with an ERROR log
  (`geostrip.LocationStripUnavailable`), and so does a child stopped by the timeout or
  killed by SIGKILL (the OOM killer; `geostrip.LocationStripInterrupted`, WARNING,
  `Retry-After: 5`). Worker exit codes are one table (`_sanitize_worker.EXIT_CODES`,
  `geostrip.EXIT_MEANINGS`, pinned by `tests/test_strip_location.py`): a new code takes
  a new number. `checks.E020`
  (Error, independent of `ENABLED_SUBMODULES`) / `W019` say so at boot. A
  deployment without libvips turns the sanitiser off explicitly
  (`STRIP_LOCATION_METADATA: False`); `REQUIRE_DECODER: False` alone does not.
  **Sibling packages' test suites** that store images through this app: install
  `stapel-cdn[images]` plus the system libvips, or set
  `STAPEL_CDN["STRIP_LOCATION_METADATA"] = False` in the test settings.
- **Fork safety** (`stapel_cdn.forksafety`): nothing in this library runs a libvips
  pipeline in a process that may fork (boot checks ask the sanitiser child via
  `geostrip.sanitizer_capabilities()`; `ready()` and module imports only load the
  library). A libvips pipeline leaves idle "libvips worker" threads for ~15 s; a
  Celery prefork parent or a `gunicorn --preload` master that forks in that window
  hands its children a pool without threads, and their first threaded libvips call
  can hang forever (always on a 2-CPU host). `ready()` installs an
  `os.register_at_fork` hook: on Linux it logs an ERROR naming the pid and holds the
  fork until libvips retires those threads (up to `forksafety.FORK_WAIT_S`, 30 s);
  if they outlive that, libvips work in the child raises
  `forksafety.LibvipsUnusableAfterFork` instead of hanging (uploads answer 503,
  `cdn.import_from_url` `image_decoder_unavailable`, tasks fail). Hosts: never run
  libvips at import time or in `AppConfig.ready()` of a pool parent. A process that
  legitimately runs libvips and also forks (`os.fork`, a `multiprocessing` pool with
  the `fork` start method) waits up to `FORK_WAIT_S` on each fork within ~15 s of its
  last libvips call, with the same ERROR; use the `spawn`/`forkserver` start method
  there. Detection reads `/proc/self/task` and the `libvips worker` thread name
  (verified on libvips 8.14, 8.16, 8.18: `forksafety.VERIFIED_LIBVIPS`); on Linux
  with `/proc` unreadable, `install()` logs one WARNING that the hook is blind.
  **One in-process entry**: every libvips call in this package outside the sanitiser
  child goes through `decoders.vips()` / `decoders.guarded_pyvips`, which run the
  after-fork guard; `tests/test_libvips_entry_points.py` fails when a module imports
  pyvips directly.
  `manage.py cdn_backfill_media_meta` stamps render metadata on objects stored
  before the metadata pipeline existed (idempotent, resumable — see
  **Backfilling render metadata** below).
- **Upload safety** (`stapel_cdn.validators`, `stapel_cdn.upload_handlers`):
  `validate_image_file` (extension allowlist → libvips decode check → decompression-bomb
  cap); `SpeedLimitUploadHandler` (5-min absolute timeout, 2 KB/s sliding-window minimum
  speed) — opt-in via Django `FILE_UPLOAD_HANDLERS`.
- **Render metadata** (`stapel_cdn.metadata`, `stapel_cdn.kinds`,
  `stapel_cdn.probes`): every attachment carries what a UI needs to draw it
  with no second round trip and no layout jump — aspect box, byte size, an
  inline placeholder, and duration for time-based media. Images get a 16px
  WebP blur-up produced in the **same** libvips pass that writes `16.webp`
  (the encoded buffer is reused, not re-read); video gets ffprobe
  dimensions/duration plus one extracted frame that feeds both
  `MEDIA_ROOT/video/<hash>/poster.webp` and the inline micro poster; voice
  messages get ffprobe duration plus a waveform strip rendered by ffmpeg's
  `showwavespic`; documents get mime + extension. Every inline preview is
  bounded by `STAPEL_CDN["MICRO_PREVIEW_MAX_BYTES"]` and every gap is named
  (`meta_status`/`meta_reason`). See **The render-metadata contract** below.
- **Comm surface**: provides functions `cdn.media_exists`, `cdn.describe`,
  `cdn.describe_many` (the render-metadata snapshot for one ref / a page of
  refs — see the contract table below; consumers keep the non-expiring facts
  with the ref and resolve URLs on every read; private URLs only for a named
  viewer who has access or with the caller's consent, or for every call where
  `PRIVATE_URL_AUDIENCE` is `"any"`, see *Who gets a signed link*), `cdn.ownership` (who holds each ref, and its visibility —
  the write-side check of a consumer) and `cdn.refs_sync`
  (`stapel_cdn.functions`, called via `stapel_core.comm.call` — no import of this package
  needed); subscribes to actions `user.deleted` / `user.deletion_initiated` / `user.deletion_cancelled` / `user.merged` (`stapel_cdn.actions`); Kafka consumer
  `manage.py consume_cdn_events` for `cdn.ref.sync` events (topic
  `stapel.cdn.ref-sync`, overridable via `STAPEL_TOPIC_CDN_REF_SYNC` in stapel-core).
- **GDPR** (`stapel_cdn.gdpr.CDNGDPRProvider`, section `media`): export / staged export /
  delete (referenced files too, except for `ERASURE_RETAINED_REFS` holders),
  registered in `CdnConfig.ready()`. A blob that cannot be unlinked raises
  `MediaErasureIncomplete` and keeps its row — returning normally is the
  receipt the gdpr orchestrator acts on, so it may only mean the bytes are
  gone.
- **Public API** (`stapel_cdn.__all__`, lazily exported, Django-free import):
  `cdn_settings`, `media_exists`, `refs_sync`, `validate_image_file`.

## The render-metadata contract

One snapshot, five ways to reach it: `cdn.describe` (one ref),
`cdn.describe_many` (a page of refs), **`POST /cdn/api/v1/describe/`** (a page
of refs, over HTTP, for callers that have no comm bus — i.e. browsers),
`render_meta` on the upload/read serializers, and
`stapel_cdn.metadata.build_render_metadata(obj)` in-process. They return the
**same object**, so an HTTP client and a service caller never build against two
shapes that drift. The two batch forms are literally one function
(`services.describe_refs`) behind two transports.

| Field | Type | Meaning |
|---|---|---|
| `ref` | `str` | `<prefix>/<hash>` — what resolves back to this object. |
| `kind` | `str \| null` | From the open registry (`STAPEL_CDN["MEDIA_KINDS"]`): `image`, `gif`, `video`, `audio`, `file`, or a host kind. `null` only if a host removed the builtin for that model. |
| `mime` | `str` | Stored `mime_type` when there is one, else guessed from the extension. |
| `ext` | `str` | Lowercase, dot-prefixed (`".pdf"`); `""` when unknown. |
| `bytes` | `int` | Size of the original. |
| `width` / `height` | `int \| null` | Pixels. `null` for audio and documents, and for video before ffprobe has run. |
| `aspect` | `float \| null` | `width / height`, rounded to 6dp so the same image always serializes to the same number. |
| `square` | `bool` | Within the 1px epsilon (images-and-cdn.md §3.3): the preview branches are equivalent. |
| `animated` | `bool` | Property of the kind — `true` for `gif`, `video`, `audio` and any host kind that says so. |
| `duration_ms` | `int \| null` | Measured. **Never 0 for "unknown"** — an unmeasured duration is `null` with a reason. |
| `preview_b64` | `str \| null` | `data:image/webp;base64,...` (`image/png` only on the named no-libvips downgrade), at most `MICRO_PREVIEW_MAX_BYTES` bytes. `null` when refused or not yet generated. |
| `preview_kind` | `"blur" \| "poster" \| "waveform" \| null` | What `preview_b64` depicts. `null` = this kind has no inline preview (documents). Declared by the kind, so it is known even while `preview_b64` is still `null`. |
| `poster_url` | `str \| null` | Video only, and only once the poster file exists (`Video.has_poster`) — never a URL derived from the hash alone. |
| `meta_status` | `"ok" \| "partial" \| "missing"` | Whether everything this kind promises is present. |
| `meta_reason` | `str \| null` | Named reason when not `ok` — `stapel_cdn.metadata.REASONS`. |
| `variants` | `list[{tier, branch, url, width, height}]` | Thumbnail tiers (`branch: null`, min-side), preview branches (`"w"`/`"h"`), plus the `"original"` entry. |

**What each media type carries** (the owner's list, and where it comes from):

| Kind | Guaranteed once `meta_status == "ok"` | Produced by |
|---|---|---|
| `image` | `width`, `height`, `aspect`, `bytes`, `preview_b64` (16px WebP blur-up) | one libvips pass — the micro tier's encoded buffer *is* the preview |
| `gif` | the same, plus `animated: true` | same pass; the kind is decided by extension |
| `video` | `width`, `height`, `aspect`, `bytes`, `duration_ms`, `preview_b64` (micro poster), `poster_url` | one `ffprobe` call + one `ffmpeg` frame extraction |
| `audio` (voice) | `duration_ms`, `preview_b64` (waveform strip), `bytes` | `ffprobe` + `ffmpeg showwavespic` |
| `file` | `mime`, `ext`, `bytes` (`preview_kind: null` — nothing is pending) | read off the row |

**Named reasons** (`meta_reason`): `not_generated`, `decoder_missing`,
`preview_over_budget`, `source_missing`, `encode_failed`, `ffprobe_missing`,
`ffmpeg_missing`, `probe_failed`, `render_failed`, `tool_timeout`. There is no
path that returns an unexplained null: if a consumer sees `duration_ms: null`,
this field says whether it is "still coming", "this deployment has no ffmpeg"
or "the blob is gone".

**The byte budget.** `MICRO_PREVIEW_MAX_BYTES` (default **4096 bytes**,
measured on the finished `data:` URI) is enforced by *downgrade-then-refuse* —
WebP quality ladder (85 → 60 → 40), then a smaller waveform strip, then no
preview at all with `preview_over_budget`. Never truncation: a truncated base64
string is a broken image in every consumer, a `null` with a reason is a
placeholder every consumer already draws. The ceiling is re-applied on **read**,
so lowering it stops shipping older, larger payloads immediately.
`cdn.describe_many` is capped at 50 refs per call, because batch size is
response size.

### `POST /cdn/api/v1/describe/` — the browser's describe

A comm Function is unreachable from a browser. Without this endpoint a client
saw `render_meta` only for something it had **just uploaded itself** (inline in
the upload response), or for whatever a consuming module chose to denormalize
into its own serializer — so a chat bubble holding somebody else's
`<prefix>/<hash>` had nothing to draw, and an attachment renderer was not
expressible on the front end at all.

```http
POST /cdn/api/v1/describe/
{"refs": ["avatar/<hash>", "video/<hash>", "product/<hash>"]}

200
{"items": {"avatar/<hash>": { …the table above… }, "video/<hash>": {…}},
 "missing": ["product/<hash>"]}
```

| Rule | Behaviour |
|---|---|
| Ceiling | **50 refs**, `metadata.DESCRIBE_MANY_LIMIT` — the same constant `cdn.describe_many` enforces, applied by the same function. |
| Duplicates | Collapse **before** the ceiling: fifty-one mentions of one attachment cost one slot. |
| Unknown ref | **Data, not an error** — in `missing`, with 200. A page with one deleted attachment still renders the other thirty-nine. |
| Malformed ref | Also `missing`, not a 400: one bad entry must not cost the caller the other forty-nine snapshots. |
| Over the ceiling | `400 error.400.too_many_refs`, `params: {count, max}` — page the batch. |
| Over the rate | `429 error.429.too_many_requests`, `params: {retry_after}`, plus a `Retry-After` header carrying the same number. Core's exception handler dresses it, the way it dresses every DRF refusal — the view does not convert it itself. |
| Guard | `STAPEL_CDN["DESCRIBE_PERMISSIONS"]`, read at request time; default `stapel_cdn.permissions.IsAuthenticatedOrService` — the seam `FileExistsView` uses. Pinning `permission_classes` on a subclass still wins. |
| Private / protected objects | URLs to their bytes go only to the caller holding the ref or a service caller (`stapel_cdn.access`, `PRIVATE_URL_AUDIENCE`). Anyone else gets the item with its metadata, `variants: []` (a watermarked image keeps its public marked renditions), `meta_reason: "not_authorized"` and `meta_status` never `ok`; of a private video `preview_b64` is `null` too. The batch is never refused for it. |
| Throttle | `STAPEL_CDN["DESCRIBE_THROTTLE"]` (60/min) and `DESCRIBE_ANON_THROTTLE` (10/min). Checked **before** the guard, so the anonymous rate brakes under every `DESCRIBE_PERMISSIONS`, not only an opened one. Batch size is response size, so the rate bounds bytes, not just queries. |

**What it discloses, and why the guard can be that wide.** Describe answers
for refs the caller did **not** upload — that is the case it exists for. A ref
is `<prefix>/<sha256>`, so naming one is already evidence the caller was given
it, and the snapshot is geometry, duration and a ≤4 KB inline preview: it
carries **no uploader identity, no filename, no `refs[]`**. Holding a ref is
not holding the right to a private object's bytes, though: a former member of
a conversation, or anyone a ref was ever shown to, still holds it. So for a
private or protected object the URLs go only to its owner or a service; a
front end draws someone else's private media through the service that decided
the reader may see it (stapel-chat's attachment link). That is the whole
difference from `FileExistsView`, which returns the entire row and therefore
stays scoped to `uploaded_by=request.user`. A deployment that will not accept
even that sets `DESCRIBE_PERMISSIONS` to `IsServiceRequest` and keeps describe
service-side; one with public media opens it to `AllowAny`, and
`DESCRIBE_ANON_THROTTLE` is then the only brake.

Both settings are resolved **per request**, so both are checked at boot rather
than discovered from an error rate: `checks.E005` for a permission path that
does not import or a rate DRF cannot parse (either would 500 every describe
call), `checks.W012` for an *empty* `DESCRIBE_PERMISSIONS` — DRF reads no
permission classes as "everyone passes", so a blank publishes the endpoint.
`AllowAny` says the same thing deliberately and is silent.

**Keep the facts, resolve the URLs.** Geometry, size, duration, the preview and
`meta_*` do not expire and may be stored with the ref. A URL to a private or
protected object is a signed link that expires (*Lifetimes* below), so it is
resolved again on every read.

### Media kinds — an open registry, not an enum

`STAPEL_CDN["MEDIA_KINDS"]`, merged over `stapel_cdn.kinds.BUILTIN_MEDIA_KINDS`
with the same semantics as every other Stapel registry (an entry replaces a
builtin, `None` removes it). A kind decides two things only: what
`preview_b64` holds, and whether the object moves. Adding stickers is a dict
literal, not a release:

```python
STAPEL_CDN = {
    "ASSET_TYPES": ("avatar", "sticker"),
    "MEDIA_KINDS": {
        "sticker": {"model": "image", "asset_types": ("sticker",),
                    "preview": "blur", "animated": True},
    },
}
```

Resolution is by model, narrowed by extension and (for images) `Image.type`;
most specific wins (`asset_types` +2, `extensions` +1), ties broken by name so
the answer never depends on dict ordering. A malformed entry is `checks.W009`,
not a 500 on somebody's attachment.

### Backfilling render metadata

```
manage.py cdn_backfill_media_meta [--kind image|video|audio] [--batch-size N]
                                  [--limit N] [--dry-run] [--retry-degraded]
```

Idempotent and resumable **by construction**: the candidate query is the resume
token — only rows still missing a preview are selected, paged by a primary-key
cursor. A crash halfway is resumed by re-running the same command; a second run
over a finished table writes nothing; `--limit` drains a large table in bounded
slices. A row that cannot be completed records its named reason and is counted
(with a per-reason tally in the output), never retried in a loop and never
reported as success. `--retry-degraded` re-attempts those rows — the normal
sequence after installing ffmpeg on a deployment that stored a month of voice
messages without it. Documents are not a population: their metadata is read off
the row.

## Extension points (fork-free)

### Settings — `STAPEL_CDN` namespace

`stapel_cdn.conf.cdn_settings` (a `stapel_core.conf.AppSettings`).
Resolution order per key: `settings.STAPEL_CDN` dict → flat Django setting of the same
name → environment variable → built-in default. Test-safe: caches invalidate on
`setting_changed`.

See `CONFIG.MD` for the complete registry (source/required/default per key). Highlights:

| Key | Default | What it customizes |
|---|---|---|
| `ASSET_TYPES` | `("avatar",)` | `Image.type` choices — **same `STAPEL_CDN` key the client-side `stapel_core.django.cdn.CdnImageField` reads** (cdn-modularity.md §2.1/§5, replacing the pre-0.8.0 `IMAGE_TYPES` key). Read through the callable `models.get_image_type_choices`, so adding types never produces a model/migration change. Accepts `(value, label)` pairs or plain strings. `TypedImageUploadView` and `RandomImageView` validate against it. Values must fit `max_length=10`. |
| `ENABLED_SUBMODULES` | `("images",)` | Which of `images`/`video`/`recordings` this deployment turns on. `images` needs no opt-in (its system check always runs); adding `"video"`/`"recordings"` is what activates `checks.check_submodule_binaries`'s ffmpeg probe for that submodule. |
| `MEDIA_KINDS` | `{}` | Open media-kind registry, merged over the builtins (`image`/`gif`/`video`/`audio`/`file`). Adds stickers or any later kind without a release; `None` removes a builtin. See **Media kinds** above. |
| `MICRO_PREVIEW_MAX_BYTES` | `4096` | Byte ceiling for ONE inline preview, measured on the finished `data:` URI. Downgrade-then-refuse, never truncation; applied on read as well as at ingest. |
| `DESCRIBE_PERMISSIONS` | `["stapel_cdn.permissions.IsAuthenticatedOrService"]` | **REPLACE** — guard of `POST /describe/`, dotted paths, ALL must pass. Default is the read-endpoint seam (signed in, guest sessions included, or an internal service call). Tighten to `IsServiceRequest` to keep describe service-side; open to `AllowAny` for public media. Read at request time, so a subclass pinning `permission_classes` still wins. |
| `DESCRIBE_THROTTLE` / `DESCRIBE_ANON_THROTTLE` | `"60/min"` / `"10/min"` | Rate of `POST /describe/` (DRF scope `cdn_describe`). Batch size is response size, so this bounds bytes, not just queries. Throttles run before the guard, so the anon rate brakes anonymous callers under the default `DESCRIBE_PERMISSIONS` too — and is the only brake left once the guard is opened. |
| `WAVEFORM_SIZES` / `WAVEFORM_COLOR` | `((240, 40), (120, 32))` / `"#3f7fbf"` | Waveform strip geometry ladder and ink colour for `ffmpeg showwavespic`. |
| `POSTER_FRAME_AT` / `POSTER_MAX_WIDTH` | `1.0` / `720` | Which second the video poster is lifted from, and the width of the derived `poster.webp`. |
| `MEDIA_TOOL_TIMEOUT` | `30.0` | Ceiling on any single ffprobe/ffmpeg call; a hung tool degrades with `tool_timeout` instead of pinning a worker. |
| `THUMBNAIL_SIZES` | `(16, 32, 64, 120)` | Thumbnail tiers: min-side resize, no branches, no watermark. 16 is the micro tier inlined as `preview_b64` by `cdn.describe`. |
| `PREVIEW_SIZES` | `(160, 240, 480, 560, 720, 1080)` | Preview tiers: two branches per tier (`{T}w.webp` / `{T}h.webp`), watermark-capable. |
| `THUMBNAILS_QUEUE` / `PREVIEWS_QUEUE` | `None` | Celery queue each variant-generation task is sent on. `None` sends **no** `queue` option, so the task lands on the app's own default queue and a vanilla single-queue worker drains it. Set them only in a fleet that shards queues per service. See *Background work* below. |
| `RETRY_UNPROCESSED_SCHEDULE` | `{"minute": "*/5"}` | Crontab kwargs for the `retry_unprocessed` safety net, consumed by `tasks.get_cdn_beat_schedule()`. |
| `UNCLAIMED_TTL_HOURS` | `48` | Hours an upload may stay claimed by nothing before `services.sweep_unclaimed` reaps it (bytes + row). The clock is `unreferenced_since` (stamped at upload, cleared by a claim, restamped when its uploader's own claim, the last one, is released) — never `created_at`; referenced media is never swept, nor is media last released by anybody else. A value that is no number of hours in `0 < h <= 8784000` is an Error (`checks.E028`) and the sweep refuses to run. |
| `SWEEP_UNCLAIMED_SCHEDULE` | `{"minute": "0"}` | Crontab kwargs for the unclaimed-media sweep, consumed by `tasks.get_cdn_beat_schedule()`. See *Background work* below. |
| `RELEASED_TTL_HOURS` | `192` (8 days) | Hours an object is kept after its uploader released it, before `collection.collect_released` deletes it. Longer than the week between two full `cdn_claims_sync` scans, so a claim lost in delivery is asserted again first. Not applied to files of an erased account. An unusable value: as above, nothing is deleted by age. |
| `COLLECT_RELEASED` | `True` | Whether released objects are deleted at all. `False`: neither job takes one, whatever its age, while `collect_released` still finishes erasures (keep it scheduled). A value that is neither yes nor no counts as off and is an Error (`checks.E028`). |
| `COLLECT_RELEASED_SCHEDULE` | `{"minute": "30"}` | Crontab kwargs for that collection, consumed by `tasks.get_cdn_collect_beat_schedule()`. |
| `ERASURE_RETAINED_REFS` | `()` | Holders (`"<service>/<entity_type>"`) that may keep a file after its uploader's erasure. See *Erasure of an account*. |
| `MAX_IMAGE_SIZE` | `20 * 1024 * 1024` (20 MiB) | Upload size cap, checked before hashing. |
| `ALLOWED_IMAGE_EXTENSIONS` | `.jpg .jpeg .png .gif .webp .avif .heic .heif` | Image extension allowlist in views, serializers and `validate_image_file`. The default is exactly what a stock `pip install stapel-cdn[images]` decodes (the pyvips[binary] wheel carries jpeg/png/gif/webp/libheif), so it never trips `E004` out of the box — `.bmp` was in it until 0.17.1 and libvips has no native BMP reader at all. Widening it (`.bmp` via ImageMagick, `.tif`, `.svg`, `.jxl`, `.jp2`) is exactly what `E004` probes. |
| `ALLOWED_VIDEO_EXTENSIONS` | `.mp4 .webm .mov .avi .mkv .3gp .m4v` | Video extension allowlist (`FileUploadSerializer`, `VideoUploadView`). A describe snapshot's `mime` comes from `metadata.VIDEO_MIME_TYPES` (`.3gp` `video/3gpp`, `.m4v` `video/mp4`), not from the host's `mime.types`; an extension added here outside that table falls back to `mimetypes`. |
| `ALLOWED_AUDIO_EXTENSIONS` | `.webm .ogg .opus .m4a .mp3 .wav .flac .aac` | Audio extension allowlist (`AudioUploadView`; passthrough storage always accepts these regardless of `ENABLED_SUBMODULES`). `.webm` leads because that is what a browser's `MediaRecorder` produces, and it is deliberately shared with `ALLOWED_VIDEO_EXTENSIONS` — the container is the same, the endpoint the caller chose decides which model the bytes become. Active since 0.21.0; reserved (and CFG006-silenced) before that, when the model had no intake. |
| `MAX_IMAGE_PIXELS` | `50_000_000` | Decompression-bomb cap: an upload above this many pixels is refused. Exact since 0.10 — Pillow used to only raise above *2x* the configured number. |
| `MAX_AUDIO_SIZE` | `50 * 1024 * 1024` (50 MiB) | Upload size cap for audio recordings, checked before the body is hashed (`AudioUploadView`). Over it: 413. |
| `WATERMARK` | `""` (**off**) | Watermark engine: dotted path to (or directly a) callable `(pyvips.Image) -> pyvips.Image` applied to preview variants. Empty disables watermarking. Built-in reference engine: `stapel_cdn.watermarks.text_watermark`. |
| `WATERMARK_TEXT` | `""` | Label rendered by the built-in `text_watermark` engine (bottom-right corner). Ignored by custom engines unless they read it. |
| `WATERMARKS` | `{}` (**off**) | Per-site logo watermarks, keyed by the site key an upload recorded (`Image.site_key`, the `stapel_core.sites` brand key): `{PATH, POSITION, SCALE, MAX_HEIGHT, MARGIN, OPACITY}`. Drawn on preview renditions only; the original is never touched. |
| `WATERMARK_DEFAULT_SITE` | `""` | Spec used for images with no recorded site. |
| `WATERMARK_MIN_SIDE` | `240` | Renditions with a shorter side below this stay clean. |
| `WATERMARK_ASSET_TYPES` | `()` | Types that get the per-site mark; empty = all. |
| `WATERMARK_KEEP_CLEAN` | `True` | Keep a clean copy of each watermarked rendition in the protected tree, for machine readers (`cdn.describe` `{"clean": true}` → signed `clean_url`). |
| `PROTECTED_MEDIA_PREFIX` | `"protected"` | Stored-but-not-public image bytes: a watermarked image's original and clean copies. The operator denies it on the public media route. |
| `SIGNED_MEDIA_TTL_SECONDS` | `900` | Lifetime of a signed link to a document, an archive or a protected image. |
| `SIGNED_VIDEO_TTL_SECONDS` | `3600` | Lifetime of a signed link to a video in the private tree and to its poster. |
| `SIGNED_AUDIO_TTL_SECONDS` | `None` | Lifetime of a signed link to a recording. `None`: 3600, or `SIGNED_MEDIA_TTL_SECONDS` where the host has set that, to whatever value. An empty value of any of the three is unset; `checks.W032` names an unusable one. |
| `SIGNED_URL_BASE` | `""` | Scheme and host put before every signed link, for a site on another origin than the API. `checks.W030`: unusable value, ignored; `checks.I031`: unset although `CORS_*` names another origin. |
| `SIGNED_MEDIA_ACCEL_PREFIX` | `""` | An nginx `internal` location over `MEDIA_ROOT`: the signed route checks the link, nginx sends the bytes. |
| `PRIVATE_URL_AUDIENCE` | `"owner"` | Who an HTTP path of this library hands a URL to a private or protected object: `"owner"` (the principal holding the ref, or a service caller), `"owner_and_staff"`, `"any"` (up to 0.30.0; `checks.W017`). Holds for the `viewer_id` of the comm Functions too; with `"any"` they answer every call with the URLs of a private object. See **Who gets a signed link**. |
| `PRIVATE_MEDIA_URLS` | `"signed"` | The URL handed out for an object under `PRIVATE_MEDIA_PREFIX` (documents, archives, voice notes). `"signed"`: a short-lived app-served link; `"public"`: `MEDIA_URL` + path, world-readable (`checks.W016`). See **Private and protected media on the public route**. |

### Media submodules — extras, opt-in, and system checks (tag `stapel_cdn`)

cdn-modularity.md §2.2/§3. `checks.check_submodule_binaries` runs at `manage.py check` /
boot-smoke time, not at first use:

| Submodule | Model | Binary/library | Opt-in via `ENABLED_SUBMODULES`? | System check |
|---|---|---|---|---|
| `images` | `Image` | `libvips` (system, apt `libvips-dev`) + `pyvips` (pip, extra `images`) | Yes — on by default | `stapel_cdn.images.E001` if `"images"` is enabled and `pyvips` isn't importable: libvips is the **only** image decoder the library has (Pillow left in 0.10), so nothing on the image path works without it. `stapel_cdn.images.E004` if libvips is present but this build cannot read a format `ALLOWED_IMAGE_EXTENSIONS` declares allowed — the setting advertising what the deployment cannot honour. |
| `recordings` | `Audio` | none for storage (always on); `ffmpeg`/`ffprobe` (system) for duration + waveform, and later for compression | Yes — gates the metadata/compression checks only, storage is unconditional | `stapel_cdn.recordings.E003` if `"recordings"` is enabled and `ffmpeg` is missing (a voice message then has neither duration nor waveform) |
| `video` | `Video` | `ffmpeg`/`ffprobe` (system) — VPS/prod-only, never the stapel-studio devcontainer | Yes | `stapel_cdn.video.E002` if `"video"` is enabled and `ffmpeg` is missing (no dimensions, no duration, no poster) |
| `files` | `File` | none — passthrough, no processing | N/A (no extra) | none |

### Storage / processing backends (dotted paths)

| Seam | Current state | Fork-free? |
|---|---|---|
| File storage | `stapel_cdn.storage.cdn_storage` — a module-level `OverwriteStorage(FileSystemStorage)` instance baked into `Image.original` / `File.original` `FileField(storage=...)` | **No dotted-path seam.** Not selectable via `STAPEL_CDN`; **S3 is not connected**: files are always written under `MEDIA_ROOT` on the local file system, whatever `STORAGES` says and with or without the `s3` extra (`checks.W029` warns when `STAPEL_CDN` itself names S3). Remote storage is an upstream contribution. |
| Per-site watermark | `STAPEL_CDN["WATERMARKS"]` + `Image.site_key` (stamped at upload by `watermarks.request_site_key`) | **Yes.** Config only; `watermarks.overlay_watermark` is reusable from a custom engine. With a mark configured, public describe/serving exposes only marked renditions; machine readers call `cdn.describe` with `{"clean": true}` and fetch the signed `clean_url`; the uploader downloads the original at `images/<type>/<hash>/original/`. |
| Watermark engine | `STAPEL_CDN["WATERMARK"]` — dotted path (via `import_strings`) or direct callable `(pyvips.Image) -> pyvips.Image`; off by default | **Yes.** The only dotted-path key in the namespace. Built-in reference: `stapel_cdn.watermarks.text_watermark` (renders `WATERMARK_TEXT`). |
| Image pipeline | `services.ImageProcessingService` classmethods (`process_image`, `generate_thumbnails_only`, `generate_previews_only`, `WEBP_QUALITY=85`, `JPEG_QUALITY=85`) | Subclassable, but call sites (`tasks.py`, `models.py` post_save signal, `admin.py`) import the class directly — a replacement class cannot be injected via settings. Behavior *is* conf-driven through `THUMBNAIL_SIZES`/`PREVIEW_SIZES` and `WATERMARK`. Anything else (quality, formats) is upstream. |
| Upload throttling | `upload_handlers.SpeedLimitUploadHandler` | Yes — plain Django upload handler; enable/replace via `FILE_UPLOAD_HANDLERS` in the host project. Its constants (`UPLOAD_MAX_TIME=300`, `UPLOAD_MIN_SPEED=2048`) are module-level, not conf keys. |

### Swappable models

None. No model in this package is swappable; the only swap honored is Django's
`AUTH_USER_MODEL` (all `uploaded_by` FKs). Changing `Image`/`Video`/`File`/`Audio` schema
is an upstream contribution. `Image.type` values, however, are extendable via
`ASSET_TYPES` (see above) without touching the model.

### Serializer seams

Every view in `stapel_cdn.views` mixes in `SerializerSeamMixin` — imported from
`stapel_core.django.api.views` since 0.16.0 (core 0.41.0 hoisted it into the
canon; this module carried a byte-identical local copy until then) — with two
class attributes
and two getters — swap serializers (or add per-request logic) by subclassing the view and
re-routing the URL in the host project, without copying view bodies:

```python
class MyImageUpload(ImageUploadView):
    response_serializer_class = MyImageUploadResponseSerializer  # or override
    # get_request_serializer_class() / get_response_serializer_class()
```

| View | `request_serializer_class` | `response_serializer_class` |
|---|---|---|
| `ImageUploadView` | `FileUploadSerializer` | `ImageUploadResponseSerializer` |
| `AvatarUploadView` | `FileUploadSerializer` | `ImageUploadResponseSerializer` |
| `TypedImageUploadView` | `FileUploadSerializer` | `ImageUploadResponseSerializer` |
| `VideoUploadView` | `FileUploadSerializer` | `VideoUploadResponseSerializer` |
| `AudioUploadView` | `AudioUploadSerializer` | `AudioUploadResponseSerializer` |
| `GenericFileUploadView` | `None` (raw `request.FILES`) | `FileUploadResponseSerializer` |
| `FileExistsView` | `FileExistsSerializer` (POST body) | `FileExistsResponseSerializer` |
| `RandomImageView` | `None` (GET only) | `ImageSerializer` |
| `RefSyncView` | `RefSyncRequestSerializer` | `RefSyncResponseSerializer` |

### Events & functions (comm surface)

| Name | Direction | Contract |
|---|---|---|
| `cdn.media_exists` | provides (function) | `call("cdn.media_exists", {"ref": "<type>/<hash>"})` → `{"exists": bool}`. Ref prefixes: any configured `STAPEL_CDN["ASSET_TYPES"]` value (default `avatar`), `video`, `file`, `audio`. |
| `cdn.describe` | provides (function) | `call("cdn.describe", {"ref": "<type>/<hash>"})` → the render-metadata snapshot (table above). `LookupError` (surfaced as `FunctionCallError`) for an unknown ref — a missing asset is the caller's placeholder case, not an empty snapshot. Optional: `viewer_id` (the account the answer is for), `allow_private_urls: true` (the caller has checked its own readers), `owner_id` (whose upload is meant when several people uploaded the bytes: the answer is as if nobody else had; when that account has no copy, or none any more, the answer is that of a call without `owner_id`; grants nothing; when `viewer_id` uploaded none of it either, the oldest copy answers, of a video without `allow_private_urls` a public one first, and its signed links carry `media-<id>.<ext>` if an owner is named or several people uploaded the bytes), `consumer` (a name for the log). Without `allow_private_urls` or a `viewer_id` that has access, a private object comes without URLs, with `meta_reason: "not_authorized"` (with them where `PRIVATE_URL_AUDIENCE` is `"any"`). `clean: true` needs `allow_private_urls`. |
| `cdn.describe_many` | provides (function) | `call("cdn.describe_many", {"refs": [...]})` → `{"items": {ref: snapshot}, "missing": [ref, ...]}`. One query per model for a whole page of attachments; an unknown ref is data, not an error. Max 50 refs per call. The options of `cdn.describe` except `clean`, for the whole page. `owners: {ref: account id}` says `owner_id` for single refs and goes before it; null names nobody. |
| `cdn.ownership` | provides (function) | `call("cdn.ownership", {"refs": [...], "owner_id": "<principal>"})` → `{"items": [{ref, exists, owner_id, owned, shared, visibility}]}`, one item per distinct ref in the order asked, one query per model, at most `functions.OWNERSHIP_LIMIT` (100) refs. `owned` — the principal holds a row for the ref (identical bytes uploaded by two principals are two rows, each owns the ref; `null` when no `owner_id` is given); `owner_id` — the uploader of the row that answers: the principal's own, else the oldest (`null` for the service-owned pool); `shared` — a public file without an uploader, which anybody may reference; `visibility` — `public` / `private` / `protected` (`null` for an unknown ref). Service-to-service: the write-side check a consumer runs before accepting a ref from a sender (see *Checking a ref before storing it*). |
| `cdn.refs_sync` | provides (function) | `call("cdn.refs_sync", {"service", "entity_type", "entity_id", "old_hashes", "new_hashes", "owner_id", "private"})` → `{"added", "removed", "errors"}`, and `withheld` with the refs of videos that are not shown after the call. Same logic as `RefSyncView` / `services.apply_ref_sync` / the `cdn.ref.sync` event. `owner_id` (optional) is the account in whose name the entity holds the files; see *Whose release deletes a file*. `private` (optional, true or false) says for videos what this claim means, before the lists of services. |
| `gdpr.erasure.requested` | subscribes (action) | Subject-scoped erasure — `account` \| `workspace` \| `file` \| `recording` (see **Erasure** below), confirmed with `gdpr.section.erased` carrying `{owner: "media", subject_type, subject_key, receipt_id, counts}` in the same transaction. Subscribed by `stapel_core.gdpr.register_gdpr_owner` from `apps.ready()` over `erasure.erase`. Schema: `schemas/consumes/gdpr.erasure.requested.json`. Idempotent. |
| `gdpr.owner.probe` | subscribes (action) | Answered with `gdpr.owner.alive {owner: "media", subject_types}` from the *same* subscriber that erases (same registration). Schema: `schemas/consumes/gdpr.owner.probe.json`. |
| `gdpr.section.erased` / `gdpr.owner.alive` | emits (action) | The receipt and the probe answer above. Schemas: `schemas/emits/`. |
| `user.deleted` | subscribes (action) | The pre-0.5.0 account path, routed through `erasure.erase("account", …)` by the same registration; when the payload carries a `correlation_id` it confirms with `gdpr.section.erased` — the owner protocol's payload, plus `user_id` for the account-only form (0.25.0; stapel-gdpr reads the section from `owner` or from the older `service`, so both orchestrators land it on the same part). Deprecated in stapel-gdpr 0.5.0, removed there in 0.6.0. Schema: `schemas/consumes/user.deleted.json`. Idempotent. |
| `user.deletion_initiated` | subscribes (action) | Explicit no-op: the grace period can be cancelled, so nothing is deleted at its start. Every upload of the account, referenced or not, keeps its row, files, owner and URLs until the erasure (see *Erasure of an account*); `sweep_unclaimed` and `collect_released` treat it as any other account's. Schema: `schemas/consumes/user.deletion_initiated.json`. |
| `user.merged` | subscribes (action) | The opposite instruction to `user.deleted`: a guest account was folded into an existing one, so `uploaded_by` is re-pointed on `Image`, `Video`, `File` and `Audio` — nothing is erased. Dedup is owner-scoped, so a guest object whose bytes the survivor already holds is folded into the survivor's row (refs unioned, duplicate row dropped, blob never unlinked). A survivor with no user row here yet raises `MergeTargetNotReady` so the outbox redelivers rather than marking the uploads delivered-and-lost. Schema: `schemas/consumes/user.merged.json`. Idempotent. |
| `user.deletion_cancelled` | subscribes (action) | Explicit no-op: the start of the grace period changed nothing here, so there is nothing to restore (answers `stapel_core.lifecycle.E001`). Schema: `schemas/consumes/user.deletion_cancelled.json`. |
| `cdn.ref.sync` | consumes (bus) | `manage.py consume_cdn_events` (Kafka topic `stapel.cdn.ref-sync`); on an in-process bus `apps.ready()` subscribes the same function (`intake.apply_ref_sync_event`) with core's `subscribe_in_process`, which survives `reset_bus()`/`clear()`; the producer-side helper `sync_cdn_refs()` lives in `stapel_core.django.cdn.ref_sync`, so other modules publish without importing this package. |

Registration happens in `CdnConfig.ready()`; transport (in-process vs bus) is chosen by
`STAPEL_COMM` in stapel-core — the same handlers serve monolith and microservices.

### Erasure

This module is the **`media`** data owner in stapel-gdpr's erasure protocol
(deletion-lifecycle §1.3/§2). `apps.ready()` calls
`stapel_core.gdpr.register_gdpr_owner("media", SUBJECT_TYPES,
erasure.erase)`, and core builds the protocol: one subscriber answers
`gdpr.erasure.requested` and `gdpr.owner.probe`, the receipt (with core's
deterministic `receipt_id`) rides the erasure's transaction, and the probe
is answered by the subscriber that erases. This module keeps what is its own
— `erasure.py` (`erase(subject_type, subject_key, workspace_id=None) ->
counts`), callable in-process too. Declare the owner exactly as it claims
itself (`stapel_cdn.erasure.OWNER` / `SUBJECT_TYPES`):

```python
STAPEL_GDPR = {"DATA_OWNERS": {"media": ["account", "workspace", "file", "recording"]}}
```

**How a subject is located.** This module holds no foreign keys to anything:
an object is named by its media ref `<prefix>/<hash>` (the string
`cdn.import_from_url` returns and `cdn.media_exists` takes), and the entities
using it are recorded on the row's `refs` list as
`<service>/<entity_type>/<entity_id>` — the format `cdn.refs_sync` /
`services.apply_ref_sync` write. **That list is the reverse index**, so an
entity subject needs nothing extra in the request: `subject_key` is the
entity id, `subject_type` is the entity type, and every service's reference
to it matches.

| Subject | `subject_key` | What is erased | Counts |
|---|---|---|---|
| `file` | a media ref, `<prefix>/<hash>` | **the bytes**, not a person's upload of them; an order for staff: every row over that content (identical bytes held by two principals are two rows over one blob) and the blob itself. References still attached are counted as `refs_stranded` and logged — the host is expected to have released its own first; leaving the bytes because a stale reference exists would be the wrong failure | `objects_removed`, `blobs_unlinked`, `renditions_removed`, `refs_stranded` |
| `recording` | the recording id | **the entity's reference**: dropped from every object carrying `*/recording/<id>`; an object left with no references at all is destroyed with its blob if the recording had claimed it in its uploader's name (a proven claim, see "Whose claim can delete a file"), else it stays; an object another entity still uses keeps serving | `refs_removed`, `objects_removed`, `blobs_unlinked`, `renditions_removed`, `objects_kept_referenced` |
| `workspace` | the workspace id | the same, for `*/workspace/<id>`. Media attached to *entities inside* the workspace is erased through those entities' own subjects — each owner library requests its own | same as `recording` |
| `account` | the user id | the policy of record (`CDNGDPRProvider.delete`): every upload of the user is destroyed (rows + bytes); what a claim that may be somebody else's still holds, and nobody else uploaded, stays without uploader, `PRIVATE_FIELDS` (`Image.source_metadata`: where the photo was taken) and file name, and is listed | `objects_removed`, `objects_anonymized`, `objects_retained`, `not_deleted` |

Rules the subscriber keeps:

- **Idempotent.** Delivery is at-least-once; a redelivery finds nothing left
  and receipts zeros. `receipt_id` is `media:<correlation_id>` — stable, so a
  redelivery does not invent a second erasure in the audit trail.
- **One transaction.** Erasure and receipt commit together (outbox canon).
- **Never certify what did not happen.** A blob that cannot be unlinked keeps
  its row and raises `MediaErasureIncomplete` (the row is the only record of
  where the file is); an unparseable or unknown media ref raises; a subject
  type this owner does not claim is ignored, because gdpr opens no part for
  it.
- **Co-location.** The probe is answered from this same module, which is what
  makes gdpr's `W006` evidence that the erasure path is *consumed* rather
  than that a container is deployed.

### Background work — queues, the beat entry, and `variants_status`

`tasks.py` sends two messages per upload (`generate_thumbnails`,
`generate_previews`). Through 0.14 both were pinned to literal queue names
(`thumbnails`, `previews`) inside the task decorator. That is the whole story of
a live incident: a deployment that shards work per service by setting
`CELERY_TASK_DEFAULT_QUEUE` ran **zero** consumers on those two names, and
because every `variant_<size>_url` is derived from `<type>/<hash>` rather than
from a file on disk, the upload still answered `201` with the full ladder — a
201 whose URLs 404 forever.

Celery is optional (the `celery` extra). Without it every job is a
`tasks.InlineTask`: `delay`/`apply_async` run it in the calling process, so an
upload is processed before the request returns and the queue settings below
have no effect; schedule `retry_unprocessed` and `sweep_unclaimed` from cron.

| Seam | What a host does |
|---|---|
| `STAPEL_CDN["THUMBNAILS_QUEUE"]` / `["PREVIEWS_QUEUE"]` | Leave unset for a single-queue worker (the tasks then carry no `queue` option at all). Set them to the names your workers consume (`-Q`) in a sharded fleet. Resolved per send, so `override_settings` works in tests. |
| `tasks.get_cdn_beat_schedule()` | `CELERY_BEAT_SCHEDULE = {**get_cdn_beat_schedule(), ...}` — schedules `retry_unprocessed` (re-queues images stuck at `is_processed=False`; cadence `RETRY_UNPROCESSED_SCHEDULE`) and `sweep_unclaimed` (reaps zero-ref media past `UNCLAIMED_TTL_HOURS`; cadence `SWEEP_UNCLAIMED_SCHEDULE`). Nothing schedules itself. **The sweep is an opt-in for hosts where every holder of media sends claims**; others schedule `get_cdn_collect_beat_schedule()` alone. |
| `checks.W008` (`stapel_cdn.tasks.W008`) | Warns when those settings name a queue that no Django-visible setting (`CELERY_TASK_QUEUES`, `CELERY_TASK_DEFAULT_QUEUE`, `CELERY_TASK_ROUTES`) mentions. It cannot read your compose file — proving a worker exists in the deploy is ADO-class and lives in stapel-tools (`stapel-adoption-lint`). |
| `checks.W013` (`stapel_cdn.tasks.W013`) | Warns when this process runs a `CELERY_BEAT_SCHEDULE` for other work and it carries neither a `stapel_cdn.tasks.sweep_unclaimed` nor a `collect_released` entry — unclaimed media then accumulates forever behind a TTL setting that says otherwise. Silent when no beat schedule exists at all (a host may sweep from cron via `manage.py cdn_sweep_unclaimed`). |
| `checks.W022` (`stapel_cdn.tasks.W022`) | Warns when `CELERY_BEAT_SCHEDULE` has entries but none for `stapel_cdn.tasks.retry_unprocessed`: an upload whose processing message was lost then never gets its variants. Silent with no schedule at all and with django-celery-beat, whose schedule it cannot read. |
| `tasks.generate_thumbnails` / `tasks.generate_previews` | **No-ops when their result exists**, because `retry_unprocessed` may duplicate messages that are still queued. To force a re-render run `manage.py regenerate_media`, use the admin action, or before sending them reset `is_processed` (previews) and drop the `branch: null` entries of `variants_meta` (thumbnails). Known limits: two workers holding duplicates at the same moment both render; a lost thumbnail message is not noticed by `retry_unprocessed` once previews succeeded; an admin regeneration queued while the same image is rendering can end as a no-op. |
| `tasks.get_cdn_collect_beat_schedule(limit=5000, time_budget=900)` | `CELERY_BEAT_SCHEDULE = {**get_cdn_collect_beat_schedule(), ...}` — schedules `collect_released` and nothing else. Do not add `get_cdn_beat_schedule()` for it: that also schedules `sweep_unclaimed`, which deletes every upload without a claim after 48 h, media older than claims included. For the retry alone take `get_cdn_beat_schedule()["cdn-retry-unprocessed-images"]`. |
| `collection.collect_released()` / `manage.py cdn_collect_released [--dry-run] [--limit N] [--time-budget S] [--json]` | Deletes objects that **their uploader released** more than `RELEASED_TTL_HOURS` ago: row, original, renditions. `owner_released_at` is set only when the last recorded reference goes and was the uploader's own, or the object is an import, which has no uploader, so an object nothing ever claimed, or that an ownerless claim holds or was the last to hold, is never touched, and the task is safe in a deployment older than claims. With `COLLECT_RELEASED` off, or a TTL that is an error, only erasures are worked on. Same deletion as the sweep, re-decided under the group lock, so two runs may overlap. A host that schedules the sweep does not need it (the sweep takes released objects too, after 48 h). |
| `checks.W023` (`stapel_cdn.tasks.W023`) | Warns when `CELERY_BEAT_SCHEDULE` has entries but neither `collect_released` nor `sweep_unclaimed`. It cannot see whether claims are in use; they are sent by other processes. |
| `manage.py cdn_audit_orphans [--apply --created-at-is-upload-time] [--limit N] [--time-budget S] [--claims-since DATETIME] [--json] [--delete-rowless --sole-database [--allow-majority]]` | What was released before 0.36, found from the old clock; dry run unless `--apply`. The clock is compared with `created_at`, so it misjudges rows whose `created_at` a host wrote itself; the flag says there are none. `undecided` counts unreferenced media nothing proves was ever claimed; the command never deletes those. Every run also counts, with their size, the files no row accounts for (`leftovers`): hash directories without a row (`rowless`) and unnamed files beside a row (`stray`), older than 24 h. `--delete-rowless` deletes the directories, `--apply` does not; stray files are named and never deleted. It means without a row in *this* database: never where another database uses the volume, a cloned one included (`--sole-database` is always required and states that there is none), nor on a database older than the files (refused when more than half of the directories have no row, without `--allow-majority`). |
| `storage_identity` / `manage.py cdn_probe_storage [--json] [--all-trees-mounted \| --adopt [--assert-serving-volume]]` | Whether this process sees the storage the files are served from: a marker file (`.stapel-cdn-storage`) against `StorageIdentity`, in each tree that may be a volume of its own: `MEDIA_ROOT` (public), the protected and the private prefix. An object is confirmed only against the trees its files are in (original, renditions, clean copies); a mount below them is not looked at. Every process that records references, erases or collects needs that volume; without it nothing is deleted and no erasure is confirmed (`gdpr.StorageNotVerified`, reason `storage_not_verified`), and `cdn_collect_released` in a process that has it finishes the work. Meanwhile stapel-gdpr shows `media:Timeout` over events (`gdpr.section.erased` has no field for a reason) and `media:StorageNotVerified` in process; the reason is in this command and in the ERROR this service logs per object. Exit status 1 when not verified or not writable, so without options it serves as a health check, safe in every container; prints `deletes_deferred` and `erasures_open`. The marker is written by itself where at least half of a sample of the files is, never inside a transaction. `--all-trees-mounted` states that all three trees are mounted in this process, and also marks a tree that holds files no row records and, once a video is stored under `PRIVATE_MEDIA_PREFIX`, an empty tree that a video would move to; for the upgrade, never for a health check; refused where none of the sampled files of a tree is here. States: `verified`, `empty` (no row has a file there; no deletion waits for it, but a video is not moved into it before it is marked, and the exit status is 0 all the same), `unpinned` (no marker, most files not here), `unadopted` (a marker this database did not write: another database's), `mismatch`, `unreadable`. `--adopt` is for files moved without the marker and for `unadopted`; `--assert-serving-volume` with it states that this is the serving volume and that missing files are lost; it prints how many of the sampled files are here. |
| `checks.E006` / `checks.W027` / `checks.W026` (`stapel_cdn.storage.*`) | `MEDIA_ROOT` is empty (E006, Error). It does not exist or is not a directory in this process (W027, Warning; an Error in the next minor version). This process does not see the served storage (W026, Warning, and an ERROR in the log): asked when `consume_cdn_events`, `consume_actions` or `serve_functions` starts and by `check --database default`; a celery worker logs it on `worker_ready`. The process keeps running. |
| `checks.W029` (`stapel_cdn.storage.W029`) | Warns when a key or value of `STAPEL_CDN` names S3: the library has no S3 storage and writes to `MEDIA_ROOT`. Silent about Django's `STORAGES` and an installed boto3. |
| `checks.W030` (`stapel_cdn.private.W030`) | Warns when `SIGNED_URL_BASE` is not an absolute http(s) address; it is ignored and signed links are relative. |
| `checks.W032` (`stapel_cdn.private.W032`) | Warns when a `SIGNED_*_TTL_SECONDS` is not a whole number of seconds above zero; signed links of that kind do not open. Recordings inherit an unusable `SIGNED_MEDIA_TTL_SECONDS` unless `SIGNED_AUDIO_TTL_SECONDS` is set: their links do not open either, though the message names only documents, archives and protected images. |
| `checks.I031` (`stapel_cdn.private.I031`) | Info: `CORS_*` names a site on another origin and `SIGNED_URL_BASE` is not set. Nothing to do where every client resolves the links against the API's address. |
| `services.sweep_unclaimed()` / `manage.py cdn_sweep_unclaimed [--dry-run [--as-of +49h] [--json]]` | The unclaimed-media reaper: deletes bytes + rows for media with `refs == []` whose `unreferenced_since` is older than `UNCLAIMED_TTL_HOURS`. Upload starts unclaimed (stamp set); `cdn.refs_sync` claiming it clears the stamp; detaching the last ref restamps it when that was the uploader's own or the file an import, so the TTL counts from *becoming* unreferenced; after any other release no clock runs and the file stays. Deletion is `erasure._destroy` — the same shared-blob-safe, fail-closed machinery erasure and the GDPR purge run — and it decides under a row lock on the sibling group (`ownership.lock_sibling_group`; on PostgreSQL it holds bytes without a row as well), which every upload create takes too (`ownership.create_media`), so an upload of the same bytes cannot land between the sweep's "nobody else holds it" and the unlink. |
| `Image.variants_status` / `variants_ready_at` | Read-only on `ImageSerializer`: `"pending"` until `generate_previews` succeeds, `"ready"` after. A consumer must gate on this before rendering a `variant_*_url`. `variants_status` is derived from `is_processed` (one fact, one owner); `variants_ready_at` is the stamped moment, null while pending. |

### Signals

| Signal | Sender / payload | When |
|---|---|---|
| `stapel_core.signals.media_processed` | `sender=Image` class, `instance=<Image>` | Sent by `ImageProcessingService.process_image()` after all variants are generated. In-process extension point for the host project (cache warm-up, denormalization). Caveat: the Celery split path (`generate_thumbnails` + `generate_previews` tasks) does **not** currently emit it — only the combined `process_image()` path (e.g. admin reprocess) does. |
| Django `post_save` on `Image` / `Video` | internal receivers in `models.py` | Enqueue `process_image_async` / run `VideoProcessingService.process_video`. Internal wiring, not a public hook — attach your own `post_save` receivers rather than replacing these. |

Error keys: `errors.py` registers `error.400.*` / `error.413.*` / `error.404.*` keys via
`stapel_core` `register_service_errors`; `CdnErrorKeysView.get_service_errors()` is an
overridable listing seam.

## Whose claim can delete a file

A ref names bytes that several people may have uploaded, each with a row of their own
whatever `DEDUP_SCOPE` says; the stored bytes go with the last of the rows. A claim
(`cdn.refs_sync`, `services.apply_ref_sync`, `POST /refs/sync/`, the `cdn.ref.sync`
event) is one of two kinds (`claims`):

| Claim | Recorded on | While it lasts | When it goes last |
|---|---|---|---|
| **proven**: `owner_id` names an account that uploaded these bytes | that account's row | keeps that row | `unreferenced_since`, `released_at` and `owner_released_at` are set; `collect_released` deletes the row after `RELEASED_TTL_HOURS`, `sweep_unclaimed`, where it runs, after `UNCLAIMED_TTL_HOURS`. The erasure of the claiming entity deletes it at once |
| **ownerless**: no `owner_id`, or one who uploaded none of it | every row over the bytes, and any uploaded later | keeps them all | all three stamps are empty: no job deletes the rows, and the erasure of the entity does not either |

An ownerless claim says nothing about whose file it is, so it only holds. Libraries of
one host may differ in what they declare: a file is held while any of them holds it.
What it declared is remembered in `declared_claims` (true, or false for another account);
no id is stored there. A claim that is there already becomes proven by sending it again
with `owner_id` and no `old_hashes`. A release that names another owner than the uploader
is not the uploader's.

The erasure of the uploader's account deletes the row in every case, see below.

**A file that a service imported has no uploader** (`cdn.import_from_url`,
`service_imports`), so no claim on it is proven. It goes by its last claim: when that is
released, by whomever, all three stamps are set and `collect_released` deletes the row
after `RELEASED_TTL_HOURS`. An upload of the same bytes is a row of its own and is not
touched. Nothing records whom an image was imported for (a provider's avatar: the person who
signed in), so their erasure here leaves it and does not list it: a holder releases its claims
when it erases the person, and the file goes after that.

**A user row deleted directly** (admin, `user.delete()`), not by an erasure: the files stay,
without an uploader and without the name a client gave them. Of images, files and recordings
the database keeps one row without an uploader per content: the deletion of a second uploader of
the same bytes raises `IntegrityError`; an erasure does not. A claim that was proven before
stays proven, so its release still starts the clock. Of the others nobody can say any more
whose they were to delete; `cdn_audit_claims --unowned` lists them, and an erasure of the
subject `file` deletes one. If a service imports the same bytes later, the file is an import
from there on and goes by its last claim.

**No claim made through stapel-core up to 0.109.5 declares an owner**
(`sync_cdn_refs`, `CdnRefField`), so on such a host neither job deletes released uploads;
storage grows by them. A file is collected again when the claims on it declare its uploader;
one that does not keeps it.

`manage.py cdn_audit_claims [--owner KIND=WHERE] [--unowned] [--json]` counts, per holder, claims whose
owner uploaded the file, whose owner did not, on a shared file, and those of unknown
owner; `--owner listings/listing=listings.Listing.owner` says where the owner of an
entity is written. Its last line has what stays for want of a declared owner, in files
and bytes: `held_*` under an ownerless claim now, `kept_*` with no claim any more, and
`unowned_files`, those without an uploader that are no import. It reads
only. `manage.py cdn_repair_released [--forget-names] [--apply] [--json]` takes the release
stamp off files that nothing shows to have been released by their uploader (all stamps
written before 0.37.0, except on imports), and with `--forget-names` gives the unowned files
a name of our own; without `--apply` it only counts.

## Checking a ref before storing it

A module that takes a media ref from a request asks whose it is first, over comm:

```python
call("cdn.ownership", {"refs": new_refs, "owner_id": str(request.user.pk)})
```

Store a ref only when its item says `owned: true`, or `shared: true` (a public file without
an uploader). Refuse all others with one answer, and refuse when there was no complete
answer. Refs the entity has stored already, read from the database, pass without a
question. Ask for the account that acts; a service that acts for a user asks for the user.
Only then declare that account as the `owner_id` of the claim.

## Erasure of an account

`gdpr.erasure.requested` for an account (or `CDNGDPRProvider.delete` in process):

| The upload | What happens | When |
|---|---|---|
| nothing references it, or only claims made in the account's own name | row, original and renditions deleted | at once; over comm after the commit of core's handler |
| somebody else uploaded the same bytes | this row and its own file are deleted; ownerless claims are on the other rows too, and go on holding the bytes there | as the first |
| held by an ownerless claim, or by a holder in `ERASURE_RETAINED_REFS`, and uploaded by nobody else | stays for them. `uploaded_by`, `PRIVATE_FIELDS`, `Image.processing_log` and the file name are gone from the row, the stored file is renamed to `media-<row id>.<ext>`, an `ErasedUpload` mark is written; the receipt lists it | as the first |
| ... and its last claim goes | row, original and renditions deleted; no grace period, no schedule | after the commit of that release |

**What is left of the account** in the third case, and under whose name: the content, its
renditions, hash, size, dimensions, type and upload time, on a row without an uploader; the
claims of its holders; and the mark, a keyed digest that nobody can turn into the account
without its id and the salt. The row answers `shared: false`, so nobody can adopt the file
by its ref, and a private one yields a URL only to a call with `allow_private_urls` (or
to whom `PRIVATE_URL_AUDIENCE` admits besides the owner). cdn
does not look into the content: a photo still shows whom it shows. The receipt of the
erasure says so instead of counting the file as done:

```json
"counts": {"objects_removed": 4, "objects_anonymized": 1, "objects_retained": 1,
           "not_deleted": [{"ref": "file/<hash>", "reason": "claim_without_proven_owner",
                            "holders": ["listings/listing"]}]}
```

`reason` is `claim_without_proven_owner` or `retained_holder`; at most 50 are listed,
`objects_retained` counts all. Such a claim may turn out to be the erased person's own: when
their listing is erased by its library and the claim released, the file goes.

**What a holder of such a file goes on showing**: the ref is the hash, so it resolves;
`cdn.describe` and `cdn.describe_many` answer as before, with a working link; rendition and
poster URLs are the same. Only links to the *original* made earlier answer 404, because it
was renamed: a public URL of a picture or a video, and a signed one before its time. Keep
refs and describe them when a page is rendered. The renaming copies the file, moves the row
over and only then deletes the old name, so the row points at a whole file at every step,
also on a storage that cannot rename. The old name is in `old_name` until it is deleted:
the next `collect_released` finishes what was put off, whether or not anybody waits for a
receipt, a deletion of the row takes the old file along, and the erasure stays open until
then.

**What a holder sees whose file went** (a claim made in the erased account's name): the ref
it stored resolves to nothing. `cdn.describe_many` lists it in `missing`, `cdn.describe`
raises `LookupError`, a URL stored earlier answers 404, and a page shows a placeholder or a
broken picture. A later release is answered with the ref in `errors`. One WARNING per file
names the kind of the holder.

**No file is deleted inside a caller's transaction**: a rollback would bring the row
back without it. `erasure._destroy` commits `deleting_since` first and deletes files
and row in a second transaction; when there is a caller's transaction, it puts itself
off to that one's commit. A row with `deleting_since` may be without files: claims,
dedup and merges avoid it, and the next collection, sweep or erasure finishes it.
**A query of your own that picks a row to reuse has to exclude it.**

A row with `uncollectable_since` absorbed bytes that nothing ever claimed
(`collection.keep`); a release starts no clock on it, and only the erasure of its owner
(or of the `file` ref) deletes it. Code of yours that takes references off a row calls
`claims.drop(row, keys)` on each locked row that has them, which does the rest.
Core's comm handler is such a caller, so `erase` returns `None` there and
`marks.note_open_request`, the next subscriber of the same event, sends the receipt.

**The `media` part is done when nothing of the account is left**, asked of the database
after the deletions: no marked object but those that stay for others and name nobody, no
upload that landed meanwhile. Until then there is no
`gdpr.section.erased` receipt; the request is kept in `PendingErasure` and receipted
when the last marked object goes. In process, `delete` raises `MediaStillReferenced`
or `MediaErasureIncomplete` (a file could not be deleted); the orchestrator records the
class name and retries, and the marks already written stay. No holder has to release
anything first. Erasures that 0.36.2 or earlier left open because of a holder are
finished by the next `collect_released`, or when the request is repeated.

A `recording` or `workspace` subject takes the references of that entity away and deletes
what the entity had claimed in its uploader's name and nothing else references. Other
files stay and `cdn_audit_claims` counts them.

Marks and open requests name the subject by HMAC-SHA256 under a random salt stored in
the database (`ErasureSalt`), so rotating `SECRET_KEY` loses none. A lost salt is not
replaced while marks or requests exist: `marks.ErasureSaltMissing`. An open
`PendingErasure` also holds the raw key, which the receipt has to repeat.

A holder that rightly keeps a file after its uploader is gone, also one it claimed in
that person's name (the logo of a workspace), goes in
`STAPEL_CDN["ERASURE_RETAINED_REFS"]`: its files stay as in the third case.

`collect_released` also retries marked objects whose deletion failed.

## Proving a holder's media survives the sweep

Every module that stores a CDN ref claims it with `CdnRefField` /
`CdnRefListField` (stapel-core 0.105.0, `cdn_claim`). The CDN reaps every
upload nobody claimed after `UNCLAIMED_TTL_HOURS`, so a claim that never
reaches it destroys users' media two days after upload. This module ships the
proof, per module and per fleet.

**`stapel_cdn.testing.sweep_survival`** runs the real sweep at `now + TTL + 1h`
and asserts the outcome:

```python
from stapel_cdn.testing import sweep_survival

def test_post_media_survives_sweep(client, user):
    with sweep_survival() as media:
        ref = media.upload_image(user, kind="post")   # the real typed-upload view
        post_id = create_post_over_http(client, images=[ref], cover=ref)
        media.assert_survives(ref)                    # row and bytes still there
        delete_post_over_http(client, post_id)
        media.assert_reaped(ref)                      # released; reaped if the claim declared the uploader
```

- Write through the module's own public path (HTTP, or the service function
  its clients call), never `Model.objects.create`.
- Claims travel on the in-process bus; commit hooks a test transaction holds
  back are run before each sweep.
- Each sweep uploads an unattached control first and raises `SweepSawNothing`
  unless that control was reaped: a sweep that saw no candidates proves
  nothing.
- `assert_reaped` fails unless the release reached the CDN. The file must then be gone
  if the claim had declared its uploader, and still be there if not (see *Whose release
  deletes a file*).
- `assert_survives` records the claim models whose key (`service/entity_type`)
  the surviving row carries. A ref nobody claimed fails with `no claim reached
  the CDN`.
- **Session finalizer** (`stapel_cdn.pytest_plugin`, registered as a `pytest11`
  entry point, so installing this package is enough): when a session used the
  harness, every claim model whose module lives under the pytest root must
  have been proven, otherwise the run exits red and names the models. Ini
  option `cdn_claim_proof` (or env `STAPEL_CDN_CLAIM_PROOF`): `auto`
  (default; enforced once the harness is used), `require` (a holder library
  with no proof at all fails: set it in its `pyproject.toml`), `off`. Failed,
  `-k`/`-m`-filtered, deselected and file/`::node` runs are never judged. The
  same check is callable: `assert_every_claim_proven()`.

**The fleet probe** (the operator's proof after an upgrade, and the seam test's
assertion):

```
manage.py cdn_sweep_unclaimed --dry-run --as-of +49h --json
```

lists in `candidates` every ROW the sweep would reap with the clock moved
49 hours ahead (`+<n>m|h|d` or an ISO-8601 instant); nothing is deleted. Each
candidate is `{ref, row_id, claimed_sibling, blob_would_unlink}`: a younger
owner-duplicate of a claimed ref is a candidate with `claimed_sibling: true`
and `blob_would_unlink: false` (the claimed row keeps the bytes), so it is not
"a claimed ref about to be reaped". `candidate_count` counts rows,
`unique_refs` distinct refs, `blobs_to_unlink` distinct blobs the sweep would
remove. A ref a holder stores must have no candidate with
`claimed_sibling: false`; a control upload must be present. (0.33.1: `candidates`
was a list of bare ref strings.) `--as-of`
is accepted **only with `--dry-run`**: a destructive sweep on a moved clock is
not a tool anyone should have (exit non-zero otherwise).

**Upgrade order in a fleet** (when adopting claims in holder libraries):

1. Stop the collector: remove the sweep beat entry, or set
   `STAPEL_CDN["UNCLAIMED_TTL_HOURS"]` far above the age of the oldest
   at-risk upload. Media younger than 48 h held by a non-claiming module is
   savable only until the next sweep.
2. Deploy the holder services on the fixed libraries; their bootstrap runs
   `cdn_claims_sync` and `cdn_claims_audit`.
3. Verify: `cdn_claims_sync --json` reports `added: 0` on a second run, and
   the probe above lists no ref a holder holds.
4. Restore the sweep configuration.

**Own columns are exempt from the data audit.** `Image.variants_meta` (the
CDN's derived variant URLs) and every media model's `refs` (the holders' claim
keys) declare `CDN_EXEMPT_FIELDS`, so `cdn_claims_audit` does not report the
CDN's own bookkeeping as refs held outside a claim.

## Admin categories (`stapel_core.access`)

`Image`, `Video`, `File`, `Audio` are left **undecorated** — implicit `@access.standard`
(business). All four are staff-facing moderation tables (the admin exposes preview
thumbnails, orphan filters, variant regeneration actions), not machinery nobody is
meant to open, so `@access.ops` does not apply; `file_hash` is a content-addressing
SHA-256 digest, not a credential, and no model in this package carries a signing key,
upload token, or other secret field, so `@access.secret` does not apply either. The
SSRF-hardened `cdn.import_from_url` fetcher (`fetch.py`) is stateless — it persists no
job/log/audit row of its own (it writes a normal `Image` on success) — so there is no
additional ops-shaped model to classify. Net result of the AS-5 sweep for this package:
zero decorators added.

## Anti-patterns

- **Forking to add an image type or variant size.** Both are settings
  (`STAPEL_CDN["ASSET_TYPES"]`, `STAPEL_CDN["THUMBNAIL_SIZES"]`/`["PREVIEW_SIZES"]`); `Image.type` choices are
  a callable, so no migration is generated. Keep custom type values ≤ 10 chars
  (`max_length=10` on the column). `ASSET_TYPES` is the same key/namespace the
  client-side `stapel_core.django.cdn.CdnImageField` reads — set it once.
- **Assuming a broad `except Exception` around pyvips is harmless.** It isn't — a
  swallowed pyvips failure used to silently produce 1x1 "dimensions" for every image in
  the deployment (cdn-modularity.md §0.3). `Image.save()` now distinguishes "pyvips not
  installed" from "file unreadable" and logs an `ERROR` either way; `checks.
  check_submodule_binaries` (`stapel_cdn.images.E001`/`E004`) catches the missing-decoder case
  at boot-smoke time. Don't reintroduce a bare `except: pass` around media processing.
- **Importing `stapel_cdn` from another Stapel module.** Cross-module calls go through
  `stapel_core.comm.call("cdn.media_exists", ...)` / `call("cdn.refs_sync", ...)` or the
  bus (`sync_cdn_refs` in stapel-core). Modules never import each other.
- **Serving `Image.source_metadata`** (a serializer seam field, a describe key, a host
  endpoint that dumps the row). It holds where the photo was taken; the admin
  (permission-gated, audited) and the subject's GDPR export are its only readers.
  Parsing EXIF/XMP in the web process is the same mistake from the other side: the
  bytes are attacker-written, which is why the sanitiser child reads them.
- **Mutating `refs` JSONField directly.** Ref bookkeeping is transactional
  (`select_for_update` in `services.apply_ref_sync`); go through `cdn.refs_sync`,
  `RefSyncView`, or the `cdn.ref.sync` bus event. Direct writes race with concurrent syncs
  and break GDPR ref-counted deletion.
- **Processing images synchronously in the request path.** The `post_save` signal is
  async-only by design — a sync fallback would run the full pyvips pipeline inside the
  upload request whenever the broker is down (trivial CPU DoS). Stuck images are
  re-queued by the `retry_unprocessed` periodic task.
- **Copying a view body to change its serialization.** Subclass the view and swap
  `request_serializer_class` / `response_serializer_class` (or the getters), then point
  your URLconf at the subclass.
- **Expecting image variants to be FileFields.** Image variants are derived files at
  `MEDIA_ROOT/<type>/<hash>/{tier}.webp` (thumbnails) and `{tier}w/h.webp` (preview
  branches), addressed by URL convention (`Image.variant_urls`, `get_variant_url`)
  with per-variant geometry in `Image.variants_meta`. Don't write to those paths
  yourself and don't assume a DB row per variant (only `Video` has variant
  FileFields).
- **Adding a media type by widening an enum.** `MEDIA_KINDS` is a
  merge-over-builtins registry: stickers, and whatever comes after them, are a
  dict literal in the host's settings. Do not add a `TextChoices` of kinds, and
  do not branch on `Image.type` string literals in a consumer — read `kind` off
  the snapshot.
- **Inlining an unbounded preview.** `preview_b64` is page weight multiplied by
  the number of attachments on a screen. Encode through
  `metadata.encode_preview`, which enforces `MICRO_PREVIEW_MAX_BYTES` by
  downgrading and then refusing. Never truncate a data URI, and never widen the
  budget to fit a bigger image — a bigger image belongs behind a URL.
- **Reporting an unmeasured fact as a measured one.** A duration nobody could
  measure is `null` with a `meta_reason`, never `0`; a video the pass could not
  probe is not `is_processed`; a poster URL is only emitted once
  `Video.has_poster` says the file exists. Every one of those was, or would be,
  the same defect as a 201 whose variant URLs 404 forever.
- **Non-idempotent action handlers.** Anything subscribed via `on_action` must tolerate
  redelivery (outbox retries, at-least-once broker semantics).
- **Reading flat `CDN_*` settings.** The legacy flat aliases are gone; code reads
  `cdn_settings.<KEY>` so the namespace dict, env vars and test overrides all work.
- **Expecting a public "read media by ref" HTTP endpoint.** `file/exists/`
  filters `uploaded_by=request.user` unconditionally (`views.FileExistsView.
  _exists_response`) — it answers "does *my* upload have these bytes?" for
  dedup-checking, not "describe this ref" for an arbitrary owner, and
  `refs/sync/` is `IsServiceRequest`, unreachable from a browser. This is
  deliberate, not a missing route: a consumer that needs another principal's
  media metadata resolves it **server-side**, at write time, via the comm
  functions (`cdn.describe` / `cdn.media_exists`) and denormalizes what it
  needs (`variants_meta`, `prefix`, dimensions) into its own API response —
  the same pattern `RefSyncView` already uses for reference bookkeeping. The
  original bytes/variants are still fetched directly off the public media
  route by URL (`Image.variant_urls` / `get_variant_url`); a private or
  protected object's URL is a signed link instead (see **Private and
  protected media on the public route**). Do not invent a `GET /media/<ref>/` metadata endpoint or widen
  `file/exists/`'s scope to work around this — route the resolution through
  the owning service's own API instead.

## Private and protected media on the public route

Two trees under `MEDIA_ROOT` hold bytes that must not be world-readable:
`PRIVATE_MEDIA_PREFIX` (default `private/`: every `File` and `Audio` original —
documents, archives, voice notes — and the videos no claim shows) and `PROTECTED_MEDIA_PREFIX` (default
`protected/`: a watermarked image's original and clean copies).

**What the library guarantees.** It never hands out a public URL for an object
in either tree. `storage.OverwriteStorage.url()` asks
`protected.stored_url()`, so every `<field>.url` — upload responses,
`cdn.describe` / `POST /describe/` snapshots, admin — is a signed link
(`<cdn urls>/v1/media/signed/<token>/`, valid for the lifetime of its kind,
served by `SignedMediaView` with `Cache-Control: private, no-store`). The token
names one path and resolves only inside the two trees. The Content-Type is
`protected.served_content_type()`: the extension's type, except in the private
`audio/` tree, where `metadata.AUDIO_MIME_TYPES` answers (`.webm` is
`audio/webm`, not `video/webm`; `.m4a` is `audio/mp4`). The uploader's
Content-Type header is never what is served. A generic file (the private
`file/` tree) is served with `Content-Disposition: attachment` and the
uploader's `File.original_filename` (`protected.download_name`; RFC 6266, a
non-ASCII name as `filename*=utf-8''<percent-encoded>`), so a link to it
saves under its name even across origins, where a browser ignores
`<a download>`. Images, video and voice notes are served `inline` with the
stored name, so they keep rendering in place. With
`PRIVATE_MEDIA_URLS = "public"` the deployment's web server serves the file
and sets the header itself (nginx: `add_header Content-Disposition
"attachment";` on the private `file/` location; the browser then takes the
stored name from the URL). S3 is not connected (the `s3` extra does nothing),
so there is no presigned-URL form to cover; one would pass the same value as
`ResponseContentDisposition`. Protected names are
always signed; private names unless `PRIVATE_MEDIA_URLS = "public"`
(`checks.W016` warns, and also warns when `PRIVATE_MEDIA_PREFIX` is empty).

**Videos.** A new video is stored under `<PRIVATE_MEDIA_PREFIX>video/<hash>/`
(`VIDEO_BEFORE_CLAIM`), and the claims on it decide where it is (`video_place`). The claim of a
service in `PRIVATE_CLAIM_SERVICES` keeps it there, `moderation` leaves it where it is, any other
claim moves it to `video/<hash>/` for as long as it lasts. `private` in `cdn.refs_sync` goes before
the lists. A person's row is published by that person's own claim (`owner_id`) alone. Any other
public claim is shown from a copy, a row that cdn makes and marks (`public_copy_since`):
`video/<hash>/media-<id>.<ext>`, on local storage a hard link (a file of its own where the
default storage is on another volume or gives other permissions). The copy is public while a public
claim is on it, whatever happens to the uploads, and is deleted with its last claim; `withheld`
names a ref that is not shown after this call, and `retry_unprocessed` tries again for seven days,
after that only the next claim does; until then the video stays where it is, in both directions.
When the video has had a private claim, one INFO line names the claim the copy was made for.
Any other row without an uploader (a host stored the file itself, or its user row was deleted) is
not moved, renamed or deleted by claims: its address stays. A public one serves the public claims
on it, as it is stored; beside a private one a copy is made. `cdn.ownership` never calls a video
`shared` because of a copy.
When another original is saved (`save()`, the admin) into the row of a video that 0.38.0 stored
for an uploader, it is cleaned like a new one before it is public; a copy made earlier shows the
old video until its last claim is released. In the row of a video stored before 0.38.0, or of a
public one without an uploader, the new file is public at once and as it is.
`QuerySet.update()` is not seen.
Where ffmpeg is there, a file stored with its metadata is cleaned before it is shown, in the call
that makes the claim; the uploader's own file is not touched by the claim of another. While that
does not work the ref is in `withheld`, also inside a transaction of the caller, whose commit it
waits for. The erasure of an account does not wait for it, and its receipt lists the copy under
`not_deleted` when nobody else uploaded the video. `cdn_audit_claims` counts copies among the
`unowned_files`.
Known limit: whoever knows a ref can have a cleaned, nameless copy made through a library that does
not prove the uploader. `VIDEO_PUBLISH_UNPROVEN = "withhold"`, or libraries that name the uploader
in `owner_id`, close it: with that value a video that has had a private claim gets no copy, and the
claim gets its ref back in `withheld`. It also hides a video that is shown: after a forward into
a chat, the next claim the listing sends (a save, for example) takes the copy off the public tree.
The move runs after the commit of the claim, `retry_unprocessed` finishes
one that was stopped, and a link signed before it works until it expires. So inside a transaction
of the caller `withheld` does not name a claimed video that is still to be moved.
A move is made only where the markers (`storage_identity`) of both storages are seen, and the old
file goes only after the new one is read back; what is held is in the log (`the move of video`).
Videos stored before 0.38.0 stay where they are, whatever claims them.
The stored file is the first picture and sound track of the upload in a new container
(`video_clean`): no tags, chapters, other tracks or H.264 SEI; rotation, colour and packets are the
same. What lies inside the packets of other codecs stays: SEI of H.265, and the EXIF of each
picture of a Motion JPEG video. The container is the one the extension names: a codec it cannot
hold, of the picture or of the sound (H.264 in `.webm`, VP8 in `.mp4`; the list is in the
CHANGELOG, 0.38.0), answers 400. A process killed while it cleans leaves
`cdn-video-*/` with the upload as it came in `FILE_UPLOAD_TEMP_DIR` (or `TMPDIR`); nothing of cdn
removes it, so have the host clear that directory. Without ffmpeg it is stored as it came (`metadata_removed: false`,
`checks.W033`).
While processes of 0.37.1 run beside this release, let no account erasure run: they delete the
upload and receipt it without naming the copy. They also answer `cdn.describe` for a private
upload without links where this release gives those of the copy, do not open the signed links
with `media-<id>.<ext>`, take a public claim that is shown only by the next `retry_unprocessed`,
and store a video as it came, in the public tree.
On 0.37.1 a video that this release stored and that was claimed without `owner_id` has no link,
also after a new claim there; it is shown again on 0.38.0.
To go back to 0.37.1 keep migration `0020` applied: 0.37.1 runs on it, and its
columns say which videos the claims decide about and which rows are copies.
A video whose original lies under
`<PRIVATE_MEDIA_PREFIX>video/<hash>/` is private like a document: original, poster (beside the
original) and variants have signed links. Where a video is, its original's stored name says.
`storage.VideoStorage` keeps a public video in Django's default storage and a private one in
`cdn_storage`.

**What the deployment must do.** The web server that serves `MEDIA_ROOT` at
`MEDIA_URL` must deny both prefixes — the library cannot see that
configuration. The reference block (what the stapel-tools scaffold
generates; adjust the `/media/` part to your `MEDIA_URL`):

```nginx
# Before the general /media/ location: regex locations win over prefixes.
# ~* and not ~: a file system that ignores case (macOS, Windows, some network
# mounts) also has the file under /media/PRIVATE/.
location ~* ^/media/(protected|private)/ {
    return 404;
}
location /media/ {
    alias /media/;
}
```

With a per-project slug in `MEDIA_URL` (`/media/<slug>/`), the pattern is
`^/media/[^/]+/(protected|private)/`. An object store serving the same tree
needs the equivalent deny in its bucket policy. Prove it from the outside, on
the host or from CI:

```bash
manage.py cdn_probe_private_media --base-url https://<public media host>
```

It writes a random canary under each tree, fetches it through the public media
URL, deletes it, and exits non-zero unless every tree answered something other
than the canary (`EXPOSED` = served, `UNMEASURED` = the fetch failed — neither
is a pass).

**Who gets a signed link — one decision (`stapel_cdn.access`).** Minting the
link is the capability; `access.may_receive_urls(obj, viewer)` decides who gets
one, and every path of this library that turns a stored object into a URL for
a caller asks it:

| Path | Who gets a URL to a private/protected object |
|---|---|
| `POST /describe/` (`services.describe_refs` with the request's viewer) | owner, service caller (`X-API-KEY`) |
| upload responses, `GET/POST file/exists/` — `original_url`, `render_meta` (serializers, via `context["request"]`) | owner (these answer the uploader's own rows); a host rendering a serializer with no `request`/`cdn_viewer` in its context gets none (with `"any"` it gets them) |
| `GET images/<type>/random/` (staff) | owner, service — staff only with `owner_and_staff` |
| the library's own admin classes: every link to a stored file (`original`, the variants of a video); for a subclass see **An admin class of the host** | owner, or staff with `owner_and_staff`; otherwise "private (link withheld)", and the file can still be replaced by those with the change permission |
| `cdn.describe` / `cdn.describe_many` (comm) | the account named by `viewer_id` when it is the owner (the setting below applies); a caller that passes `allow_private_urls: true`, by which it takes the decision for its own readers; with `"any"` every call gets the URLs of a private object, also one that names neither, and no WARNING is logged |
| `images/<type>/<hash>/original/` | streams bytes (no URL) to the owner or a service |

"Owner" means the uploader of the row. Identical bytes uploaded by two principals
are two rows over one blob: each is answered from their own row (its file name, type
and size), and neither gets anything of the other's. `PRIVATE_URL_AUDIENCE`: `"owner"`
(default), `"owner_and_staff"` (staff are owners-by-role — off by default,
because a support desk reading customers' documents is a decision, not a
side-effect of `is_staff`), or `"any"` (the behaviour up to 0.30.0: whoever the
endpoint guard admits; `checks.W017`). An unknown value is `"owner"`.

**An admin class of the host.** The rule holds for the admin classes of this library. A subclass
keeps it for file fields named in the attributes `readonly_fields`, `fieldsets` and `fields`. It
does not cover what a subclass adds in these places, where Django links the file for every staff
member who may open the page:

- an override of `get_readonly_fields` or `get_fieldsets` that names a file field;
- a file field in `list_display`;
- a file widget of its own, set in `formfield_for_dbfield` or in the form's `Meta.widgets`.

Keep file fields out of these, or use the library's rule there:

- `stapel_cdn.admin.original_link_html` (the function itself, not its name) in `list_display`, or in
  `readonly_fields` and the fieldsets, shows the link of the original or "private (link withheld)";
- `stapel_cdn.admin.StoredFileWidget` is the base class for a file widget;
- `stapel_cdn.access.may_receive_urls(obj, viewer_from_request(request))` answers for any other
  field, such as a variant (both functions are in `stapel_cdn.access`): name the field only when it
  is true.

A widget for `FileField` in `formfield_overrides` is not used on these pages: the library sets
`StoredFileWidget`.

A watermarked image's marked renditions are public by design (they live on the
public route at paths derived from the ref), so they stay in every snapshot;
its original and clean copies are never in an HTTP snapshot.
`tests/test_private_url_access.py::test_no_route_hands_a_non_owner_a_private_url`
walks every mounted route with every method as a non-owner (plain and staff)
and fails on a signed link, a public private-tree path or the bytes in any
answer; its inversions see the owner's URLs and a stranger's under `"any"`.

**The signed link is a bearer token.** `signing.dumps({"p": <path>})` with
`SECRET_KEY` and the salt `stapel_cdn.protected`, HMAC-SHA256 over the payload
and a timestamp: it cannot be forged without `SECRET_KEY`, it names exactly one
path (changing the path breaks the signature), it resolves only inside the
private and protected trees, and it is refused after
its lifetime (expired, forged and unknown tokens all answer the
same 404). Whoever holds an unexpired link can fetch it — that is what lets a
vision provider fetch a clean copy by URL — so the protection is who it is
handed to (above) and how long it lives. Keep the TTL as short as the slowest
legitimate fetch (default 900 s); a consumer that caches resolved snapshots
keeps its cache well under it (stapel-chat: `ATTACHMENT_URL_CACHE_S` 60 s).
Rotating `SECRET_KEY` invalidates every outstanding link.

**Ranges.** The signed route answers a single `Range` for every kind (`stapel_cdn.serving`):
`206` with `Content-Range`, suffix ranges included; `416` with `Content-Range: bytes */<size>`
and no body when the range lies outside the file. `If-Range` is compared with the `ETag`;
another value gets the whole file. Several ranges in one request, or a header that is not a
byte range, get the whole file with `200`. `HEAD` answers with the headers of the whole file.
The file is streamed in blocks under WSGI and ASGI. A proxy in front has to pass `Range` and
`If-Range` on and leave the `206` as it is: nginx does, unless `proxy_cache` is on for the
route or `proxy_set_header Range ""` is set.

**Lifetimes.** A player fetches a long file in parts while it plays, so a link to a video
(`SIGNED_VIDEO_TTL_SECONDS`) or a recording (`SIGNED_AUDIO_TTL_SECONDS`) lives an hour: a
pause has to fit in. A longer link is open longer: whoever holds it can fetch the file until
it expires, also after the message was deleted or the person left the conversation. When it
expires during a pause, the client takes a new link; it should not wait for an error of the
player, because not every browser reports one.

**nginx sends the bytes.** Without it a worker is held for as long as a file is being sent.
With `SIGNED_MEDIA_ACCEL_PREFIX = "/_cdn_files/"`:

```nginx
location /_cdn_files/ {
    internal;
    alias /media/;          # MEDIA_ROOT as nginx sees it
    # nginx does not pass these on from the application. No "always":
    # with it a 416 carries each of them twice.
    add_header X-Content-Type-Options nosniff;
    add_header X-Robots-Tag noindex;
    # An .svg or .html opened in place runs no scripts; allow-same-origin
    # lets a browser load a video or a recording that is opened directly:
    add_header Content-Security-Policy "sandbox allow-same-origin";
}
```

The deny above stays: `internal` closes this location to clients, not `/media/`. nginx keeps
`Content-Type`, `Content-Disposition` and `Cache-Control` of the application's answer and drops
the others, `X-Content-Type-Options: nosniff` among them: set in this location what you need, CORS
headers included, and without `always`: each then comes once on `200`, `206` and `416`. Leave
`Content-Disposition` to the application (no `add_header` and no `proxy_hide_header` for it):
everything in the private `file/` tree, `.svg` and `.html` included, is a download by that header.
Images, videos and recordings open in place, by a tag, in a frame or directly; a video or a
recording opened directly may wait for a click on play. A range outside the file is `416` with
`Content-Range` here too, but with the body of nginx's own error page. The process answers with an
empty body, so do not set it where a client reaches it without nginx.

**What remains with the consumer.** A signed link expires. A service that
stores a `cdn.describe` snapshot (chat attachments) and serves it later must
re-describe at read time instead of replaying stored URLs. Who may *see* a private
ref is decided here for a `viewer_id`, and by the consuming service where it passes
`allow_private_urls`; a call with neither gets the descriptor without URLs and one
WARNING naming the consumer and the kinds of the refs (with `PRIVATE_URL_AUDIENCE =
"any"`: the URLs of a private object, and no WARNING). Whether a sender may *share*
one is answered by `cdn.ownership`.

## App-layer override vs upstream contribution — rule of thumb

**App-layer** (host project, no fork) if the change is expressible as:
a `STAPEL_CDN` key from the table above; a view subclass swapping serializer seams plus a
URL re-route; a `media_processed` / `post_save` receiver; a `FILE_UPLOAD_HANDLERS` entry;
a comm call or a consumer of the events above; an additional GDPR provider registered in
your own app.

**Upstream contribution** (this repo, via `contrib_open` → review origin → PyPI release)
if it needs: a new settings key or a dotted-path `import_strings` seam (e.g. making the
storage backend or processing service class configurable); S3/presigned
uploads (not connected; the `s3` extra is reserved); the video **rendition ladder**
(`Video.variant_240`…`variant_2160` are still empty FileFields — metadata and the
poster frame ship, transcoding does not); ffmpeg-audio
compression for `Audio` (`AudioProcessingService.compress_audio`, still a documented
stub — `recordings` storage and the duration/waveform pass are already usable
without it); emitting `media_processed` from
the Celery task path; new endpoints, model fields, or migrations; changing WebP/JPEG
quality or upload-handler thresholds (currently hardcoded constants).

Litmus test: if you'd have to monkeypatch, copy a module file, or edit code inside
`stapel_cdn/` to get the behavior — it's upstream. If a setting, subclass, receiver, or
comm call gets you there — it's app-layer.
