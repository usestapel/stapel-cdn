# Changelog

## [0.38.0] - 2026-12-31

**New videos are stored without their metadata and are private until a holder claims them.**
Videos a host has stay where they are, and their links keep working. After the next claim that
does not name the uploader, `cdn.describe` gives the address of the copy (below) for them.

### Upgrade

1. No account erasure from the start of the rollout until every process runs 0.38.0: 0.37.1
   does not name the public copy of a video (below) in its receipt.
2. 0.37.1 on every process: it reads videos in the private tree.
3. `ffmpeg` and `ffprobe` in the image of the web process and of the worker. The check
   `media.W033` names a process without them.
4. Confirm the deny on `/media/private/` with `manage.py cdn_probe_private_media`.
5. Where another service than `chat` keeps videos private, add it to
   `PRIVATE_CLAIM_SERVICES`. Where the host's own code shows videos without claiming them,
   or stores videos without an uploader for everybody to use (they start private too, and
   stapel-chat then refuses them with 403, also while a listing shows their copy), set
   `VIDEO_BEFORE_CLAIM = "public"`.
6. Migrate (`0020_video_place_and_cleaning`: four nullable columns, no rewrite; the unique
   index over videos without an uploader is replaced by one over the public copies, which reads
   the table once: 0.1 to 0.5 s for 300,000 rows). Reads and writes of the videos wait until it
   is done, and it waits itself for every transaction that has touched `cdn_video`, with all that
   come after it behind it: migrate when no long transaction is open. Then replace the processes.
   0.37.1 runs on the migrated database, but until it is replaced it stores new videos as before, publicly and with their metadata; a claim it takes on a private video is
   acted on by the next run of `retry_unprocessed`; its `cdn.describe` has no links of the
   public copy; and it does not open the signed links with `media-<id>.<ext>` (*Changed*).
7. Account erasures again, when no process of 0.37.1 is left.

Where ffmpeg is there, an upload is answered with 400 when the container its extension names
cannot hold its picture or its sound track as they are; 0.37.1 stored it. Measured:

- `.webm`: H.264 (what some browsers record as `video/webm;codecs=h264`) and HEVC;
- `.mp4`: VP8, ProRes, WMV; H.264 with mu-law or ADPCM sound, Motion JPEG with ADPCM sound;
- `.mov`: VP9;
- `.3gp`: HEVC;
- `.avi`: HEVC, and H.264 that comes from an MPEG-TS file;
- an IVF file, which is not one of the containers read here.

A client that records H.264 names the file `.mkv` or `.mp4` by the container it is in, or
records VP8 or VP9 for `.webm`.

To go back: a video that 0.38.0 stored and a post, a listing or a page claimed without
`owner_id` has no link on 0.37.1 (`cdn.describe` answers `not_authorized`), also after a new
claim there. It is shown again when 0.38.0 is back. No claim sent by `sync_cdn_refs` of
stapel-core has an `owner_id`. Videos 0.37.1 stored, and those claimed in their uploader's name,
are shown. Replace the processes with 0.37.1 and keep `0020` applied: its columns say which
videos the claims decide about and which rows are copies, and who may have a private video gets
signed links as before. Do not un-apply it: the copies lose their mark, and a private video with a public
claim is not shown any more after 0020 is applied again. No account
erasure from then on until 0.38.0 is back.

A video shown by a post, a listing or a page is served from a copy that cdn keeps under its own
name (`video/<hash>/media-<id>.<ext>`): the address has no uploader's file name and stays when an
uploader leaves, and the uploader's own file stays private. On local storage the copy is a hard
link and takes no space; a library that sends `owner_id` of the uploader publishes the owner's own
file as before.

### Added

- A video upload is written into a new container: the first picture and the first sound track,
  packet by packet, with rotation and colour. Tags, chapters and the other tracks do not go
  with them. `file_hash` is still the hash of the upload; `original_size` is the size of what is
  stored. A file ffmpeg cannot read as a video answers 400; with the time up,
  or the disk of the temporary files full while the video is written anew, the answer is 503
  (`error.503.video_not_processed`) with `Retry-After`; with that disk full while the upload is
  still received (files over 2.5 MB go there), or the disk of the media full, it is 500, as before. Nothing is stored
  then, and the upload can be sent again.
- A new video is stored under `PRIVATE_MEDIA_PREFIX`. The claim of a service in
  `PRIVATE_CLAIM_SERVICES` keeps it there; the claim of another service shows it for as long
  as it lasts; `moderation` leaves it where it is. A claim in its uploader's name (`owner_id`)
  publishes that file to `video/<hash>/`; any other one is shown from the copy.
- A video is moved only by a process that sees, by their markers, the storage it is in and the
  one it goes to, and its old file is deleted only after the new one is read back there. Otherwise
  the video stays where it is, the ref is in `withheld`, one ERROR names the storage and what to do,
  and `retry_unprocessed` goes on for seven days; after that the video waits for its next claim,
  also when the storage is seen again by then, and stays as visible as it was. The markers are
  written with the first video uploaded over HTTP; a host that only stores videos by its own code
  or imports them runs `manage.py cdn_probe_storage --all-trees-mounted` where all trees are
  mounted, **after 0.38.0 has stored its first video** (before that the command has nothing to
  mark and still answers `ok`); `retry_unprocessed` then moves what waited.
- `private` (true or false) in `cdn.refs_sync`, the `cdn.ref.sync` event and the HTTP
  endpoint goes before the lists. `withheld` in the answer names videos that are not shown
  after the call: a file stored with its metadata is cleaned first where ffmpeg is there, and
  one that could not be copied to its place is tried again by `retry_unprocessed`.
- `VIDEO_PUBLISH_UNPROVEN`: `"copy"`, or `"withhold"` for no copy of a video that has had a
  private claim. With it a listing's video is hidden when somebody forwards it into a chat and
  the listing then sends its claim again. `media.E029` names any other value.
- `visibility`, `urls_expire_at` and `metadata_removed` in the upload answer of such a video; the
  first two in its `cdn.describe` snapshot as well.
- Settings `VIDEO_BEFORE_CLAIM`, `PRIVATE_CLAIM_SERVICES`, `NEUTRAL_CLAIM_SERVICES`,
  `VIDEO_CLEAN_TIMEOUT`, `VIDEO_REQUIRE_CLEAN`.
- `owners` in `cdn.describe_many`: `{ref: account id}`, an `owner_id` per ref for a page of
  several authors. A ref in it goes by it and not by `owner_id`; null names nobody.

### Changed

- Where several people uploaded the same bytes and a call of `cdn.describe`,
  `cdn.describe_many` or `POST /describe/` names none of them, the oldest copy answers as
  before, and its signed links carry `media-<id>.<ext>` instead of that person's file name, in
  the link and as the download name. Addresses of public files are the same. Such a link opens
  on processes of 0.38.0 only.
- `cdn.describe` with an `owner_id` who uploaded the bytes answers with that copy also when
  `viewer_id` names another uploader of them; the viewer's went first. Of a private file that
  viewer gets no links then, unless the call vouches (`allow_private_urls`).
- A call that names an owner who has no copy, or none any more, is answered like a call
  without `owner_id`, as before. Where that is the oldest copy, its signed links carry
  `media-<id>.<ext>`, also when only one other person uploaded the bytes.
- Videos without an uploader: the database allows any number over the same bytes, and one public
  copy. Before, the deletion of a user row (`user.delete()`, the admin) raised `IntegrityError`
  where such a row was there already; images, files and recordings still do that. A host that
  stores the same video twice without an uploader gets two rows, no error.
- A video a host stores without an uploader, and one a deleted user row left, is not moved or
  renamed by a claim. Where it is public it serves the public claims; where it is private they are
  shown from a copy beside it.
- When another original is saved into the row of a video that 0.38.0 stored for an uploader,
  `metadata_removed` is false until the new file is cleaned, and it is not public before that
  where ffmpeg is there. A listing that shows a copy goes on showing the old video until its last
  claim is released. In the row of a video stored before 0.38.0, or of a public one without an
  uploader, the new file is public at once and as it is, as before: clean it before you save it.
- Who gets no links of a private video from a describe gets no `preview_b64` of it either.
- `cdn.describe` that finds no copy of the owner or the viewer answers with the clean public copy
  when the oldest file has its metadata still.
- An error of the file system (no permission, an I/O error, a stale mount) is not taken for a
  missing file when a file is renamed, moved or deleted: the erasure stays open and is
  tried again, where it was called done.
- When the last row of a video in one tree is deleted, its poster and variants there are
  deleted too, also where a row over the same bytes stays in the other tree.
- `cdn_audit_orphans` looks into the private video tree.
- A poster has the permissions of `FILE_UPLOAD_PERMISSIONS`, as the video has; it had those of
  the umask.
- PostgreSQL: uploads of bytes that have no row yet wait for each other, for every kind of file,
  as uploads of stored bytes do. Before, an erasure or a failed upload beside such an upload
  could delete its file, and the second of two uploads by one person left a file no row names.
  Each such upload uses up one more value of the primary key.
- PostgreSQL: a merge of accounts and an erasure inside the caller's transaction lock the
  contents in the order `cdn.refs_sync` does; they could end in a deadlock beside it.

## [0.37.2] - 2026-12-31

No migration, nothing to do but install.

### Fixed

- `cdn_audit_claims` (also with `--json` and `--unowned`) stopped with `RuntimeError:
  generator raised StopIteration` when the same image is stored under two types and only
  one of the two is in use. It counts such an image once, by the one in use. The command
  only reads; no file and no row was touched. If you put off `cdn_repair_released --apply`
  because of it, run the report again and go on with the steps of 0.37.0.

## [0.37.1] - 2026-12-31

**cdn can serve videos from the private area.** Uploads are stored where they were, and the
links of the videos a host has are the same. Migration `0019_private_video_storage` changes
the state only: no SQL runs and no file moves.

### Upgrade

1. Install and migrate; replace every process. Order does not matter, and 0.37.0 runs on the
   migrated database.
2. A proxy or a CDN in front of the signed route has to pass `Range` and `If-Range` on and
   leave a `206` as it is; it must not cache the route (`Cache-Control: private, no-store`).
   In nginx: no `proxy_cache` and no `proxy_set_header Range ""` for it. Where the header is
   dropped, the file comes whole with `200`, as it did.
3. Keep the deny on `/media/private/` and `/media/protected/` (MODULE.md, *Private and
   protected media*), with `location ~*` where the file system ignores case, and check it
   with `manage.py cdn_probe_private_media`.
4. Optional: `SIGNED_URL_BASE` where the site and the API have different origins;
   `SIGNED_MEDIA_ACCEL_PREFIX` where nginx should send the files.
5. Going back to 0.37.0 needs no step.

### Added

- A video whose files lie under `PRIVATE_MEDIA_PREFIX` is read like every private object: the
  links of the original, of the poster beside it and of the variants are signed and go only
  to those `PRIVATE_URL_AUDIENCE` admits. Its other files stay with it: a poster is written
  beside the original, and a deletion takes both trees. Nothing is stored there by this release.
- The signed route (`media/signed/<token>/`) answers a single `Range` with `206`, for every
  kind of file: a player can start and seek without fetching the whole file. A range outside
  the file is `416`; suffix ranges, `If-Range` and `HEAD` are answered too. The answer
  carries `Accept-Ranges` and an `ETag`. Without `Range` the file comes whole, as before.
- `SIGNED_VIDEO_TTL_SECONDS` (3600): the lifetime of a signed link to a video in the private
  tree and to its poster.
- `SIGNED_URL_BASE`: scheme and host put before every signed link, for a site on another
  origin than the API. The check `private.W030` names an unusable value; `private.I031` (Info)
  hints at the setting when `CORS_*` names another origin.
- `SIGNED_MEDIA_ACCEL_PREFIX`: nginx sends the bytes of the signed route
  (`X-Accel-Redirect`), so no worker is held for them. Off by default; the location, with
  the headers it has to set itself, is in MODULE.md.

### Changed

- A signed link to a recording lives 3600 seconds instead of 900
  (`SIGNED_AUDIO_TTL_SECONDS`): a browser does not load a long recording whole, and the link
  has to outlive a pause. Whoever holds the link can open it for that hour, also after the
  message was deleted. A host that has set `SIGNED_MEDIA_TTL_SECONDS`, to whatever value,
  keeps it for recordings.
- The library's admin classes link the stored files of a private or protected object (the original and the
  variants of a video) for those `PRIVATE_URL_AUDIENCE` admits; for other staff each of these
  fields says "private (link withheld)". The page saves as before, and whoever has the change
  permission can replace the file. Public files are linked for everyone who opens the page.
- A host with an admin class of its own, derived from one of these: the rule does not cover a
  file field named by an override of `get_readonly_fields` or `get_fieldsets`, a file field in
  `list_display`, or a file widget of its own. Keep file fields out of these, or use
  `original_link_html`, `StoredFileWidget` or `access.may_receive_urls` there (MODULE.md, *An
  admin class of the host*). A widget for `FileField` in `formfield_overrides` is not used on
  these pages now.
- An empty `SIGNED_*_TTL_SECONDS` counts as unset. The check `private.W032` names one that is
  not a whole number of seconds above zero.
- Byte sizes are declared `format: int64` in every schema: `original_size` of `Image`,
  `Video`, `Audio` and `FileModel`, and `bytes` of `render_meta` and of the describe
  answer. A client generated from the schema gets a 64-bit number where it had a 32-bit
  one; what is sent over the wire is the same.

## [0.37.0] - 2026-12-31

**A file is deleted only on its own uploader's account, and a private file's URL goes
only to somebody the call names or vouches for.** Migration `0018_claim_owners` (three
nullable columns on each of the four media tables).

### Upgrade

1. **Who waits or acts before the install:**
   - **Documents or voice messages shown through stapel-feed, stapel-posts or stapel-cms:**
     wait for the releases of those libraries that are marked "not released yet" below.
     With today's releases these files have no links on 0.37.0; pictures and videos do.
   - **Private files shown through your own calls of `cdn.describe` or
     `cdn.describe_many`:** first pass `viewer_id`, which gives an uploader the links of
     their own files, or `allow_private_urls` where your code has checked the reader
     (step 4). Otherwise they have no links.
   - **Claims of your own for a `workspace` or a `recording`:** first send them with
     `owner_id`. 0.36.2 accepts it and does not record it, so send those that exist once
     more after the install, before the next erasure of such an entity (step 6).
     Otherwise that erasure leaves the files.

   **Every other host installs 0.37.0 now, in this order:** raise stapel-chat to 0.21.2 or
   later and stapel-moderation to 0.11.0 or later, where the host uses them; set
   `RELEASED_TTL_HOURS` and `UNCLAIMED_TTL_HOURS` both to `876000` (the defaults are 192
   and 48 hours) and restart every process, web, workers and beat, which read the settings
   when they start; then go on with step 2.

   Why: 0.36.2 deletes a file by age after its last claim has gone, whoever made that claim,
   and it runs until its last process has stopped. A library without the check may have
   claimed a file for somebody who did not upload it, and cdn does not see a use that no
   claim was sent for. With the default TTLs a file that its uploader has not let go of can
   be deleted, row and bytes, and cdn cannot bring it back. 0.37.0 itself deletes by age only
   what step 5 names; there the keys are for the uses it does not see, and for a host that
   goes back. It takes both, because `cdn_sweep_unclaimed` deletes released files too, after
   `UNCLAIMED_TTL_HOURS`.

   The libraries of this table store media refs that arrive in requests. Their release with
   the check asks `cdn.ownership` whose a ref is before storing it. The numbers that are
   missing will be added here.

   | Library | Release with the check |
   |---|---|
   | stapel-chat | 0.21.2 |
   | stapel-moderation | 0.11.0 |
   | stapel-cms | not released yet |
   | stapel-posts | not released yet |
   | stapel-feed | not released yet |
   | stapel-classified | not released yet |
   | stapel-profiles | not released yet |
   | stapel-core (avatar) | not released yet |
   | stapel-listings | not released yet |
   | stapel-courses | not released yet |
   | stapel-categories | not released yet |
   | stapel-orders | not released yet |
   | stapel-reservations | not released yet |

   **Both TTLs stay at `876000` until every library of the table that the host uses is
   raised to its release with the check.** A library of the host's own that stores refs from
   requests counts too.

   Now a host gains that a private file's link goes only to somebody the call names or
   vouches for, and that an erasure takes the file name along and is completed with a list
   of what stays; only when its libraries are raised and the TTLs restored are released
   files deleted by age again.
2. **Migrate before the new code starts**, then replace every process: web, workers and
   consumers. The previous version keeps working on the new schema; the new one does not
   work on the old.
3. **Then, in this order:** install 0.37.0 everywhere, audit, repair, and, when step 1 allows
   it, restore the TTLs.
   - `manage.py cdn_audit_claims` reads only.
   - `manage.py cdn_repair_released` counts, `manage.py cdn_repair_released --apply`
     writes. Not before the last process of an earlier version has stopped. What a service
     imported and an earlier version released is left as it is and collected.
   - `manage.py cdn_audit_claims --unowned` lists the files whose uploader's user row was
     deleted directly (admin, `user.delete()`) instead of by an erasure, and those the
     host stored without an uploader. No erasure of an account finds them. For each the
     host can leave it, or delete it with an erasure of the subject `file` and that ref.
     The former still have the name their uploader gave them:
     `cdn_repair_released --forget-names --apply` renames all that are listed.
     One that a service imports later is an import from there on (step 5) and is not
     listed any more.
   - Restoring the TTLs means removing the two keys and restarting every process. It comes last, with no process of an
     earlier version left, and under the condition of step 1.
4. **Raise the modules that show private files before or together with this version.**
   `cdn.describe` and `cdn.describe_many` return the URLs of a private object only when
   the call names a `viewer_id` that may have them or passes `allow_private_urls: true`.
   Without either the call succeeds and the object comes without URLs, with
   `meta_reason: "not_authorized"`, and one WARNING per call names the consumer and the
   kinds of the refs. Public images are not affected. Earlier versions ignore the new
   parameters, so a consumer can send them already. stapel-chat up to 0.21.1 does not:
   voice messages and documents in a chat have no links until it does.
   A host that has set `PRIVATE_URL_AUDIENCE = "any"` (`checks.W017`) is the exception:
   there every call gets the URLs of a private object, also one that names neither, and no
   WARNING is logged, as in 0.36.2.
   `clean: true` needs `allow_private_urls` as well (stapel-moderation before 0.11.0
   does not send it and screens the public rendition).
5. **More files stay.** A file is deleted by age only when nothing ever claimed it, or
   when its last claim was its uploader's own: made with `owner_id`, by a holder whose
   owner uploaded the file. No claim made through stapel-core up to 0.109.5 has an
   `owner_id`, so on such a host released files stay. `cdn_audit_claims` shows how many
   and how large (`held_*`, `kept_*`). Files that a service imported
   (`cdn.import_from_url`) and nobody uploaded are the exception: they go
   `RELEASED_TTL_HOURS` after their last claim, whoever made it, as before.
   A host may raise its libraries one by one: a claim
   of one that declares no owner holds the file, whatever the others declare.
6. **A `recording` or `workspace` erasure deletes only files that the entity had claimed
   with `owner_id` for their uploader.** It takes every other reference of the entity away
   and the file stays, counted in `objects_kept_referenced`. A host that relied on such an
   erasure to delete the files declares the owner first: send the claims of those entities
   again with `owner_id` (`cdn.refs_sync`, no `old_hashes`), then erase. Without it, erase
   the uploader's account, or the file itself by its ref.
7. **The erasure of an account** deletes every upload of it. A file that a claim without
   a proven owner holds, and that nobody else uploaded, stays for that claim: without its
   uploader, its private metadata and its file name. The receipt lists it under
   `counts.not_deleted` with ref, reason and the kind of its holders, and does not count
   it as removed. It is deleted when that claim goes. **Show `not_deleted` where the host
   reports an erasure to a person.** An erasure that an earlier version left open because
   of a holder completes with the next `cdn_collect_released`, or when it is requested
   again. The stored ref, `cdn.describe` and every rendition URL work as before. The
   file is renamed, so a link to the **original** made earlier answers 404: a public URL
   of a picture or video, and a signed link before its time. The next `cdn.describe`
   gives the new one. The same happens when a user row is deleted directly (admin,
   `user.delete()`): the files stay and are renamed. A page or cache that keeps URLs of originals has to expire
   (stapel-chat after `ATTACHMENT_URL_CACHE_S`, 60 s; stapel-cms after
   `CACHE_TTL_SECONDS`, 300 s); store refs, not URLs.
   **A picture that a service imported for the person** (`cdn.import_from_url`, from a
   sign-in provider for example) is no upload of theirs: the erasure in cdn leaves it and the
   receipt does not list it. It stays until its holder lets go and is deleted
   `RELEASED_TTL_HOURS` after its last claim, so not before the TTLs of step 1 are restored.
   Holders release their claims when they erase the person, as stapel-profiles does; a
   library of the host's own that holds such pictures has to do so too.
8. **`DEDUP_SCOPE = "global"` is now the same as `"owner"`**: everybody who uploads gets a
   row of their own, which counts towards their quota, and the bytes are stored once.
   Remove the setting (`checks.W006`). People who were answered with another person's row
   before have none; their claims are claims without a proven owner until they upload the
   file again and the claim is sent again.
9. **Check the configuration.** `RELEASED_TTL_HOURS` and `UNCLAIMED_TTL_HOURS` take a
   number above 0 and at most 8784000. Anything else (`0`, `-1`, `None`, `"off"`) used
   to mean the default and is now the Error `stapel_cdn.collection.E028`, which stops
   `migrate`; until it is corrected nothing is deleted by age. To keep released files, set
   `STAPEL_CDN["COLLECT_RELEASED"] = False`. The new Warning `stapel_cdn.storage.W029`
   says that `STAPEL_CDN` names S3, which the library does not support.
10. **`cdn_claims_audit` and the receipts.** `counts.not_deleted` holds refs, and
   stapel-gdpr stores receipts, so the audit of stapel-core reports them as refs outside
   a claim. They are not. With stapel-gdpr up to 0.10.3 name the columns in
   `STAPEL_CDN_CLAIMS["EXEMPT_FIELDS"]`, a dict of column to reason (a list is ignored).
   The second one is needed where files are erased by their ref:

   ```python
   STAPEL_CDN_CLAIMS = {
       "EXEMPT_FIELDS": {
           "gdpr.ErasurePart.counts": "a receipt lists the files that were not deleted",
           "gdpr.ErasureRequest.subject_key": "the ref of a file that was erased",
       },
   }
   ```

### Going back

- **stapel-chat, while cdn stays at 0.37: not below 0.21.2.** With 0.21.1, 0.21.0 and
  0.20.0 voice messages and files have no links and `href` answers 404, for messages old
  and new; pictures and videos are shown. Nothing is lost: the links are back with 0.21.2
  or later. To run an older chat, take cdn back first.
- **stapel-cdn to 0.36.2: yes, at any step, with both TTLs at `876000`.** Set
  `RELEASED_TTL_HOURS` and `UNCLAIMED_TTL_HOURS` to `876000` before the first process of
  0.36.2 starts, also where `COLLECT_RELEASED` was `False`, which 0.36.2 does not know.
  It deletes a file by age after the release of any claim. Files released while 0.37 ran
  are taken only where their uploader's own claim was released.
  - The migration may stay. Reversing it (`migrate cdn 0017`, with the code of 0.37)
    works as well and drops what the claims declared.
  - Rows, files and links stay valid, renamed files included; links given out by 0.37
    open. What 0.37 deleted or renamed is not undone.
  - Erasures begun on 0.37 are finished by the `cdn_collect_released` of 0.36.2, by the
    rules of that version: one whose file a holder still claims stays open until the
    holder lets go. 0.36.2 does not finish a renaming that was interrupted, and may leave
    the old name on disk where somebody else uploaded the same bytes: run
    `cdn_collect_released` on 0.37 before going back.
- **Forward again:** the steps above from 2, with `cdn_repair_released --apply` once more.

**The migration** adds nullable columns without a default: no table is rewritten and no
index is built. It needs a short `ACCESS EXCLUSIVE` lock on each of the four tables and
queues behind transactions that use them, so set a `lock_timeout` on a busy database.
Measured on PostgreSQL 16.2 on a laptop, one table with 200,000
rows and no other traffic: 0.2 s for the migration, 27 s for
`cdn_repair_released --apply` over all 200,000 (batches of 500, each its own statement).
To go back see above; after the migration was reversed the claims have to be sent again.

### Added

- **An owner for a claim**: `owner_id` in `cdn.refs_sync`, `POST /refs/sync/`, the
  `cdn.ref.sync` event and `services.apply_ref_sync`. Optional. Where that account
  uploaded the bytes, the claim is recorded on its own upload. Declare an account only
  when the holder knows that the file is that account's (`cdn.ownership`). Sending a claim
  again with `owner_id` declares it for one that is there already.
- `manage.py cdn_audit_claims`: counts per holder the claims whose owner uploaded the
  file, those whose owner did not, those on shared files and those of unknown owner; the
  released files; and what no job deletes for want of a declared owner, in files and
  bytes. `--owner <service>/<entity_type>=<app>.<Model>.<field>` tells it where the owner
  of an entity is written.
- `manage.py cdn_repair_released`: takes the release stamp off files that nothing shows
  to have been released by their uploader. A dry run without `--apply`. It deletes
  nothing. `--forget-names` also renames the files that have no uploader any more.
- `cdn_audit_claims`: `unowned_files`, the files without an uploader that no erasure of an
  account finds, and `--unowned`, which lists them.
- `STAPEL_CDN["COLLECT_RELEASED"]` (default `True`): whether released files are deleted.
- `cdn.describe` / `cdn.describe_many`: `viewer_id`, `allow_private_urls`, `owner_id`
  (whose upload is meant when several people have the bytes) and `consumer` (a name for
  the log line). `cdn.ownership`: `shared` per item.
- `checks.W029` warns when `STAPEL_CDN` names S3. **S3 is not connected**: files are
  stored under `MEDIA_ROOT`. Django's `STORAGES` and an installed boto3 are not looked at.
- A WARNING for every `file` erasure: who ordered it, the ref, how many uploads went.
- `counts.not_deleted` in the receipt of an account erasure, present when something stays.

### Changed

- A claim without an owner, or with one who did not upload the file, is recorded on every
  upload of the bytes, holds them all, and gives no right to delete any. An upload made
  later gets it as well.
- `collect_released` and `sweep_unclaimed` take a released file only after the release of
  its uploader's own claim. A release of any other claim starts no clock.
- The erasure of an account ends the claims made in its own name. A holder whose file went
  with them has a ref that no longer resolves: `cdn.describe_many` lists it in `missing`,
  `cdn.describe` raises `LookupError`, a stored URL answers 404. Where somebody else
  uploaded the same bytes, the ref goes on resolving.
- What a holder in `ERASURE_RETAINED_REFS` keeps loses its file name too.
- A user row deleted directly (admin, `user.delete()`): the files stay, as before, and lose
  the name their uploader gave them, in the row and on disk. A claim that had declared the
  uploader still counts: the file is deleted after its release.
- Every `cdn_collect_released` finishes the renaming of files whose uploader is gone, also
  with `COLLECT_RELEASED` off, and of those an earlier version left with a holder. The old name is recorded until it is deleted (`old_name`), a
  deletion of the row takes it along, and an erasure is not confirmed before.
  `deletes_deferred` counts them.
- A file that a service imported goes with its last claim also when that is the erasure of a
  `recording` or `workspace`: after the grace period, not at once.
- `cdn.import_from_url` of bytes whose uploader is gone, by an erasure that left them with a
  holder or by a direct deletion of the user row, makes them an import of the service's own:
  the file goes after its last claim, and nothing keeps the name its uploader gave it.
- Where several people uploaded the same bytes, `cdn.describe`, `POST /describe/` and
  `cdn.ownership` answer from the row of the person asked about: type, size and
  owner are that person's. A download link names the file only when all of its uploaders
  gave it the same name; otherwise it carries the stored name.
- The extra `all` no longer installs boto3. The extra `s3` stays reserved and does nothing.
- `Image.processing_log` is emptied when the image loses its uploader, and errors are
  logged there without file names. `cdn_claims_audit` no longer reads it, nor the columns
  of an open erasure (`PendingErasure`).
- `services.describe_refs(refs)` without a viewer returns no private URL (it answered as
  a service), except with `PRIVATE_URL_AUDIENCE = "any"`.
- `cdn_collect_released` and `cdn_sweep_unclaimed` exit non-zero under an unusable TTL;
  the first one works on the erasures before that.
- `testing.sweep_survival().assert_reaped` checks, for a claim that did not declare the
  uploader, that the release arrived and that the file is still there.

### Known limits

- `cdn.refs_sync` is a call between services, and cdn takes the holder's word for who the
  owner of an entity is. What it checks is that this account uploaded the bytes.
- A `file` erasure is an order about one content, not about a person: it deletes every
  upload of it, whoever made them and whatever claims it. cdn does not check who orders
  it. Today that is any staff member (`POST /erasures/` of stapel-gdpr), whoever a host's
  own `ERASURE_AUTHORIZER` lets, and any service that may call `gdpr.erasure.request` or
  publish `gdpr.erasure.requested`. A WARNING names who asked, the ref and how many
  uploads were deleted.
- What stays after an account erasure is the content itself. cdn does not look into it for
  what it shows or says, nor into metadata inside a file that the sanitiser did not
  process.
- `cdn_repair_released` cannot tell who released a file before 0.37.0, so it takes every
  such stamp off, also those of an uploader's own release. These files stay until their
  uploader is erased, or until a claim that declares the uploader is made and released.
- When a user row was deleted directly, only what was declared before tells whether a file
  was still its uploader's to delete. The others stay, unless a service imports the same
  bytes; see `cdn_audit_claims --unowned`.
- Files whose clock does not start at their upload carry no sign of who released them:
  released by 0.35 or earlier, or uploaded before migration `0008` started the clock. The
  sweep no longer takes them, also not those that nothing ever claimed.
  `cdn_audit_orphans --apply` deletes released ones among them whoever released them, so
  leave `--apply` out unless you want that.
- `POST /describe/` with service credentials (`X-API-KEY`) answers with private URLs, as
  before.
- When one person uploads the same bytes twice at the same moment under two names, the second
  file stays on disk without a row, as before, also after an erasure of that person, until the
  last upload of these bytes is deleted. `cdn_audit_orphans` lists it (`stray_files`).

## [0.36.2] - 2026-12-25

Patch. **The start of an account closure deletes nothing.** No migration.

### Upgrade

1. Behaviour changed: uploads of a closing account that nothing references now stay
   until its erasure, unless a collector takes them first: where the host runs
   `sweep_unclaimed` they fall under `UNCLAIMED_TTL_HOURS`, where it runs
   `collect_released` released ones fall under `RELEASED_TTL_HOURS`. A host that runs
   neither keeps them until erasure.
2. The change takes effect once every worker runs 0.36.2: a worker still on an earlier
   version that takes the closure-start event purges as before.

### Fixed

- `user.deletion_initiated` no longer deletes the uploads that nothing references. The
  grace period can be cancelled, and after a cancellation every upload of the account is
  there and served as before. The handler stays subscribed and does nothing; the
  erasure at the end of the grace period deletes these uploads and counts them in
  its receipt.

### Known limits

- Where the host runs `sweep_unclaimed`, an upload of a closing account that nothing
  references is deleted `UNCLAIMED_TTL_HOURS` (48 by default) after it was uploaded or
  last released, as for any other account, also when that is within the grace period, in
  which its owner cannot sign in to use it. `collect_released` does the same
  `RELEASED_TTL_HOURS` (192 by default) after a last reference was released.
- "Hide, do not serve, during the grace period" is not done: the files of a closing
  account remain served until its erasure.
- A user row deleted directly (admin, `user.delete()`), outside the erasure protocol,
  during the grace period leaves that user's unreferenced uploads without an owner. The
  later erasure does not find them, so its `deleted` report is wrong for those files:
  they remain until a collector takes them, and permanently where the host runs none
  (`sweep_unclaimed` takes them; `collect_released` takes only those whose last
  reference was released). This is documented for direct deletion, and now it concerns
  every unreferenced upload of that user, not only referenced ones. Do not delete a
  user row directly during the grace period. If it happened, `manage.py
  cdn_sweep_unclaimed` removes such uploads once `UNCLAIMED_TTL_HOURS` has passed. It
  is not limited to them: it deletes every unreferenced upload of every account past
  that age, media from before claims existed included, so read `manage.py
  cdn_sweep_unclaimed --dry-run --json` first, and do not run it where uploads in use
  are not claimed. `cdn_audit_orphans` does not remove uploads that were never
  referenced.

## [0.36.1] - 2026-12-25

Patch. **An erasure is confirmed only against the storage the files are served
from**, and `cdn_drop_source_location` removes the location and nothing else.
Migration `0017_storage_identity` (one new, empty table).

### Upgrade

1. **New system checks.** Only the Error stops a deploy by default:

   | Check | Level | When |
   |---|---|---|
   | `stapel_cdn.storage.E006` | Error | `MEDIA_ROOT` is empty or not set |
   | `stapel_cdn.storage.W027` | Warning, **an Error in the next minor version** | `MEDIA_ROOT` does not exist or is not a directory in this process |
   | `stapel_cdn.storage.W026` | Warning | a consumer starts, or `check --database default` runs, and the process does not see the served storage |

   `migrate` runs the first two as well: a migration job needs `MEDIA_ROOT` set (E006
   stops it), and prints W027 where the volume is not mounted.
2. **Every process that records references or erases needs the media volume at
   `MEDIA_ROOT`, writable:** the web process, celery workers, and the event
   consumers `consume_cdn_events`, `consume_actions` and `serve_functions`. Where the
   protected or the private prefix is a volume of its own, it needs those too.
3. **Migrate before the new code runs.** `0017` creates one table and touches no
   other; the previous version ignores it and keeps working on the new schema. To
   go back, deploy the old code; the migration may stay.
4. **Mandatory: run `manage.py cdn_probe_storage --all-trees-mounted` once in a process
   where all three trees are mounted (`MEDIA_ROOT`, `protected/`, `private/`), before
   any other process of this version starts**, web, workers and consumers alike. The
   option is your statement that they are; it marks the trees that are in use, also
   where files are there that no row records. A tree that holds no files stays unmarked
   until its first file is stored by a process that has it. A process that lacks a tree
   and stores a file first can mark a directory of its own instead (see Known limits).
   When the command fails with `unadopted` or `unpinned`, or because none of the sampled
   files of a tree is there, see step 5, and repeat it until it passes: until then it
   marks no tree by such files.
5. **Nothing else to do for the marker** where one database uses the volume and most of
   its files are there. The marker is a file, `.stapel-cdn-storage`, in each tree that
   holds originals, renditions or clean copies, and its id is in the database. A tree
   that comes into use later is marked by the first process that finds its files or is
   about to write some. Without a marker a file that was there before the delete and is
   not after it is confirmed; one that was missing to begin with waits. Three cases
   need an operator, once, in a process that has the volume:
   - **two databases use one volume.** The first marks it, the other is `unadopted` and
     deletes nothing until `manage.py cdn_probe_storage --adopt` has run with it. The
     same goes for a new database over an old volume, and for a database restored from a
     backup taken before this version first ran;
   - **more than half of the files are lost for good**, so that no process can mark the
     volume and the probe says `unpinned`. When you are sure that this is the volume the
     files are served from, with all its trees:
     `manage.py cdn_probe_storage --adopt --assert-serving-volume`. From then on a file
     that is not there counts as deleted, and erasures that waited for it complete with
     the next `cdn_collect_released`. The command prints how many of the sampled files
     are here; `0 of N` means that this is not the volume;
   - **images were watermarked without clean copies** (`WATERMARK_KEEP_CLEAN` off, or
     rendered by 0.26), and nothing else is under `protected/`. The rows do not say that
     there are no copies, so the probe says `unpinned` for `media/protected`. The same
     command, in a process that has all trees, settles it.
6. Give every process the volume before or with this version, and do step 9 when all of
   them run it.
7. Run `manage.py cdn_probe_storage`, without options, in **every container that mounts
   the media volume**. As a health check it is safe in every container: a directory of
   the container's own is never marked for files that no row records. It fails where the
   storage is not the served one; `deletes_deferred` counts what waits. Such a process
   keeps consuming and logs an ERROR at start and one per object. What it leaves is
   finished by `cdn_collect_released` (schedule it where the volume is, see 0.36.0) or
   by the repeated request, and the receipt follows.
8. **What an operator sees while an erasure waits.** Over events stapel-gdpr shows
   `media:Timeout` for the section and nothing more: `gdpr.section.erased` has no
   field for a reason. The reason is in this service: `cdn_probe_storage` in the
   container that consumes the events, and its log, one ERROR per object with
   `storage_not_verified`. In one process with stapel-gdpr the section shows
   `media:StorageNotVerified`.
9. **Once, on every host that erased accounts with an earlier version:** look for
   directories without a row, in a process that passes the probe.
   `manage.py cdn_audit_orphans` prints `rowless` (directories), `rowless_files`,
   `rowless_bytes` and names the first 20; it deletes nothing. Then
   `manage.py cdn_audit_orphans --delete-rowless --sole-database`. "Without a row"
   means in this database, so:
   - **not where another database uses the same volume.** Its files have no row here.
     `--sole-database` is always required and states that no other database uses the
     volume, a cloned database (a staging copy, for example) included;
   - **not on a database older than the files**, restored from a backup. Refused when
     more than half of all `<type>/<hash>` directories have no row;
     `--allow-majority` overrides. A smaller gap is not noticed.

   Unnamed files beside a row (`stray_files`) are listed by name and never deleted.
10. **What `cdn_drop_source_location --apply` of 0.36.0 removed**, and cannot be
    restored: from every stored copy (`Image.source_metadata`) it visited, with or
    without a location, the whole XMP packet, PNG and GIF text chunks that embed
    another block or mention a position, the maker note, and every EXIF tag that is
    an embedded block, a dump of bytes, or mentions a position. Image files were not
    changed. If you have not run it, run it with this version only.

Good to know: **a replaced avatar is not deleted at once.** Its files wait for
`collect_released`, `RELEASED_TTL_HOURS` after the release (192 hours, 8 days, by
default). `cdn_collect_released --dry-run` counts 0 until then.
`cdn_audit_orphans` never lists them: it covers what was released before 0.36 and
files without a row, and these have one.

### Fixed

- **The row of an object is deleted only after its files are confirmed gone from
  the storage they are served from.** A missing file proves that only where the
  storage is the right one. Otherwise nothing is deleted, the row and the
  erasure stay open with the reason `storage_not_verified`, and no receipt is
  sent. See step 8 for where it shows.
- **`cdn_drop_source_location` removes only the location**: the EXIF GPS directory and
  `GPS*` tags, the GPS and place properties inside an XMP packet or a PNG text
  chunk, text chunks that are such a field themselves (`photoshop:City`), the IPTC
  place fields (city, sub-location, province or state, country code and name, content
  location), and `derived.gps`. The rest of the copy stays byte for byte. It counted
  and changed copies without a location; it no longer does. A location it does
  not remove is counted (`not_removed`) and named by image id: an XMP packet that
  cannot be edited (that copy is left as it is), a raw EXIF, IPTC or XMP
  profile in a PNG text chunk or an EXIF tag, or coordinates in the text of a chunk or
  of an IPTC field.
- **New copies and that command use one definition of a location**
  (`location_fields.names_location`), by namespace and not by prefix. A new copy now
  also drops text chunks called `City`, `Country` and the like.
- `user.merged` is carried out although an interrupted deletion cannot be finished in
  that process: `collect_released` finishes it later.
- `collect_released` sends the receipt of an erasure of which nothing is left and whose
  receipt was not sent.
- The receipt of an erasure that had to wait counts the objects deleted meanwhile
  in `objects_removed`; it said 0.
- The log line of a completed erasure names the objects (`image 12`) and their
  number.

### Added

- `manage.py cdn_probe_storage [--json] [--all-trees-mounted | --adopt
  [--assert-serving-volume]]`, without options usable as a health check. It reports the public, the protected and the private tree apart:
  `verified`, `empty`, `unpinned`, `unadopted`, `mismatch`, `unreadable`. With
  `--all-trees-mounted` a tree that holds files is marked even when no row records them.
- `cdn_audit_orphans` counts files without a row on every run, and deletes directories
  without one with `--delete-rowless --sole-database` only (and `--allow-majority`).
  `removed` includes them, and `dry_run=1` means that nothing was deleted. Its
  summary gained `deletes_deferred`, `rowless*` and `stray_*`.
- `deferred` in the report of `collect_released`, and in its summary line when it is not 0.
- Checks `stapel_cdn.storage.E006`, `W026` and `W027`, see step 1.

### Known limits

- The marker says "the same storage", not "this URL is dead". **A copy of the whole
  volume carries it too**, and a cache in front of the storage is not asked.
- Two processes that both store files on disks of their own have no common served
  storage. The one that holds at least half of a sample of the stored files gets the
  marker; the probe fails in the other.
- **A volume mounted below one of the trees** (`video/`, `private/file/`, one image type)
  is not looked at: a process without that mount confirms its files as gone. Mount the
  same set everywhere.
- Databases that share a volume share the files of identical content: an object deleted
  by one is gone for the other. Give each its own `MEDIA_ROOT`.
- Nothing detects that another database uses the volume, a cloned one included:
  `--sole-database` is the operator's word.
- A test suite that keeps `MEDIA_ROOT` between runs and commits (`TransactionTestCase`)
  meets the marker of the run before, `unadopted`, and so does a test after one that
  committed, once the database was flushed between them. Use a temporary `MEDIA_ROOT` per
  test.
- **A tree without a marker can be marked in the wrong place** when step 4 was skipped:
  a process without the `protected/` volume that stores a new watermarked image finds
  that original in its own directory and marks it. It then confirms erasures of images
  whose clean copies are on the volume. The rows cannot tell this from a host whose
  older images were watermarked without clean copies. Once `protected/` has its marker,
  that process keeps every image that has files there.
- Clean copies are recorded by the `watermarked` entries of `variants_meta`. Copies that
  an earlier version left without such an entry (a rendering that was interrupted, or
  repeated without the watermark where `protected/` was not mounted) are known only to
  the run of step 4 with `--all-trees-mounted`, which marks the tree they are in.
  Nothing else marks a tree for them. Where that tree is mounted read-only, the run
  says `unreadable`: it cannot write the marker.
- Files moved without the marker (a copy that skips dot files) hold every deletion
  until `cdn_probe_storage --adopt` has run where they are now.
- `Video.original` in a default storage without local paths is confirmed when it was
  seen before the delete, or against a marker written there. Tested with an
  in-memory storage; no object store was tested. Files without a row are looked
  for under `MEDIA_ROOT` only.
- The answer over events carries no reason: the event `gdpr.section.erased` has no
  field for it, so stapel-gdpr shows `media:Timeout`.
- `cdn_audit_orphans` asks four tables without an index for each directory without a
  row; use `--limit` and `--time-budget`.
- `cdn_drop_source_location` does not examine the maker note or free text, which may
  name a place in words.

## [0.36.0] - 2026-12-24

Minor. **Files are deleted that were kept before, and an account erasure is
reported as done later than before.** Migrations `0015_released_media` and
`0016_released_media_indexes` (expand-only). Read *Upgrade*.

What is deleted now:

| Event | Deleted | When |
|---|---|---|
| the last reference to an object is released (a message deleted, a photo replaced) | row, original, renditions | `RELEASED_TTL_HOURS` (8 days) later, by `collect_released`, **which the host has to schedule** |
| an account is erased and something still references its upload | row, original, renditions | when the last reference is released, without any schedule |
| an account is erased and another account uploaded the same bytes | the erased account's row, and its file when it has a name of its own | at once |

Media that nothing ever claimed is not touched by any of this.

### Fixed

- **A file outlived the erasure of the account that uploaded it.** Erasure
  deleted only unreferenced uploads. A file sent in a message was still
  referenced when the media owner was asked, so it was left without an owner,
  with its name and all its bytes, and nothing deleted it when the message
  went. It is now marked (`ErasedUpload`) and deleted after the commit that
  releases its last reference.
- **The `media` part of an erasure said done while those files existed.** The
  receipt is now sent when no object of the account is left, asked of the
  database after the deletions, uploads that landed meanwhile included. Until
  then the part stays open: no receipt over comm (it follows by itself when the
  last file goes), and in process
  `CDNGDPRProvider.delete` raises `MediaStillReferenced`, a subclass of
  `MediaErasureIncomplete`, naming the holders.
- **No file is deleted inside a transaction whose rollback could bring back a row in
  use.** Core
  runs an erasure in a transaction of its own; when that was rolled back (a
  deadlock, a file that could not be deleted) the row came back and its file
  did not. Files now go after the commit, and the receipt after the files. A
  deletion first commits `deleting_since` on the row, and from there on no claim
  and no upload uses it.
- **A claim that lands while a recording or a workspace is erased is kept**, and
  so is its file. The references were edited on a row read without a lock.
- **`user.merged` keeps a file nothing ever claimed out of the collection**, also
  when the other account's copy is held at the merge and released later.
- A new claim is not recorded on an erased account's row when somebody else has a
  row over the same bytes, so it no longer keeps that erasure open.
- **A deleted original is checked to be gone.** A storage whose `delete` neither
  deletes nor raises no longer counts as erased.
- **Two uploads of the same bytes under two names left a file behind.** They are
  two files in one directory; deleting the first row kept its file for good.
- **Deleting a row never deletes a file another row is served from**, in any
  model and under any spelling, also when a host has rows of its own inside
  the directory of a group.
- Erasing an account whose upload has an ownerless row over the same bytes no
  longer fails on `cdn_*_hash_service_unique`.
- A released reference is removed from every row over the same bytes that
  records it; one left on a second row kept the file forever.
- An upload answered with a stored row that is waiting for collection restarts
  its grace period, and is stored anew when the row has just been deleted.

### Changed

- **The retained metadata copy no longer holds the location**
  (`Image.source_metadata`): the EXIF GPS directory, tags and comments that
  embed another metadata block or mention a position, the maker note and every
  other dump of bytes, the whole XMP packet
  (its size is kept), the IPTC datasets 26, 27, 90, 92, 95, 100 and 101, and
  `derived.gps`. Camera, capture time and its UTC offset, author, title and
  caption stay. `STAPEL_CDN["PRESERVE_SOURCE_LOCATION"] = True` keeps the full
  copy. This holds for `cdn_strip_location_metadata` too: **the coordinates of
  an old original are gone once it has run.**
- The counts of an account's receipt gained `objects_retained`.
- `erasure.erase(...)` returns `None` while something is left. Inside a caller's
  transaction that is always so when there is something to delete: the files go
  after its commit. (The transaction of Django's `TestCase` does not count.)
- `checks.W013` is silent when `collect_released` is scheduled, and its hint names
  that entry instead of the sweep.

### Added

- `released_at` on the four media models: when the last reference was released;
  NULL while something holds the object and on one nothing ever claimed. Not in
  any API answer. `deleting_since`, likewise: the deletion has started.
  `uncollectable_since`: see Known limits.
- `collection.collect_released`, the task of that name,
  `tasks.get_cdn_collect_beat_schedule()`, `manage.py cdn_collect_released`.
- `manage.py cdn_audit_orphans`: files released before this version. Dry run
  unless `--apply --created-at-is-upload-time`.
- `manage.py cdn_drop_source_location`: removes the location from copies stored
  before this version. Dry run unless `--apply`.
- Settings `RELEASED_TTL_HOURS`, `COLLECT_RELEASED_SCHEDULE`,
  `ERASURE_RETAINED_REFS`, `PRESERVE_SOURCE_LOCATION`.
- Checks (Warnings): `stapel_cdn.tasks.W023`, beat runs and nothing deletes
  released media; `stapel_cdn.images.W024`, the location is kept in the
  database; `stapel_cdn.erasure.W025`, an `ERASURE_RETAINED_REFS` entry that
  matches nothing.

### Upgrade

1. **MANDATORY, before anything below deletes: run `manage.py cdn_claims_sync`
   (the full scan) in every service that holds media.** A file in use whose claim
   was lost looks released, and the steps below delete released files. Go on
   only when a second run reports `added: 0` everywhere. **`unmeasured` is not
   `added: 0`**: the command prints it where the service cannot reach the
   `cdn.refs_sync` Function, and then nothing was checked. Do not schedule the
   collection, and do not run step 5, until every service reports a measured
   result.
2. **Migrate before the new code runs.** Both migrations are expand-only and the
   previous version works on the new schema. `0015` adds nullable columns
   without a default and three tables (no rewrite; `ACCESS EXCLUSIVE` for the
   catalogue change, so set a `lock_timeout` on a busy database). `0016` builds
   four partial indexes, `CONCURRENTLY` on PostgreSQL, and can be rerun after an
   interruption. With 300,000 images and 300,000 files on a local PostgreSQL:
   0.1 s each. To go back, deploy the old code first; the migrations may
   stay.
3. **Only once EVERY process runs this version, schedule the collection, and only
   it.** The same goes for step 5's `--apply`. A process of the previous version
   does not see that a deletion has started and can claim such a file; the
   reference then survives and the file may not. An erasure that is interrupted
   during the roll-out has the same exposure, and no setting avoids it. When this
   version meets such a row it keeps it, and logs an ERROR with the row's id if the
   original is gone. Add `**get_cdn_collect_beat_schedule()`
   to your `CELERY_BEAT_SCHEDULE`, or run `manage.py cdn_collect_released` from
   cron (`--dry-run` counts first). **Do not add `get_cdn_beat_schedule()` for
   this.** That one schedules `retry_unprocessed` and **`sweep_unclaimed`** (and
   `purge_source_metadata` when `SOURCE_METADATA_RETENTION_DAYS` is set), and the
   sweep deletes every upload **without a claim** after `UNCLAIMED_TTL_HOURS`
   (48 h), files older than claims included. The sweep is a separate decision,
   for hosts where every holder sends claims. For the retry alone take
   `get_cdn_beat_schedule()["cdn-retry-unprocessed-images"]`. A host that already
   runs the sweep needs no collection: the sweep takes released files too. Pause
   it during the roll-out, for the reason above.
4. **`cdn_strip_location_metadata` now destroys the coordinates of old originals
   for good.** It re-encodes the original, and the copy it keeps in
   `Image.source_metadata` no longer holds the location. A host that needs the
   coordinates sets `PRESERVE_SOURCE_LOCATION = True` **before** it deploys, and
   before any run of the command.
5. **When every process runs this version**, `manage.py cdn_audit_orphans`: files
   released earlier, including those of accounts erased earlier. Step 3 does not
   find them, nor what the old code released during the rollout. The command
   infers a release from a reference clock more than an hour younger than
   `created_at`. **A host that wrote `created_at` itself (an import that kept the
   original dates) breaks that inference: never-claimed files look released, and
   `--apply` deletes them.** `--apply` therefore needs
   `--created-at-is-upload-time`, by which you state that no row was imported
   that way. If some were, do not apply.
6. **`manage.py cdn_drop_source_location --apply`**: existing copies keep their
   coordinates until it has run.
7. **Expect erasures to stay open while a holder keeps a reference**, and plan
   for the one that never lets go:
   - the closure stays `deleting` with `erasure_last_error`
     `media:MediaStillReferenced`. After the 10th attempt it is stuck and is not
     retried. In a monolith the account's identity row is not erased either
     until `media` is done;
   - which holder it is: the CDN logs a warning with every attempt (`held by
     chat/message (2)`), and `ErasedUpload` names the rows (`kind`, `object_id`),
     whose `refs` name the content (`<service>/<entity_type>/<id>`);
   - have the holder release the reference (delete the content, or save it
     without the file). The CDN then deletes the file at once. **A stuck closure
     does not resume by itself: run `manage.py gdpr_stuck_erasures --redrive <id>`;**
   - a holder that keeps files on purpose (a workspace logo) goes in
     `ERASURE_RETAINED_REFS`, before the first such erasure.

### Known limits

- The CDN knows references, not content. A holder that never claims a file, or
  keeps a claim after its content is gone, is invisible to it.
- Files that an account erased before this version left behind and that are
  still referenced have no mark: they go by the grace period once released.
- A user deleted directly (admin, `user.delete()`) is not an erasure: private
  fields are cleared, the files stay until released and collected. Deleting a
  media row in the admin still leaves its files.
- A deletion that is interrupted (the connection breaks, a file cannot be
  removed) leaves its row with `deleting_since` set, possibly without files. The
  next `collect_released`, `sweep_unclaimed` or erasure finishes it. Until then
  the object counts as gone: a claim answers "not found" and the same bytes
  uploaded again are stored anew; that upload fails while the old file cannot be
  removed.
- **If the row of `cdn_erasure_salt` is lost while an erasure is open**, no erasure
  is answered any more (`ErasureSaltMissing`), because its files could not be
  found again. Restore that row (id 1) from a backup. Without a backup: open
  erasures still complete when their files are released, so have the holders in
  `ErasedUpload` (`kind`, `object_id`) release them. Marks on files kept by an
  `ERASURE_RETAINED_REFS` holder do not go that way; delete those `ErasedUpload`
  rows by hand. When it and `PendingErasure` are both empty, a new salt is
  created and the refused erasures can be asked for again.
- **Some rows are kept until their owner is erased** (`uncollectable_since` set).
  When `user.merged`, an erasure or `retype_images` moves references onto a row
  over the same bytes, or folds two such rows, and nothing ever claimed one of
  them, somebody may use the bytes without a claim. No release makes such a row
  collectable: `collect_released`, `cdn_audit_orphans` and `sweep_unclaimed` leave
  it. The erasure of a recording or a workspace removes its references and leaves
  the file.
- When `user.merged` folds two rows over the same bytes, a file the guest had
  under another name stays on disk without a row.
- While an erasure is open, `PendingErasure` holds the account id next to its
  salted name; the row is deleted with the receipt.
- Before a deletion the library looks for other rows served from the same files.
  `original` has no index, so this scans the media tables, once a minute in a
  run and once for a single deletion (60 to 90 ms at 600,000 rows).
- Tested on a local disk, SQLite and PostgreSQL. Renditions are deleted under
  `MEDIA_ROOT`; no object store was tested.

## [0.35.2] - 2026-12-24

Patch. **Migrations `0013_location_strip_marks` and
`0014_location_strip_queue_indexes`** (expand-only, see *Upgrade*). The command
`cdn_strip_location_metadata` is now incremental: it visits only what it has
not judged yet, and it is a background command, not a bootstrap step.

### Fixed

- **A stopped `cdn_strip_location_metadata` can always be finished by running
  it again.** It deleted an image's renditions before rendering new ones, so a
  run stopped in between could leave a clean original without previews, and the
  next run judged the group done. It also left the previous file next to a
  converted original (HEIC to JPEG) when stopped right after the commit, and
  the old size and dimensions on the row when stopped right before it. Now
  renditions are written over the old ones, so their URLs keep answering;
  missing or half-written renditions, files with metadata that no row points
  at in the group's own directory, and rows that do not describe their file
  are all work for the next run; and a re-encoded original is inspected before
  it replaces anything.
- **The command deletes only what is the group's.** Before any delete it checks
  that no media row of any group points at the file, under any spelling: on a
  case-insensitive volume an original stored as `IMG.JPG` and rewritten as
  `IMG.jpg` is one file, which 0.35.1 deleted for images. Temporary files and images
  with metadata that no row points at are deleted only in the group's own
  directory (`<type>/<hash>/` and its protected and private forms); in any
  other directory they are left alone. A converted original (`x.heic` to
  `x.jpg`) is not written over another stored file: the group fails, is counted
  and stays as it was. An upload that would do so is refused with
  `error.400.image_not_sanitizable`.
- **Images uploaded as generic files are re-encoded without metadata.**
  `POST /upload/file/` and `File.save()` stored them as received. The bytes
  decide, not the name or the declared type: JPEG, PNG, WebP, GIF and
  HEIC/HEIF/AVIF go through the same sanitiser as image uploads, at full
  resolution and without a byte budget. Name, extension and `mime_type` follow
  the stored bytes when they did not describe them (`photo.heic` becomes
  `photo.jpg`). The command covers stored `File` rows too.
- **An upload is never answered with a stored original nobody has judged.**
  Bytes the caller already had stored before 0.34 were answered with that row,
  whose original still carried its metadata. The upload now replaces that
  original with the sanitised one and queues its renditions, on all image
  routes, `/upload/file/` and `cdn.import_from_url`. The answer is unchanged
  (200, the same row).
- Writing an original with `STRIP_LOCATION_METADATA` off clears the marks of the
  other rows over the same bytes, because they share the file; so does
  `retype_images` when it moves an unjudged original.
- A new file saved over an existing `Image` or `File` row (the admin change
  form) is sanitised like a first upload; it was stored as sent.

### Added

- `Image.location_stripped_at` / `File.location_stripped_at`: when the stored
  original was known to carry no metadata, NULL while nobody has judged it. New
  uploads are stored with it set. `location_strip_attempted_at`: when the
  command last started on the row. It is also a claim: for one hour every other
  run skips a group that was started and not finished. Neither is in any API
  answer.
- `cdn_strip_location_metadata` options: `--all` (every group, longest
  unvisited first), `--limit N`, `--time-budget SECONDS`, `--only
  images|files`, `--fail-on-error` (non-zero exit when a group failed; without
  it the exit code stays 0). `--dry-run` reports the same counts and writes
  nothing, marks included.
- The command's last stdout line is stable, on one line, and carries counts
  only: `cdn_strip_location_metadata summary: groups=3 stripped=1 clean=1
  repaired=0 failed=1 skipped=0 remaining=1 dry_run=0`. `remaining` is the
  number of groups still not judged. Error lines no longer contain file names.

### Changed

- The command decodes, re-encodes and renders with no transaction open and no
  lock held. It takes `SELECT ... FOR UPDATE` on the rows of one group (one
  stored blob) for the moment it claims the group, copies or deletes files and
  updates the rows; that delays an upload of the same bytes, a reference sync
  or a delete of those rows, and nothing else. Two runs at the same time share
  the work. A group whose run was killed is taken up again an hour later; one
  that failed, by the next run.
- While an image's renditions are rendered again its rows report
  `variants_status: "pending"`; the files stay in place. The command renders
  only when a rendition is dirty, unreadable or missing, or the image was
  never processed. `media_processed` is sent for every image it renders.
- A generic file whose bytes are an image that cannot be re-encoded is refused
  the way the image routes refuse it (`error.400.image_not_sanitizable`,
  `error.400.image_too_many_pixels`, `error.503.image_decoder_unavailable`,
  `error.503.image_sanitizer_busy`). A client of `/upload/file/` can see these
  codes for the first time.

### What the guarantee covers

With `STRIP_LOCATION_METADATA` on, no original written through this library's
upload routes, its import function or `Image.save()` / `File.save()` keeps
metadata if its bytes are JPEG, PNG, WebP, GIF, HEIC, HEIF or AVIF. **Everything
else is stored as received**: documents and archives (a photo inside a PDF,
DOCX or ZIP keeps its metadata), TIFF, JPEG XL and other image formats sent as
generic files, videos and audio recordings, whose containers can carry a
location too. Files stored earlier are covered once the command has judged
them (`remaining=0`). A file written around these paths
(`QuerySet.update(original=...)`, a copy into `MEDIA_ROOT`) is not seen; run
the command with `--all` after such a change.

### Upgrade

- **`0013`** adds two nullable columns without a default to `cdn_image` and
  `cdn_file`. On PostgreSQL no table is rewritten; it takes `ACCESS EXCLUSIVE`
  on both tables for a catalogue change (milliseconds), but it waits for
  transactions already using them, and other queries wait behind it. Set a
  `lock_timeout` on a busy database.
- **`0014`** builds one partial index per table with `CREATE INDEX
  CONCURRENTLY`, outside a transaction: reads, uploads and updates continue. An
  interrupted build is dropped and started over when the migration runs again.
- Safe for a rolling deploy: rows written by 0.35.1 get NULL and are judged by
  the next run. Rolling back needs no reverse migration.
- **The first run is a full pass.** No existing row has a mark. A group costs
  one decoder process per stored file, up to 17 for an image with the default
  tiers: 3 to 4 seconds per image on a workstation, about 9 measured on a
  small host, clean or not, so 1000 images take one to 2.5 hours. A stored
  document costs one read. Later runs visit only what is new and unjudged,
  normally nothing.
- **Dirty originals are replaced in place and the received bytes are not
  kept.** This now includes images stored as generic files. Run `--dry-run`
  first, take a backup if you need those bytes, or start with `--only images`.
- **By default the command keeps a copy of what it removes.** Before an original
  is stripped, its metadata, coordinates included, is written to
  `Image.source_metadata` for image rows that have an owner, are within
  `SOURCE_METADATA_RETENTION_DAYS` (unset by default: no limit) and hold none
  yet. `File` rows keep none. To keep no copy, set
  `PRESERVE_SOURCE_METADATA=False` **before** the run. That setting only stops
  new copies: the ones already stored stay until the image is deleted, its
  owner is erased or the retention period ends. To clear them, set
  `SOURCE_METADATA_RETENTION_DAYS` and run `manage.py cdn_purge_source_metadata`
  (rows older than that many days), or clear every row with
  `Image.objects.filter(source_metadata__isnull=False).update(source_metadata=None)`,
  which also drops the source address recorded for imported images.
- **An animated PNG is stored as its first frame only**, when it is uploaded as a
  generic file (image routes already did this) and when the command cleans a
  stored one that carries metadata; the other frames cannot be restored. A
  stored animated PNG without metadata is not touched. Animated GIF and WebP
  keep their frames (GIF where libvips can write GIF, otherwise the first one).
- **`remaining` may not reach 0 by itself.** A stored image that cannot be
  decoded, one whose converted name is taken, and a row whose file is missing
  stay in it until the file is repaired or the row is deleted.
- In a directory shared by several groups, a run stopped between the commit and
  the delete of a converted original leaves the previous file behind. Later runs
  do not remove it; delete it by hand.
- On a volume that also treats different Unicode forms of a name as one file, a
  row of another group that names a file in the same directory in another form
  is not recognised by the check before a delete. Volumes that differ only in
  letter case are covered.

### What a host has to do

1. Run the migrations.
2. Take `cdn_strip_location_metadata` out of any step the web process waits for
   (entrypoint, bootstrap, release phase).
3. Decide on `PRESERVE_SOURCE_METADATA` before the first run (see *Upgrade*).
4. Run it as a one-off after the deploy, or on a schedule until `remaining` is 0
   or holds only groups that fail or are skipped every time, for example
   `manage.py cdn_strip_location_metadata --time-budget 1500 --fail-on-error`
   every 30 minutes. It needs the media volume and libvips. A group that keeps
   failing is retried after those never tried and stays in `remaining`; with
   `--all --limit` at short intervals it can come up again before groups visited
   within the last hour.
5. If a script parses the output, read the `summary:` line.

## [0.35.1] - 2026-12-23

### Fixed

- **New uploads no longer wait behind repeated renders of finished images.**
  `retry_unprocessed` cannot tell a lost message from one still queued, so
  once a backlog was older than 5 minutes every run re-queued all of it, and
  `generate_thumbnails` / `generate_previews` rendered the full ladder again
  for images already done. An image of any type uploaded meanwhile stayed
  `is_processed=False` with its variant URLs answering 404. Both tasks now
  return without rendering when their result exists: previews when
  `is_processed` is set, thumbnails when `variants_meta` holds every
  configured tier.
- Thumbnail and preview passes running at the same time no longer overwrite
  each other's `variants_meta` entries and `processing_log` lines.

### Behaviour changes

- **Calling `generate_thumbnails` or `generate_previews` directly on a finished
  image is a no-op**; it used to render again. To force a re-render, run
  `manage.py regenerate_media`, use the admin action, or before sending the
  tasks reset `is_processed` (previews) and drop the `branch: null` entries of
  `variants_meta` (thumbnails).

### Added

- **New system check W022** (`stapel_cdn.tasks.W022`, a Warning):
  `CELERY_BEAT_SCHEDULE` has entries but none for `retry_unprocessed`. It
  fails `manage.py check --fail-level WARNING`. Fix it by adding the entry
  `"cdn-retry-unprocessed-images": {"task": "stapel_cdn.tasks.retry_unprocessed",
  "schedule": crontab(minute="*/5")}`, or, if the retry is scheduled outside
  `CELERY_BEAT_SCHEDULE`, silence it with
  `SILENCED_SYSTEM_CHECKS = ["stapel_cdn.tasks.W022"]`. It stays silent with
  django-celery-beat, whose schedule it cannot read; a scheduler given only on
  the beat command line is not detected, so silence the check there. W013 (the
  unclaimed-media sweep) is unchanged.

### Known limits

- Two workers that hold duplicate messages for one image at the same moment
  still both render it, as before. Only duplicates that arrive after the
  result exists are skipped; idempotency under parallel workers arrives with a
  lease in 0.37.0.
- If only the thumbnail message is lost and previews succeed,
  `retry_unprocessed` does not notice: it selects by `is_processed`, which the
  previews task sets. `manage.py regenerate_media --ids <id>` repairs the row.
- The admin "Regenerate variants" action can be lost when a render of the same
  image is already running: that render finishes, marks the image done, and
  the queued regeneration returns as a no-op: `processing_log` shows no new
  render after the action. Run the action again.

## [0.35.0] - 2026-12-17

**Behaviour change: stored originals are downscaled to 24 MP by default.** An
upload larger than `MAX_STORED_PIXELS` (default `24_000_000`, i.e. 6000x4000)
is stored downscaled, and the row's `original_width` / `original_height` /
`original_size` report the stored, smaller file — a 48 MP phone photo is kept
at about 24 MP. The bytes of the upload are not kept anywhere. Set
`MAX_STORED_PIXELS=0` (env or `STAPEL_CDN`) to keep full resolution;
`MAX_STORED_IMAGE_SIZE` (default `MAX_IMAGE_SIZE`) can still shrink an image
that does not fit it (see *Changed*). Already stored originals are not
touched by the upgrade, and `cdn_strip_location_metadata` keeps their
resolution unless asked otherwise.

Minor. **Migration `0012_image_source_metadata`** (expand-only: two nullable
JSON columns and one Meta permission; an INSERT from 0.34 omits the columns
and gets NULL, so it is safe for a rolling deploy). New dependency `pydantic>=2.6,<3`
(the boundary for attacker-written metadata). New settings
`PRESERVE_SOURCE_METADATA`, `SOURCE_METADATA_RETENTION_DAYS`,
`SOURCE_METADATA_PURGE_SCHEDULE`, `MAX_STORED_PIXELS`, `MAX_STORED_IMAGE_SIZE`,
`IMPORT_SANITIZE_QUEUE_WAIT_S`, `IMPORT_DEADLINE_S`; new command
`cdn_purge_source_metadata`, task `tasks.purge_source_metadata`, check
`tasks.W021` (W020 is not used: 0.34.1 shipped `images.E020`); new error key `error.400.image_too_many_pixels`
(`docs/errors.json`, `docs/schema.v2.json`); `docs/schema.json` changes only in
the upload field's description (`hif`). Pre-1.0 minor: behaviour changes, see
*Changed*.

### Added — the original metadata of an upload, for operators only

- **`Image.source_metadata`.** Since 0.34 the re-encode drops every metadata
  byte from the stored file; the same sanitiser child now also reads what the
  upload carried — every EXIF (incl. GPS), XMP and IPTC field libvips exposes
  — into JSON bounded to 64 KiB, with binary values (MakerNote, embedded
  thumbnails, the raw EXIF block) replaced by `{"omitted": "<n> bytes"}`,
  strings made valid UTF-8 without NUL, control characters, bidi overrides /
  isolates or line separators (PostgreSQL JSONB takes them, the admin shows
  them as they read), and derived keys when present: `derived.gps` (decimal
  `lat`/`lon`/`alt`, from EXIF or XMP), `derived.captured_at` (only a real
  calendar date; an impossible one is dropped), `derived.camera`. A failure to
  read the metadata never refuses the image: the row then has none, with a
  WARNING. The parent validates it with pydantic
  (`stapel_cdn.source_metadata.SourceMetadata`, `extra="forbid"`, bounded
  depth and sizes); a document that does not validate is dropped with a
  WARNING and the upload proceeds. EXIF is never parsed in the web process.
  Written once at upload, never copied into variants. `{"v": 1}` means
  captured and empty; NULL means not captured.
- **Never served.** Not in any serializer, describe snapshot, comm Function,
  contract document or stored file. `Image.PRIVATE_FIELDS` names it, and
  `tests/test_source_metadata.py` walks every serializer class of the package,
  every URL (GET and POST, as owner and as superuser), every `cdn.*` comm
  Function and every stored file for a sentinel planted in a real upload's
  EXIF/XMP/IPTC (with an inversion test proving the walker catches a leak).
- **Admin, behind a permission.** The image change page renders it read-only
  and escaped, only for holders of the new permission
  `cdn.view_image_source_metadata` (superusers implicitly; plain staff do not
  see it). A "location in source metadata" list filter appears for the same
  users; the field is not searchable. Each view goes to stapel-core's existing
  access-audit seam (`STAPEL_ACCESS["AUDIT_SINK"]`, stream `AUDIT_STREAM`,
  then `NOTIFY`) as `cdn.source_metadata_viewed` `{user_id, image_id,
  file_hash, has_location}`, each use of the filter as
  `cdn.source_metadata_filtered` `{user_id, filter, value}`, best-effort like
  core's own access events, plus an INFO log line.
- **No other admin path reads it.** Every cdn `ModelAdmin` refuses (400) any
  changelist lookup, `_to_field`, ordering, sort column, search field and list
  filter that names a `PRIVATE_FIELDS` column — for every user, superusers
  included (`admin.PrivateFieldsAdminMixin`). Before this, a staff user with
  only `cdn.view_image` could filter the list by
  `?source_metadata__exif__ifd3-GPSLatitude__startswith=…` and read the value
  out one character at a time, unaudited. `tests/test_admin_private_fields.py`
  walks every model with `PRIVATE_FIELDS` as plain staff, as a permission
  holder and as a superuser, and requires that no such parameter changes the
  rows (with an inversion proving the walk finds the oracle).
- **Who holds it.** Only a row with an owner (`uploaded_by`) keeps what the
  file carried — the owner's erasure is what clears it. A row without one (a
  service-pool object, an imported avatar, a row whose owner was erased)
  keeps at most the `import` provenance block (`source_metadata.for_row`, in
  `Image.save`).
- **Deleting a user directly clears it first.** `Image.uploaded_by` is
  `SET_NULL`, and deleting a user outside the GDPR protocol (admin "delete
  user", `user.delete()`, a queryset `delete()`) bypasses the providers: the
  row survived ownerless with its full EXIF/GPS, out of reach of any later
  erasure. A `pre_delete` receiver on the user model and its proxies
  (`erasure.clear_private_fields_on_user_delete`, connected per class so other
  models keep fast deletes) clears every `PRIVATE_FIELDS` column on that
  user's media rows (all four media models are walked) inside the delete's
  transaction. Not covered: raw SQL and `QuerySet._raw_delete()`, which send
  no signal; call `erasure.clear_private_fields_of_owner(user_id)` first.
- **Retention / GDPR.** Kept while the image exists by default;
  `SOURCE_METADATA_RETENTION_DAYS` (default `None`) clears it on rows older
  than that many days — `tasks.purge_source_metadata` (a beat entry from
  `get_cdn_beat_schedule()` once the setting is set, cadence
  `SOURCE_METADATA_PURGE_SCHEDULE`, default daily 03:17; `checks.W021` warns
  when this process runs beat without it) or `manage.py
  cdn_purge_source_metadata [--dry-run]`. Deleted with the row (image
  deletion, `file` and entity erasure, the unclaimed sweep). Account erasure
  clears it on the rows that are kept because other content still references
  them. The subject's own GDPR export (`CDNGDPRProvider.export` /
  `export_to_staging`) includes it.
- **`Image.reencode_report`**: what the sanitiser did — source and stored
  format/size/bytes, the quality used, whether it downscaled, every attempt.
  Not personal data; shown to every admin user.
- **`cdn_strip_location_metadata` captures before it strips.** For each dirty
  original it first writes the metadata into rows that have none, in its own
  committed transaction, so a failure later in the group cannot lose it; a
  row that already holds metadata is never overwritten; re-runs are
  idempotent. Only rows with an owner and inside the retention window are
  captured. `--dry-run` reports how many rows would be captured. The
  rewritten originals keep their resolution (one encode, JPEG q95 / lossless,
  no byte budget); `--apply-stored-size-policy` applies `MAX_STORED_PIXELS` /
  `MAX_STORED_IMAGE_SIZE` to them as to new uploads.
- **Provider avatars record where they came from, and nothing else.**
  `cdn.import_from_url` stores `{"v": 1, "import": {host, final_host,
  content_type, redirects}}` (hosts, never the URL: provider URLs carry signed
  query strings). The avatar's own EXIF/XMP/IPTC is not read: the row belongs
  to no account, so no erasure could reach it.

### Changed — behaviour notes

- **`PRESERVE_SOURCE_METADATA` defaults to `True`** (env
  `PRESERVE_SOURCE_METADATA=false` turns it off): from this release every new
  owned image row holds the location its upload carried, readable by
  superusers and by holders of `cdn.view_image_source_metadata`, for as long
  as the image exists unless `SOURCE_METADATA_RETENTION_DAYS` is set. Turn it
  off where operators must not hold it. Effective only with
  `STRIP_LOCATION_METADATA` on.
- **A valid image that passed the input cap is no longer refused for the size
  of the re-encode.** 0.34.0 held the re-encoded original to `MAX_IMAGE_SIZE`;
  a 48 MP phone photo became an 11-13 MB JPEG and was refused with 413.
  Now `MAX_IMAGE_SIZE` applies to the uploaded bytes only. Originals over
  `MAX_STORED_PIXELS` (default 24 MP, i.e. 6000x4000; env override; `0`/`none`
  disables) are downscaled in the child (EXIF orientation applied first,
  lanczos3, shrink-on-load for JPEG). Over `MAX_STORED_IMAGE_SIZE` (default
  `None` = `MAX_IMAGE_SIZE`): lossy stills (JPEG, HEIC/AVIF -> JPEG, lossy
  WebP) step quality 95 -> 90 -> 85 -> 80, lossless stills (PNG, lossless
  WebP) are re-encoded at maximum compression (zlib 9 with every PNG row
  filter / WebP effort 6), a lossless WebP then steps down the lossy ladder
  (see below); then a still is downscaled in at most 3 steps.
  Animated images are never resized: an animated lossy WebP steps through the
  quality ladder, an animated lossless WebP gets the maximum-compression
  encode and then the ladder, an animated GIF one encode. The loop stops at 60 % of
  `SANITIZE_TIMEOUT_S`. `413 error.413.file_too_large` is answered for what is
  still over the budget after that — an animated GIF or WebP too large for it
  even at quality 80 / maximum compression, a still that three downscale
  steps (each at least x0.5 per side) do not bring under it, or a still the
  time budget cut short — logged at WARNING with dimensions and every attempt. Lossless WebP
  is now recognised from its chunks (every frame `VP8L`), not from the first
  64 bytes: an extended (`VP8X`) lossless still and an all-lossless animation
  stay lossless.
- **Pixel cap has its own answer.** An image over `MAX_IMAGE_PIXELS` (the
  decompression-bomb cap, unchanged, still read from the header before any
  decode) answers `400 error.400.image_too_many_pixels` with `width`, `height`,
  `max`, instead of a silent `error.400.invalid_format`; the same key when the
  child hits the cap. Every image upload refusal (size, extension, format,
  pixel cap, sanitiser) now logs one WARNING with its reason.
- **`.hif` / `.heif` are accepted wherever `.heic` is**
  (`decoders.allowed_image_extensions()`): a camera's `.hif` HEIF was refused
  with `error.400.file_type_not_allowed`. The bytes decide the format; the
  allowlist only widens.
- **`cdn.import_from_url`** (provider avatars at sign-in): accepts a generic or
  missing `Content-Type` (`application/octet-stream`, `binary/octet-stream`,
  none) — the magic bytes and a full decode decide, as before; waits
  `IMPORT_SANITIZE_QUEUE_WAIT_S` (default 1 s) for a sanitiser slot instead of
  `SANITIZE_QUEUE_WAIT_S` (10 s), then fails with code `sanitizer_busy`; maps
  refusals to `image_too_many_pixels` / `image_too_large` /
  `image_not_sanitizable`; logs every refusal once at WARNING. The whole
  import (fetch + sanitise) runs under `IMPORT_DEADLINE_S` (default 5 s), so
  a slow provider or a slow decode cannot hold a sign-in for the full
  `SANITIZE_TIMEOUT_S`: the deadline is checked between network reads (each
  still bounded by `IMPORT_FROM_URL_TIMEOUT`, so the overrun is at most one
  read), and what is left of it is the sanitiser's timeout and queue wait;
  past it the code is `deadline_exceeded`. New `fetch.fetch_image()` returns
  the bytes with content type and hosts (`fetch_image_bytes` unchanged) and
  takes an optional `deadline`.
- **Lossless WebP falls back to the quality ladder.** A lossless WebP (still
  or every frame of an animation) is re-encoded lossless, then at maximum
  compression, and when both are over `MAX_STORED_IMAGE_SIZE` it steps down
  the lossy ladder (95 -> 90 -> 85 -> 80) before a still is downscaled or an
  animation is refused. Without this, a near-cap animated lossless WebP that
  0.34 stored as lossy quality 95 would have answered 413.
- **An already-optimised PNG at the cap is downscaled, not refused.** libvips
  re-encodes it larger (a palette PNG becomes RGB, an external optimiser's
  gains are lost), at default and at maximum compression, so the stored
  original is a downscaled PNG (`reencode_report.downscaled`). A still that
  three downscale steps (each at least x0.5 per side) do not bring under the
  budget is refused with `413`, logged with every attempt.
- **A sanitiser stopped by the time budget or killed by SIGKILL answers 503,
  not 400.** 0.34.1 answered `400 error.400.image_not_sanitizable` ("re-export
  the file") for a child that hit `SANITIZE_TIMEOUT_S` or was killed by the
  kernel OOM killer; both are capacity, not the file. They now raise
  `geostrip.LocationStripInterrupted` (a `LocationStripUnavailable`), logged
  at WARNING, answered `503 error.503.image_decoder_unavailable` with
  `Retry-After: 5` (`cdn.import_from_url`: `image_decoder_unavailable`, or
  `deadline_exceeded` past the import deadline). SIGSEGV, SIGABRT and SIGBUS
  still blame the file (libvips failing on damaged input).
- **Worker exit codes are one table.** `_sanitize_worker.EXIT_CODES` /
  `geostrip.EXIT_MEANINGS`: 0 ok, 3 refused, 4 no image stack (0.34.1's
  meaning, unchanged), 5 over the pixel cap (`LocationStripTooManyPixels`).
  `tests/test_strip_location.py` pins the table and the uniqueness of every
  `EXIT_*` constant, so a new code cannot reuse a number.
- **Every in-process libvips call passes the after-fork guard.** 0.34.1 guarded
  the variant pipelines only; the video poster (`_write_poster`), the inline
  preview encode, the import-from-URL decode, `decode_dimensions` (upload
  validation, `Image.save`) and the header read in `process_image_async` ran
  libvips unguarded and could still hang in a child forked with live libvips
  threads. One entry now: `decoders.vips()` / `decoders.guarded_pyvips` run
  `forksafety.ensure_usable()` before libvips is touched;
  `tests/test_libvips_entry_points.py` enumerates the package source and
  fails when any other module imports pyvips. In such a child an upload
  answers `503 error.503.image_decoder_unavailable`, `cdn.import_from_url`
  `image_decoder_unavailable`, `Image.save` and `process_image_async` raise
  (no 1x1 placeholder, no queued variants).
- **Fork-hook messages.** The ERROR no longer assumes host code ran libvips at
  import: a process that legitimately runs libvips and forks (`os.fork`, a
  `multiprocessing` pool with the `fork` start method) waits up to
  `forksafety.FORK_WAIT_S` per fork and is told to use `spawn`/`forkserver`.
  Thread detection (the `libvips worker` name in `/proc/self/task/*/comm`) is
  stated as verified on libvips 8.14, 8.16 and 8.18
  (`forksafety.VERIFIED_LIBVIPS`); on Linux with `/proc` unreadable,
  `install()` logs one WARNING that the hook is blind instead of doing nothing.
- The ERROR logged when an image cannot be queued named a
  `manage.py retry_unprocessed` command that does not exist; it now names the
  `tasks.retry_unprocessed` beat entry and `manage.py regenerate_media --ids <id>`.
- A malformed answer from the sanitiser child (missing or bad `ext`/`w`/`h`)
  is a refusal (`error.400.image_not_sanitizable`), not a 500.
- The admin's change form and changelist are rendered while the viewing
  request is known (`ViewerAdminMixin`), so request-aware display columns see
  the viewer.

## [0.34.1] - 2026-12-17

Patch. No migration, no new setting, no new HTTP error key
(`error.503.image_decoder_unavailable` is already in 0.34.0's `docs/errors.json`).
One new result code: `cdn.import_from_url` can now return
`image_decoder_unavailable` (see below). Two 0.34.0 defects.

**Operators still on 0.34.0 (workaround until you upgrade).** Set
`CELERY_SKIP_CHECKS=1` in the Celery worker's own environment (not only the
web service's) and verify it there, for example with `env` inside the worker
container; that stops Celery running the system checks in the prefork parent.
Switching to `--pool=threads` also avoids the fork, but it does not enforce
hard task time limits.

**Operators: after upgrading, restart every Celery worker.** Tasks that hung
under 0.34.0 never finish by themselves: restart the worker (a hung child does
not exit on a warm shutdown, so let the stop timeout kill it), then re-queue
what did not get its variants — `manage.py regenerate_media` for specific
images, or let the `retry_unprocessed` beat entry pick up images still at
`is_processed=False`.

### Fixed — image tasks hung forever in Celery prefork workers

- **Cause.** 0.34.0's boot check W018 decoded a HEIC in-process
  (`geostrip.heic_decodes`). Celery's Django fixup runs the system checks in
  the prefork parent right before it forks the pool, so the parent held idle
  "libvips worker" threads (libvips keeps them ~15 s) when it forked. Each child
  inherited libvips' bookkeeping for threads that do not exist there, and its
  first threaded libvips call (`generate_thumbnails`, `generate_previews`)
  waited on a futex forever. Reproduced with a real prefork worker on linux/arm64
  and linux/amd64 (libvips 8.16), on 2 CPUs and on 18. Whether a child hangs
  depends on libvips' concurrency (the CPU count) and how many idle threads it
  inherits (they drop to 2 about 0.6 s after the last operation and to 0 after
  about 15 s), which is why some workers started cleanly. Not present before
  0.34.0 (import and the E004 loader probe start no threads).
- **Fix at the choke point.** Capability probes never decode in the caller:
  `geostrip.sanitizer_capabilities()` asks the sanitiser child (new `probe` mode
  of `_sanitize_worker`, cached per interpreter); W018 and W019 share that one
  child run. `run_checks()` leaves zero libvips threads and is no slower.
- **Fork safety for hosts.** `ready()` installs `forksafety`'s
  `os.register_at_fork` hook: a fork with live libvips threads (a host ran
  libvips at import or in its own `ready()`, or `gunicorn --preload` loaded such
  code) logs an ERROR and waits until libvips retires them (bounded,
  `forksafety.FORK_WAIT_S`); if they outlive the bound, image work in the child
  raises `forksafety.LibvipsUnusableAfterFork` instead of hanging. Linux only
  (reads `/proc`). libvips cannot be re-initialised in a child
  (`vips_shutdown` + `vips_init` crashes, `vips_concurrency_set(1)` still hangs),
  so waiting is the only remedy that works.
- `tests/test_fork_safety.py` boots like a Celery parent, forks and makes
  variants in the child with `VIPS_CONCURRENCY=2`; red on 0.34.0 (child hung,
  5-6 libvips threads at fork). CI installs `libheif-plugin-libde265` and sets
  `STAPEL_TEST_REQUIRE_HEVC=1`, so the HEIC case cannot skip there.

### Fixed — a missing image stack was reported as the user's bad file

- With pyvips/libvips absent where the sanitiser runs, every image upload
  answered `400 error.400.image_not_sanitizable` ("try re-exporting it"). Now
  only a refusal by the child (exit 3) or a crash on the input (signal) blames the
  file; no pyvips in this interpreter (checked before spawning), no pyvips in
  `SANITIZE_PYTHON` (worker exit 4), a child that cannot start and any other exit
  raise `geostrip.LocationStripUnavailable`, answered
  `503 error.503.image_decoder_unavailable` with an ERROR log naming the cause
  (`cdn.import_from_url`: code `image_decoder_unavailable`).
- `checks.E020` (Error): `STRIP_LOCATION_METADATA` is on and the sanitiser's
  interpreter cannot import the image stack, regardless of
  `ENABLED_SUBMODULES`. W019 no longer returns early when this process has no
  decoder; its text and E001's now say uploads are refused with 503.
- A deployment without libvips sets `STRIP_LOCATION_METADATA: False`;
  `REQUIRE_DECODER: False` alone does not turn the sanitiser off. MODULE.md
  notes it for sibling packages' test suites.

## [0.34.0] — 2026-12-16

Minor. No migration. New setting `STRIP_LOCATION_METADATA` (default `True`), a
new command `cdn_strip_location_metadata`, a new error key
`error.400.image_not_sanitizable` (`docs/errors.json`, `docs/schema.v2.json`);
`docs/schema.json` byte-identical. Pre-1.0 minor: behaviour change, see
*Changed*.

### Added — no geolocation in any downloadable image

- **Originals are re-encoded before they are written.** `Image.save()` replaces
  the pending upload with `geostrip.sanitize_image(bytes)`: libvips decodes
  the image and writes a fresh file carrying pixels and the ICC profile only
  (`keep=icc`), with the EXIF orientation baked into the pixels. No input
  metadata byte is copied, so EXIF/GPS, XMP (any vocabulary), IPTC, Photoshop
  resources, MPF/secondary images, embedded thumbnails and trailers cannot
  survive by construction; the output is read back and refused if any metadata
  field or marker is present. Every upload route goes through `Image.save()`
  (upload endpoints, `cdn.import_from_url`, the admin).
  Output format: JPEG -> JPEG q95, PNG -> PNG (lossless), WebP -> WebP
  (lossless when the source is, else q95), GIF -> GIF with all frames when
  this libvips can write GIF (else a PNG of the first frame),
  HEIC/HEIF/AVIF -> JPEG q95 (alpha flattened on white). The stored
  `file_extension`, `original_size`, `original_width/height` describe the
  stored file; `file_hash` still names the bytes the client sent, so
  `file/exists/` and dedup behave as before.
- **Fail closed.** An image that cannot be decoded or re-encoded, exceeds
  `MAX_IMAGE_PIXELS`, or exceeds the 30 s budget is refused with
  `400 error.400.image_not_sanitizable` (import-from-URL: `ImageImportError`
  code `image_not_sanitizable`); nothing is stored. With the setting on and
  libvips missing every image is refused: set the setting to `False` on a
  passthrough deployment.
- **Decoding runs in a child process** (`_sanitize_worker.py`, wall-clock
  timeout, pixel cap). Fuzzing found libvips aborting the interpreter on
  damaged input (glib "VIPS-WARNING (recursed)"); a crash, hang or memory blow
  now costs one disposable process and refuses the upload. Cost: roughly one
  interpreter start (~0.1 s) per image upload.
- `manage.py cdn_strip_location_metadata [--dry-run]` cleans what was stored
  before 0.34. Per `(type, file_hash)` group, under
  `ownership.lock_sibling_group`: inspect the original and every variant with
  libvips; if any carries metadata, re-render the variants first, then
  atomically replace the original (a HEIC/AVIF original becomes a JPEG, its
  name and `file_extension` updated on every row of the group), then read
  everything back. "Done" means original AND all variants are clean, so a
  crash midway is picked up by the next run. Each group is guarded
  (failures are reported and the sweep continues); `--dry-run` only inspects.
  Idempotent. Prints counts (stripped / already clean / missing / failed /
  rows updated).

- **Bounds and plumbing.** `SANITIZE_TIMEOUT_S` (default 20 s),
  `SANITIZE_MAX_CONCURRENCY` (default 2 per process; exhausted -> retryable
  `503 error.503.image_sanitizer_busy`), `SANITIZE_PYTHON` (set under
  uWSGI/mod_wsgi). The re-encoded output is held to `MAX_IMAGE_SIZE` too
  (`413`). The routes sanitise before the quota check and before the
  sibling-group lock, so a slow decode never holds the lock and quota counts
  the stored size. The child gets a minimal environment, no secrets.
  `checks.W018` warns when HEIC is allowed but this libvips cannot decode
  HEVC. The upload validator still reads headers in the web process (header
  only, as before).
- An upload waits up to `SANITIZE_QUEUE_WAIT_S` (10 s) for a decoder slot before the 503, which carries `Retry-After`. `checks.W019` runs the sanitiser once at boot and warns when the child cannot run. Two identical uploads at once no longer 500 on the unique constraint: the loser gets the existing row. `original_filename` stays the client's name.
- The command rewrites every distinct stored file of a group (siblings under
  another filename too), deletes old files only after commit and only when no
  row references them, and removes the files it wrote if the attempt rolls back.

### Changed — variants carry nothing but ICC

- Every rendition (thumbnails, previews, the `clean/` copies, the inline
  preview) is encoded through `ImageProcessingService._save_bare`: ICC only,
  rotation baked in (`autorot`). Before, libvips carried the original's
  EXIF/XMP (GPS included) into the WebP files. Thumbnails and previews loaded
  without libvips' auto-rotation are now rotated too, so `variants_meta`
  width/height match the displayed image.

### Trade-offs

- **Every JPEG/WebP upload is re-encoded** (q95, one generation of loss), and
  `cdn_strip_location_metadata` re-encodes legacy camera JPEGs the same way.
  A HEIC grows roughly 2x as a JPEG. Each upload pays ~70 ms of child-process
  start-up. The command takes on the order of 3 h per 10k groups.

- JPEG and lossy WebP originals are re-encoded once (q95): a slight
  generation loss and a different byte size. PNG is lossless. HEIC/AVIF are
  stored as JPEG. EXIF that is not location (camera model, exposure) is gone
  too: "strip everything but ICC" is the only rule that is safe by
  construction.
- An animated WebP/GIF keeps its frames; if this libvips cannot write GIF a
  GIF becomes a still PNG.
- Run `cdn_strip_location_metadata` once after upgrading.

## [0.33.1] — 2026-12-16

Patch. No migration, no new setting, `docs/schema.json` byte-identical.

### Fixed

- **Sweep versus upload race.** `erasure._destroy` unlinked the blob when no
  sibling row held it, without locking the group, and the storage overwrites
  in place: an upload of the same bytes (or a claim) landing between the
  sweep's filter and the unlink left a live row without a file. `_destroy` now
  runs in one `atomic`, row-locks the `(model, type, file_hash)` group
  (`ownership.lock_sibling_group`, pk order), re-checks the row's eligibility
  (`refs=[]`, past the cutoff) and `shared_binary_exists` under the lock, and
  only then unlinks. Every upload create goes through `ownership.create_media`,
  which takes the same lock around the file write and the insert. Image and
  audio processing is enqueued on commit now (the create runs in a
  transaction). Proved by a two-connection Postgres test
  (`tests/test_sweep_race_postgres.py`, own CI job; row locks are a no-op on
  SQLite) that is red without the lock.

### Changed — JSON shape

- `cdn_sweep_unclaimed --dry-run --json`: `candidates` is now a list of
  `{ref, row_id, claimed_sibling, blob_would_unlink}` (one per row) instead of
  bare ref strings, so a younger owner-duplicate of a claimed ref no longer
  reads as "a claimed ref is a candidate". Added `unique_refs` and
  `blobs_to_unlink`; `candidate_count` is unchanged. The non-dry-run report is
  unchanged. `services.sweep_unclaimed(dry_run=True)` keeps `candidate_refs`
  and adds `candidate_details`.

## [0.33.0] — 2026-12-16

Minor (pre-1.0). No migration, no new setting, no API change
(`docs/schema.json` is byte-identical to 0.32.0). Floor raised to
`stapel-core>=0.105.0`: the release that owns `CdnRefField` claims,
`registered_claims()`, `CDN_EXEMPT_FIELDS` and `cdn_claims_audit`.

Upgrade order in a fleet adopting claims (also in MODULE.md): stop the
collector first (drop the sweep beat entry or raise `UNCLAIMED_TTL_HOURS`
above the age of the oldest at-risk upload), deploy the holders, check
`cdn_claims_sync --json` reports `added: 0` twice and the probe below lists
no held ref, restore the sweep.

### Added — `stapel_cdn.testing.sweep_survival`

- A holder module proves its media survives the CDN's collector: the harness
  uploads through the real typed-upload view, lets the module claim through its
  own public write path, runs the **real** `sweep_unclaimed` at `now + TTL + 1h`
  and asserts the row and the bytes are still there (`assert_survives`), or
  gone after the release (`assert_reaped`).
- Every sweep first uploads an unattached control and raises `SweepSawNothing`
  unless the control was reaped; a sweep that saw no candidates proves nothing.
- A pytest plugin (`pytest11` entry point, `stapel_cdn.pytest_plugin`) is the
  session finalizer: once a session used the harness, every claim model under
  the pytest root must have been proven or the run exits red naming the model
  (`cdn_claim_proof = auto | require | off`; `assert_every_claim_proven()` is
  the same check as a function).

### Added — the sweep probe

- `manage.py cdn_sweep_unclaimed --dry-run --as-of +49h --json` lists the refs
  the sweep would reap on a clock moved ahead (`candidates`, plus
  `candidate_count`). `--as-of` is refused without `--dry-run`.
- `services.sweep_unclaimed(dry_run=True)` now also returns `candidate_refs`.
  `services.media_ref(row)` names a row's `<prefix>/<hash>` ref.

### Changed — the CDN's own columns are exempt from the data audit

- `Image.variants_meta` (derived variant URLs, which match the hash-ref shape)
  and the `refs` column of `Image`, `Video`, `File` and `Audio` (holders' claim
  keys) declare `CDN_EXEMPT_FIELDS` with a reason; `cdn_claims_audit` run over
  a processed upload reported `cdn.Image.variants_meta` before, nothing now.

## [0.32.0] — 2026-12-10

Minor (pre-1.0: a visible behaviour change). No migration, no new setting.
A document opened through its signed link now downloads instead of
rendering in the tab; a page that embedded a private PDF by that URL (an
`<iframe>`) gets a download instead.

### Changed — a document downloads under its own name

- `SignedMediaView` (`media/signed/<token>/`) served every file with
  Django's default `Content-Disposition: inline; filename="<stored name>"`.
  For a document that meant a PDF opened in the tab, and a save took the
  stored name, which the storage had sanitized (spaces become
  underscores). A browser ignores `<a download>` on a cross-origin URL —
  which is what a chat attachment link redirecting here is — so the page
  linking to the file could not fix it.
- A file in the private `file/` tree (`File`: documents, archives) is now
  served `attachment` with the uploader's `File.original_filename`
  (`protected.download_name`), quoted for an ASCII name and as RFC 5987
  `filename*=utf-8''<percent-encoded>` otherwise. Control characters are
  removed from the name; a path no `File` row names falls back to the stored
  basename.
- Images (protected originals and clean copies), video and voice notes keep
  `inline` and render in place, as before.
- `PRIVATE_MEDIA_URLS = "public"`: the deployment's web server serves the
  file and must set the header itself (MODULE.md has the nginx line).
  Remote storage is not wired, so there is no presigned-URL form to cover.

### Added — phone video formats

- `ALLOWED_VIDEO_EXTENSIONS` default gains `.3gp` and `.m4v`, which phone
  cameras and phone galleries write. A deployment that set the key keeps
  its own list.
- `metadata.VIDEO_MIME_TYPES` / `metadata.video_mime()` name the type of
  every default video extension; a describe snapshot's `mime` for a video
  comes from there (`.3gp` `video/3gpp`, `.m4v` `video/mp4`, `.mkv`
  `video/x-matroska`). Before, it came from `mimetypes`, whose answer
  depends on the host's `mime.types`: without it `.3gp` was `audio/3gpp`
  and `.m4v` / `.mkv` were `application/octet-stream`.
- Not changed: videos are still stored and served as uploaded. There is no
  transcode, so an HEVC `.mov` plays only where the browser decodes HEVC,
  and posters and duration still need the `video` submodule.

## [0.31.4] — 2026-12-09

Patch. No migration, no new setting, no new operation. The contract files
were regenerated against stapel-core 0.103.0: `docs/errors.json` and
`docs/llms.txt` gained core's `error.403.delegation_scope` (57 → 58 error
codes); nothing in this module raises it.

### Fixed — a voice note is served as audio

- `SignedMediaView` (`media/signed/<token>/`) took its Content-Type from the
  file extension alone, so a `.webm` voice note (the MediaRecorder default)
  was served as `video/webm` while its describe snapshot said `audio/webm`,
  and an `.m4a` one as `audio/mp4a-latm`, an RTP payload name rather than a
  file type.
- `protected.served_content_type()` decides it now: in the private `audio/`
  tree, which holds recordings only, `metadata.AUDIO_MIME_TYPES` answers
  (every default `ALLOWED_AUDIO_EXTENSIONS` entry maps to an `audio/*` type);
  elsewhere the extension's type, as before. The uploader's Content-Type
  header is not consulted: nothing at intake checks it.
- A describe snapshot's `mime` for a recording keeps the uploader's
  Content-Type only when it is an `audio/*` type; anything else — none,
  `video/webm`, `text/html` — is replaced by the same table
  (`metadata.audio_mime`). The header is the caller's word and was copied
  into every snapshot unchecked.
- A deployment that serves the private tree from its own web server
  (`PRIVATE_MEDIA_URLS = "public"`) gets that server's types; map `.webm`
  under the audio prefix there.

## [0.31.3] — 2026-11-20

Patch. No migration. Contract only; the wire is unchanged.

### Fixed — what a generated client reads

- `POST upload/image/`: the `file` part is `string/binary`. It was
  `string/uri` (drf-spectacular types a `FileField` by its response face), so
  a generated client took `file: String`. The other upload endpoints already
  declared binary; `tests/test_contract_profile2.py` now checks every
  multipart `file` part in both documents.
- `Image.prefix` / `FileModel.prefix` carry their documented format as a
  `pattern` (`<type>/<sha256 hex>`, `file/<sha256 hex>`), and the examples
  show it: they said `"avatar"` / `"file"`, which the example gate could not
  refuse while the format lived only in prose.
- `variants_meta[].tier` says it is the px tier (always a number here);
  core's `StapelImage` carries the same value as a string because its tier
  can also be `"original"`.

## [0.31.2] — 2026-11-20

Patch. No migration.

### Changed — the celery-optional shim is core's

- Jobs are declared with `stapel_core.background.background_task`; the
  package's own `InlineTask`/`task` copy is gone. `stapel_cdn.tasks.InlineTask`
  stays importable (re-exported from core). Task names are unchanged.
  Requires `stapel-core>=0.99.3`.
- Test fixture: wire-gate uploads carry unique bytes, so two images of one
  user no longer collide on `(file_hash, type, uploaded_by)` by chance.

## [0.31.1] — 2026-11-20

Patch. No migration. Requires stapel-core 0.99.2. A host that runs celery
workers installs `stapel-cdn[celery]` (or keeps celery in its own
requirements, as every worker host already does).

- **Celery is optional.** `tasks.py` imported it at module level and the
  package declared `celery>=5` for that import. With celery installed every
  job is a celery task under its previous name; without it each is an
  `InlineTask` whose `delay`/`apply_async` run it in the calling process.
  New `celery` extra (in `all`). `tests/test_celery_optional.py` boots the
  emission harness and imports every job with celery unimportable.
- **Examples:** 14 of 18 response examples did not validate against their own
  schema (partial or placeholder media objects, a string `id` for an integer,
  upload answers documented without their `image`/`video`/`file`). Every
  upload and existence example is now built from one complete object per
  media kind (`_examples.py`); 19 of 19 validate.
- **`FileExistsResponse.file` is `anyOf`, not `oneOf`.** The four shapes
  overlap (an image carries every field a file does), so under `oneOf` no
  image could validate; the wire test's reinterpretation of that `oneOf` is
  removed.
- **Contract profile 2:** `docs/schema.v2.json` beside the unchanged-profile
  `docs/schema.json` (shipped in the wheel); `errors.json` under core 0.99.
- Gates: `tests/test_contract_profile2.py` on stapel-tools 0.84.0's
  `contract_gates`; CI runs `make contract-check` on the 3.12 leg.

## [0.31.0] — 2026-11-13

Minor (pre-1.0: breaking). No migration.

**Breaking:** private and protected objects (`File`, `Audio`, …) no longer get
`MEDIA_URL` links; every URL of one is a signed, expiring link
(`PRIVATE_MEDIA_URLS = "signed"` by default, `"public"` restores the old
URLs), and `POST /describe/` hands those URLs only to the owner or a service
caller. A consumer that stores describe snapshots must resolve URLs at read
time. Deny `private/` and `protected/` on the public media route and run
`cdn_probe_private_media`.

### Fixed — erasure removes every derived file, not only the original

A destroyed object (file/recording/workspace/account erasure, the unclaimed
sweep) unlinked its original and the clean copies only; the public thumbnails
(`120.webp` …), preview branches (`720w.webp` …) and a video's `poster.webp`
stayed on disk and kept serving. `_destroy` now removes the object's whole
content-addressed derived directories (`stapel_cdn.renditions.derived_dirs`)
once no other row holds the bytes, so a tier added to `THUMBNAIL_SIZES` /
`PREVIEW_SIZES` later is covered without a list to update. A derived file that
cannot be removed raises `MediaErasureIncomplete` and keeps the row, like the
original. Receipts carry a new `renditions_removed` count. The writers and the
remover share one module (`renditions`) for directory and file names.

### Fixed — private media never gets a public URL (behaviour change)

`File` and `Audio` originals live under `PRIVATE_MEDIA_PREFIX` so the prefix
can be denied on the public media route, but every URL the library handed out
for them was `MEDIA_URL + private/...`: a deployment that denied the prefix
broke voice notes and documents, one that did not served them to anyone with
the URL. `storage.OverwriteStorage.url()` now returns a signed, expiring link
(`media/signed/<token>/`, `SIGNED_MEDIA_TTL_SECONDS`) for every private and
protected name — upload responses, describe snapshots and admin included —
and `SignedMediaView` serves the private tree as well as the protected one.

New setting `PRIVATE_MEDIA_URLS`: `"signed"` (default) or `"public"` (the
previous URLs; `checks.W016` warns, also for an empty `PRIVATE_MEDIA_PREFIX`).
New command `cdn_probe_private_media --base-url <host>` fetches a canary
under each prefix through the public media route and fails unless both are
denied. **Deployments:** deny `private/` and `protected/` on the media route
(MODULE.md has the block) and run the probe; a consumer that stores describe
snapshots must re-describe at read time, because signed links expire.

### Added — `regenerate_media` selects by id, owner and reference

`--ids` (repeatable or comma-separated primary keys), `--uploaded-by <user
id>` (`Image.uploaded_by`) and `--ref <service>/<entity_type>/<entity_id>`
(an `Image.refs` entry; a trailing `/` matches every key under that prefix,
e.g. `listings/listing/`), combined with AND and with `--type`. `--dry-run`
lists exactly the rows the run would process (one selection function,
`select_images`). A filter that names nothing (`--ids ,`) is refused instead
of widening to every image.

### Fixed — a private object's URL goes to its owner or a service only (behaviour change)

`POST /describe/` handed signed links to private and protected objects to any
signed-in caller holding the ref, which let a reader bypass the consuming
service's own access decision (a former member of a conversation still holds
its refs). One decision now covers every path of this library that turns a
stored object into a URL — `POST /describe/`, the serializers behind upload
and `file/exists` answers and `images/<type>/random`, and the admin's original
link: `stapel_cdn.access.may_receive_urls`. A private or protected object's
URLs go to the principal holding a row for the ref, or to a service caller;
anyone else gets the item's metadata with `variants: []` (a watermarked image
keeps its public marked renditions), `meta_reason: "not_authorized"` (new in
`metadata.REASONS`) and a `meta_status` that is never `ok`. A mixed batch still
describes its public items. The comm Functions answer services unchanged.

New setting `PRIVATE_URL_AUDIENCE`: `"owner"` (default), `"owner_and_staff"`
(staff are not owners by default), `"any"` (the previous behaviour;
`checks.W017` warns, and names an unknown value, which counts as `"owner"`).
A serializer rendered with neither `context["request"]` nor
`context["cdn_viewer"]` renders for nobody in particular and carries no
private URL. **Deployments:** a front end that called `POST /describe/` to draw
someone else's private media must read it through the service that decides
who may see it (stapel-chat's attachment link); set `"any"` only as a
temporary bridge. `tests/test_private_url_access.py` walks every mounted route
as a non-owner.

### Documented — the signed media link is a bearer token

MODULE.md states what the link guarantees (HMAC-SHA256 under `SECRET_KEY` and
a fixed salt, one path per token, only inside the private and protected trees,
refused after `SIGNED_MEDIA_TTL_SECONDS`) and what it does not (whoever holds
an unexpired link can fetch it), with TTL guidance. Tests pin a tampered,
re-targeted, foreign-key, foreign-salt and expired token to 404.

### Added — `cdn.ownership` comm Function

`{"refs": [...], "owner_id": "<principal>"}` →
`{"items": [{ref, exists, owner_id, owned, visibility}]}`: whether a principal
holds each ref (identical bytes uploaded by two principals are two rows and
both own the ref), the uploader of the row `describe` resolves to, and
`public` / `private` / `protected`. Batched (one query per model, at most 100
refs), service-to-service. A consumer uses it to refuse a ref a sender does
not own (stapel-chat 0.12.0).

### Fixed — re-populating the app registry no longer fails on the GDPR provider

`ready()` registered `CDNGDPRProvider` unconditionally, so a second
`apps.populate()` (a test harness, a tool that rebuilds the registry) raised
`GDPRProvider with section 'media' is already registered`. Our own provider
already in place is now left alone (`apps.register_gdpr_provider`); a
different provider holding the section still raises.

### Fixed — describe's documentation no longer says to store URLs

`cdn.describe`, `build_render_metadata`, the `POST /describe/` schema text and
MODULE.md said to denormalize the snapshot once. Its facts (geometry, size,
duration, preview, `meta_*`) may be kept with the ref; its URLs to private
bytes are signed and expire, so they are resolved on every read.

## [0.30.0] — 2026-10-22

### Changed — the ref-sync claim is consumed in-process by the bus

On an in-process bus `apps.ready()` subscribes the `consume_cdn_events`
handler (now `intake.apply_ref_sync_event`, one function for both
transports) with stapel-core 0.94.0's `subscribe_in_process`; core's
`sync_cdn_refs` no longer goes through `cdn.refs_sync` when a subscriber is
there. The subscription survives `reset_bus()` and `MemoryBus.clear()`, and a
routing bus with a `memory` route for the topic now claims too (0.29.0 lost
it: the router itself is not in-process). Floor: `stapel-core>=0.94.0`.

### Added — `user.deletion_cancelled` is answered

An explicit no-op handler: the grace period purges only unreferenced media,
so a cancelled closure has nothing to restore. stapel-core 0.94.0's
`stapel_core.lifecycle.E001` reports a `user.deletion_initiated` subscriber
without one.

## [0.29.0] — 2026-10-22

### Fixed — photos claimed on the default bus were swept after 48 hours

Listings, profiles and chat claim media through stapel-core's
`sync_cdn_refs`, which only published on the bus; on the shipped in-process
bus nothing here consumed it, so `refs` stayed empty and `sweep_unclaimed`
deleted the photos of published listings once `UNCLAIMED_TTL_HOURS` passed.
stapel-core 0.93.0 applies the claim through `cdn.refs_sync` on an in-process
bus (floor raised to `stapel-core>=0.93.0`). `consume_cdn_events` listens on
`STAPEL_TOPIC_CDN_REF_SYNC`, the setting the producer reads, instead of the
default topic only.

### Fixed — CONFIG.MD told operators to set container keys from the environment

Fifteen rows said source `env` for keys core never reads from the environment
(the size ladders, extension and MIME allowlists, `ASSET_TYPES`,
`ENABLED_SUBMODULES`, `MEDIA_KINDS`, `DESCRIBE_PERMISSIONS`, the beat
schedules: core refuses a bare string for a container, `conf.E002`; and the
`WATERMARK` import string, `conf.W001`). They now say `settings`.
Scalar keys from the environment arrive in their default's type (stapel-core
0.93.0), so `MAX_IMAGE_SIZE=5242880` compares as a number and
`REQUIRE_DECODER=False` is false; `MAX_OBJECTS_PER_OWNER` and
`MAX_BYTES_PER_OWNER` are `env_raw`, so the word `unlimited` still reaches
the quota parser.

## [0.28.1] — 2026-10-01

### Added — a watermark that survives the thumbnail crop

`WATERMARKS[<site>]["SAFE_ASPECT"]` (e.g. `"4:3"`): the mark is sized and
placed against the centred box a cover crop of that aspect keeps, instead
of the full frame's corner. A portrait phone photo shown in a 4:3 card
loses about 22% top and bottom, and a corner mark there was cut off.
`OPACITY` above 1.0 now boosts the asset's own alpha (clipped at opaque),
so a mark can be made denser without re-exporting the PNG.

## [0.28.0] — 2026-09-27

Minor: the generic image intake no longer guesses the asset type.

* `POST /upload/image/` takes a `type` form field, validated against
  `ASSET_TYPES`. Without it the stored type is `DEFAULT_UPLOAD_TYPE`, or the
  sole `ASSET_TYPES` entry. With several types and neither, the request is
  refused with the new `error.400.image_type_required` instead of silently
  storing the first entry — which filed a consumer's photos under `avatar`,
  where avatar policies and no watermark applied.
* `manage.py retype_images --from A --to B --claimed-by <service>/<entity>`
  moves the images a consumer claims to the right type: retyped in place
  (original copied to the new path, protected when the new type is
  watermarked, renditions rendered again), copied when another consumer also
  claims the row, merged into an existing row of the target type otherwise.
  `--site-key` stamps rows with no recorded site; `--dry-run` prints counts.

## [0.27.0] — 2026-09-25

Minor: with a watermark configured, only marked renditions are public.

0.26.0 kept the clean copies beside the public renditions and published their
`clean_url` (and the original's URL) in every `cdn.describe` — so anyone could
take an unmarked copy. Now:

* **Protected tree.** The original of an image its site watermarks, and the
  clean copy of each marked rendition, are stored under
  `STAPEL_CDN["PROTECTED_MEDIA_PREFIX"]` (`protected/<type>/<hash>/…`). The
  operator denies that prefix on the public media route. New uploads land
  there directly; `regenerate_media --protect-originals` moves existing ones
  (every row over a shared blob follows).
* **Public snapshot.** `cdn.describe`, `describe_many` and `POST /describe/`
  expose only the marked renditions of such an image: no `clean_url`, no
  original entry. `ImageSerializer.original_url` points at the owner download.
* **Internal readers.** `cdn.describe` with `{"clean": true}` (a comm
  Function, so services only) adds a signed `clean_url` to each marked
  variant and returns the original as a signed URL. Links are served by
  `GET media/signed/<token>/` and expire after `SIGNED_MEDIA_TTL_SECONDS`
  (900); expired, forged and out-of-tree tokens all answer 404
  `error.404.media_not_found`.
* **Owner download.** `GET images/<type>/<hash>/original/` streams the
  caller's own original (or any, for a service call); everyone else gets 404.
* Erasure removes the clean copies with the original.

## [0.26.0] — 2026-09-24

Minor: per-site logo watermarks on preview renditions.

* `Image.site_key` (migration 0011, expand-only) records the site an upload
  arrived on — the brand key of its `stapel_core.sites` entry, else its host;
  empty for an unregistered host, so an internal call is never stamped with
  the primary's brand.
* `STAPEL_CDN["WATERMARKS"]` maps a site key to a PNG and its placement. The
  preview pipeline draws that site's mark on every preview rendition whose
  shorter side is at least `WATERMARK_MIN_SIDE` (240), for the types in
  `WATERMARK_ASSET_TYPES`. Thumbnails and the stored original are never
  touched. Off by default.
* Each watermarked rendition is also written clean at
  `clean/<tier><branch>.webp` and its variant entry carries
  `watermarked: true` and `clean_url` — the address moderation and vision
  models should read (`WATERMARK_KEEP_CLEAN`, default on).
* **Behaviour change:** `process_image_async` and `retry_unprocessed` no
  longer force `watermark=False` on the preview task. With neither
  `WATERMARK` nor `WATERMARKS` set nothing changes; a host that set
  `WATERMARK` now actually gets it (previously the setting was ignored on the
  upload path), subject to `WATERMARK_MIN_SIDE`.
* `regenerate_media --previews-only` re-renders just the preview tiers in
  place (no 404 window), `--assign-site KEY` stamps rows with no site first,
  and the command prints watermarked counts before and after.
* `stapel_cdn.watermark.W015`: a WATERMARKS entry whose PNG is unreadable or
  whose POSITION is unknown, or a WATERMARK_DEFAULT_SITE with no entry.

## [0.25.0] — 2026-09-18

Minor: the erasure protocol is core's, not this module's copy of it.

`apps.ready()` now calls `stapel_core.gdpr.register_gdpr_owner("media",
("account", "workspace", "file", "recording"), erasure.erase)`. That one call
subscribes `gdpr.erasure.requested`, `gdpr.owner.probe` and the pre-0.5.0
`user.deleted`, builds the receipt inside the erasure's transaction, stays
silent for a subject type this module does not claim, logs and drops a
malformed payload, and answers the probe from the subscriber that erases.

`actions.handle_erasure_requested`, `actions.handle_owner_probe` and
`actions.handle_user_deleted` are deleted. Nothing about the erasure itself
changed: the same `erasure.erase` destroys the same rows and blobs, keeps the
same refcount discipline and returns the same counts, under the same owner
name `media` — receipts and `ErasurePart` rows are keyed by that name, and
renaming it would orphan every row an orchestrator already holds.
`MediaErasureIncomplete` still escapes the handler, so a blob that could not
be unlinked still rolls the receipt back and is redelivered.

**Two payload details move, both to core's canonical form.**

* `receipt_id` is now `media:<subject_type>:<subject_key>:<correlation_id>`
  instead of `media:<correlation_id>`. Still derived, so a redelivery mints
  the same id; it now also distinguishes two subjects erased under one
  request.
* The `user.deleted` receipt is the owner protocol's payload (`owner`,
  `subject_type`, `subject_key`, `receipt_id`, `counts`) plus `user_id`,
  where it used to be the 0.4.x `{user_id, correlation_id, service}`.
  stapel-gdpr reads the section from `owner` **or** from the older `service`,
  so a host on either orchestrator lands the receipt on the same part — and
  it now carries counts, which the old shape could not.

**Why it matters in a service.** Core's provider bridge answers
`gdpr.erasure.requested` for a registered `GDPRProvider` that nothing else
answers for. A library that ALSO hand-wrote the protocol made the bridge's
decision an app-level guess (`gdpr.W012` at core 0.85.1): it yields for every
section that app registers, whether or not the hand-written handler speaks for
that one. One registration makes the question exact, and `manage.py check` on
this module's settings now reports neither `gdpr.W012` nor `gdpr.E011` —
pinned by a test, alongside one fan-out writing exactly one receipt per part.

`erasure.erase` takes `workspace_id` as a positional third parameter (the
shape the protocol calls), accepted and ignored as before.

Floor: `stapel-core>=0.85.1`.

## [0.24.0] — 2026-09-18

Minor, no migration: the eight derived video URLs are declared **nullable**.
`docs/schema.json` changes shape (`Video`), so the frontend pair must be
regenerated; the wire is byte-for-byte what it was.

`POST /upload/video/` declares seven `variant_*p_url` fields and `poster_url`
as REQUIRED `string`/`uri` — and sends **null** for all eight on every video
it has ever accepted. It has to: the ladder is transcoded and the poster is
cut AFTER the upload has answered, and `Video.poster_url` says so in its own
docstring ("`None` while none has been written"). The
`@extend_schema_field(OpenApiTypes.URI)` decorator over each getter is what
erased the null from the claim — it pins the field to a bare URI, and
drf-spectacular copies what it is given. A client generated from this
contract typed eight non-null strings and read null from the very response
that created the row.

The fields **stay in the payload** — a client polling the row watches them
fill in, and removing them would take that away — and are now declared for
what they are: `nullable: true` (`NULLABLE_URI` in `serializers.py`, one
schema shared by the eight getters). Nothing about the bodies changes. The
Image ladder is untouched and needs no such schema: those URLs are derived
from the hash and exist the moment the row does.

`tests/test_contract_wire.py` now also drives a row MID-TRANSCODE — the 720p
rung and the poster written, the other six rungs still null — because a gate
that only ever sees these null has checked one half of a two-valued claim,
and the half it skipped is the one a player renders. The `KNOWN_MISMATCHES`
entries for both declared codes are deleted.

## [0.23.1] — 2026-09-17

Patch: delete this module's copies of `gdpr.section.erased` and
`gdpr.owner.alive`.

`stapel-core` owns both facts and has shipped schemas for them since 0.81.0.
These copies validated identically to core's — they differed only in prose —
so nothing was being refused. They are deleted because identical copies are how
divergent ones start: two sibling modules had already drifted theirs into
pinning `owner` to their own name, which rejects every other owner's receipt
inside the erasure's transaction.

This module's copy is also what took a fleet's cdn family to `Restarting` on
2026-09-17, when core 0.81.0 shipped `comm.E010` at Error level. Core 0.82.2
grades that check by whether the copy actually validates differently; this
release removes the reason to report it at all.

Floor moves to `stapel-core>=0.81.0`, the release that ships the two schemas.

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

## 0.23.0 — 2026-09-17

**`POST /upload/image/` stored a type its own contract did not admit.** The
endpoint's type is fixed rather than caller-chosen, and the fixed value was
the string literal `"product"` — a value that is not in the shipped
`ASSET_TYPES` default `("avatar",)`. 0.13.0 made the endpoint *validate* that
literal against `STAPEL_CDN["ASSET_TYPES"]`, which was right as far as it
went, and left this:

* On the shipped default, and on the settings the contract is emitted from
  (`_codegen_settings.py` sets no `STAPEL_CDN` at all), the endpoint had **no
  reachable 2xx**. Every upload answered `400 error.400.invalid_image_type`,
  while `docs/schema.json` declared a 201 and a 200.
* Add `"product"` to `ASSET_TYPES` and the 201 arrives — carrying
  `image.type == "product"`, which the same document's `TypeEnum`, generated
  from that same setting, does not admit.

Wrong under both configurations, in opposite directions. That is what said
neither configuration was the mistake: the literal was. This package's own
suite never saw it because `conftest.py` widens `ASSET_TYPES` to
`("avatar", "product")` and says so in a comment — the fixtures predate the
config being the source of truth.

### Fixed

- **The stored type is read from the setting.** New
  `STAPEL_CDN["DEFAULT_UPLOAD_TYPE"]`, `None` by default, meaning *the first
  `ASSET_TYPES` entry*. `Image.type`'s choices, the emitted `TypeEnum`, the
  ref prefixes that route to `Image` and now the stored type all come from one
  setting, so the declared body is true under **every** configuration by
  construction rather than by agreement. On a zero-infra install that is
  `"avatar"`.
- **The second frozen copy, in the same file family.** `views.IMAGE_PREFIXES`
  was `{"product", "avatar"}` — a module constant beside
  `services._image_ref_prefixes()`, which had been de-hardcoded for exactly
  this reason and whose docstring calls it out. A deployment with a third
  asset type resolved `<third>/<hash>` one way through `services` and another
  through `views._batch_resolve_media`. The view now calls the same reader,
  promoted to `services.image_ref_prefixes()` (the private name stays as an
  alias).

### Added

- **`stapel_cdn.assets.W014`** — `DEFAULT_UPLOAD_TYPE` names a value absent
  from `ASSET_TYPES`, or `ASSET_TYPES` is empty. Both leave the endpoint with
  no reachable 2xx, and a refusal that is correct for a reason nobody can see
  from the response is what a boot check is for.
- **`tests/test_asset_types_are_never_frozen.py`** — the gate for the class,
  because this is the third frozen copy of one setting. A source scan for the
  string `"product"` would catch none of the three reliably and fire on every
  docstring. So it is behavioural: it configures an asset type **no literal
  anywhere could contain** and requires every seam — model choices, the fixed
  upload type, the stored row, both ref resolvers — to honour it. A frozen
  copy cannot pass, whatever it is frozen to and wherever it is written.
  Verified by reverting both call sites to their old literals and confirming
  three of its tests go red.

### Changed

- **`stapel-core>=0.61.0` → `>=0.63.2`.** `tests/test_guest_surface.py`
  imports `GuestPrincipal`/`gate_admits` from
  `stapel_core.django.adoption_checks`, which is core 0.63.2. On the declared
  floor that import raised and the gate did not run at all — the same defect
  as the one above in a different dialect: a declaration that did not match
  what the code actually requires.

Verified at both ends of the declared range: the full suite is green against
`stapel-core==0.63.2` (the floor exactly) and against 0.78.0.

**Upgrade note.** A deployment relying on `/upload/image/` storing
`"product"` must now pin it:
`STAPEL_CDN["DEFAULT_UPLOAD_TYPE"] = "product"` (with `"product"` still in
`ASSET_TYPES`). Without that pin the endpoint stores the first `ASSET_TYPES`
entry instead. Existing rows are untouched, and refs already recorded keep
resolving — `image_ref_prefixes()` accepts every configured type, so
`product/<hash>` still routes to `Image` for as long as `"product"` is in
`ASSET_TYPES`. A deployment on the shipped default gains a working endpoint
where it previously had a 400.

## 0.22.0 — 2026-09-16

### Fixed — a filename a client chose no longer breaks, or quietly renames, an upload

Everything about an upload except its bytes is chosen by whoever sends it: the
filename, its extension, the `Content-Type` header. All of them land in bounded
columns, and Django validates `max_length` in **forms**, never on a write — so a
bound declared on a column was not a bound enforced on the path that wrote it.

Found by `stapel-bounds-lint` (BND002, new in stapel-tools) rather than by a
traceback. There were two different failures under one finding, and the
difference was measured rather than assumed:

**A 500.** `original_filename` (255), `file_extension` (10) and `mime_type`
(100) are assigned straight from the request in the view and never go near
storage, so an over-long value reached Postgres as `StringDataRightTruncation`,
the transaction rolled back, and the endpoint answered 500 to somebody whose
only mistake was naming a file. `file_extension` is the cheapest of the three:
an extension is whatever follows the last dot of a client-chosen string, so
`clip.` plus eleven characters was enough. The stored **path** of `Image`,
`File` and `Audio` was a 500 for a second reason — `OverwriteStorage` overrode
`get_available_name` to return the name unchanged, which silently dropped the
trim Django performs against the column.

**A silent rename.** `Video.original` was `FileField(max_length=100)` — Django's
default, never revisited — against an `upload_to` building
`video/<64-character sha256>/<filename>`, which spends 71 characters before the
name is considered. That left 29. `holiday-video-from-summer.mp4` is 29. It is
also the one stored field with no custom storage, so past 29 Django's own
`get_available_name` trimmed and randomised instead of failing:
`holiday-video-from-summer-2026.mp4` was stored as
`holiday-video-fro_bMgrNZQ.mp4`. No error, no log, and the name a person
uploaded stopped being the name the system held.

The repair is `bounds.py`, which reads every limit **off the field** and never
restates it — a limit typed twice makes the next `max_length` change a silent
data-loss bug. `fit` cuts prose and marks the cut; `fit_filename` keeps the
extension, because for a filename the tail is the part that carries meaning to
a browser and to a person reading a list; `fit_stored_name` does the one piece
of arithmetic nobody does correctly by hand — prefix plus name against the
column — and is called by the four `upload_to` builders, which are the only
place that knows both halves. The prefix is never cut: a truncated hash
directory would put two different files in one place.

- `OverwriteStorage.get_available_name` honours `max_length` again, trimming
  **deterministically** (no random suffix), because predictable names are why
  that subclass exists. Belt and braces next to `upload_to`, and not redundant:
  a host that calls `.save()` on the field never goes through `upload_to`.
- `Video.original` widened to 500 to match `Image`, `File` and `Audio`
  (migration `0010`, expand-only — no rows rewritten, nothing existing can
  violate the wider bound).

`tests/test_upload_name_bounds.py` pins all of it, with every assertion written
against the field's declared `max_length` rather than against 255 / 100 / 10: a
test that restates the number passes on the day the column shrinks, which is
the failure this whole repair exists to prevent.

## 0.21.0 — 2026-09-14

### Added — `POST /cdn/api/v1/upload/audio/`: the door the recordings half never had

Everything around this endpoint had already shipped. `Audio` (0.14), its
content-addressed private storage, the `post_save` hook that queues the
metadata pass, `AudioProcessingService.extract_metadata` (ffprobe duration +
ffmpeg `showwavespic` waveform, 0.16), the `audio/<hash>` ref that
`resolve_refs` / `cdn.describe` / `POST /describe/` already speak, the GDPR
erasure provider, the unclaimed sweep, the user-merge carry — all of it. What
was missing was the HTTP intake, so nothing in this library ever *created* an
`Audio` row, and a browser recording a voice message had nowhere to put it.
`ALLOWED_AUDIO_EXTENSIONS` and `MAX_AUDIO_SIZE` said as much in `conf.py`:
"RESERVED, NOT AN ACTIVE KNOB … once an audio path lands HERE, drop the
noqa." It landed; the noqa is gone and both keys are now read by a gate.

`AudioUploadView` mirrors `VideoUploadView`: multipart `file`, members only
(`IsNotAnonymousUser` — the one upload a guest owns is its avatar, and a
voice message is not that), owner-scoped dedup by SHA-256, the fleet error
envelope, 201 on a new recording and 200 on bytes the caller already holds.
The response carries `ref` (`audio/<hash>`) — the durable handle a chat
message stores, not the numeric id.

Storage is passthrough: the recording is playable the moment the 201 lands.
`duration` and the waveform `preview_b64` are filled in by the background
pass, so the 201 carries `null` and `""` for them **by contract** — running
ffmpeg inline would turn every voice message into a request-thread transcode.
A deployment with no ffmpeg leaves both empty forever with the reason named
in `render_meta.meta_reason`, never a fabricated zero.

Three refusals run **before** the body is read for hashing, in the module's
documented cheap-to-expensive order: `MAX_AUDIO_SIZE` (413), the extension
allowlist (400), and the active-content sniff (400) — markup wearing a
`.webm` name is served from the media origin like anything else under the
media root, so the leading bytes get the last word.

`.webm` joins `ALLOWED_AUDIO_EXTENSIONS`, at the front. A browser's
`MediaRecorder` produces WebM/Opus by default in Chrome and Firefox, so an
audio allowlist without it refuses the only recorder a chat client actually
has. It is deliberately shared with `ALLOWED_VIDEO_EXTENSIONS`: the container
is the same, and the endpoint the caller chose is what decides which model
the bytes become.

`file/exists/` gained the `audio` kind. It is the dedup check that *precedes*
an upload; one blind to a kind it is meant to precede sends the caller to
re-upload bytes it already holds, which is the exact cost the endpoint exists
to avoid.

Schema delta: one new operation (`upload_audio`, `POST /cdn/api/v1/upload/audio/`)
and two new components (`Audio`, `AudioUploadResponse`); `FileExistsResponse.file`
gains `Audio` to its `oneOf`.

### Fixed — a recording counted towards no quota at all

`ownership._owned_models()` was `(Image, Video, File)`. `Audio` joins it.

A model with an intake and no row there is a hole in the ceiling, not a
smaller ceiling: its bytes are stored, served, swept and GDPR-erased like
every other object, but they count towards nothing — so an owner at
`MAX_OBJECTS_PER_OWNER` across images, videos and files could have kept
uploading voice messages forever, and every other upload would have measured
a ceiling emptier than the storage actually was. The quota is over an
owner's *storage*, not over one medium of it. This was latent while nothing
could create an `Audio` row; shipping the intake without it would have made
it real in the same release.

### Fixed — `Audio.file_hash` was still globally unique (migration 0009)

0.15's per-owner ownership rework (migration 0005) took the global `unique`
off `Image`, `Video` and `File` and replaced it with a partial pair — unique
per `(file_hash, uploaded_by)` for owned rows, per `file_hash` for the
service pool — because owner-scoped dedup means two principals legitimately
hold the same bytes. `Audio` was not in that migration, and nothing was red:
with no intake, no two owners could ever reach the constraint.

The intake reaches it on the most ordinary request there is — two members
sending the same voice clip — where it was an `IntegrityError`, i.e. a 500.
Migration 0009 is expand-only: one unique index dropped, two narrower ones
added, so the table accepts strictly more than before and no existing row
violates it.

Nothing in `actions._carry_media` changed to keep the user-merge path
correct, and that is the point: `_owner_dedup_fields` reads the model's own
constraint list rather than restating it, so a media model that *gains* a
per-owner constraint cannot be silently ignored there. A recording both
accounts hold is now folded (refs unioned onto the survivor's row) exactly
like a duplicate image or video.

## 0.20.1 — 2026-09-11

### Fixed — `FileExistsView` admitted a guest and nothing said so

Security audit 2026-09-11, §7 item 7. `stapel_core.adoption.W003` runs a
view's permission stack against a guest row instead of reading its spelling,
and it named this view: the gate is a **composition**,
`[IsAuthenticated | IsServiceRequest]`, so the static E001/W002 sweep — and
this repo's own `test_no_view_is_left_silent`, which asks the same static
question — stayed quiet while a guest walked through.

The answer is `ANONYMOUS_ALLOWED`, and the module's own rule is why: a guest
may upload the one artifact it legitimately owns, its avatar
(`AvatarUploadView`, unchanged since 0.18.0), and this is the dedup check
that *precedes* an upload — "use this before uploading to avoid duplicate
uploads". Refusing it to a guest who may upload makes that guest upload
blind, which costs more storage, not less. Every lookup behind it is
`uploaded_by=request.user`: the answer is about the caller's own rows, it
starts no job, sends no mail and stores nothing, and a guest that has
uploaded nothing can only ever be told "no".

The audit's §7 asked for `IsNotAnonymousUser` here instead. That is a live
question for the deployment operator (the audit's own owner-decision O-4),
not a fact about this library, and it is one line to flip once the owner
decides. What was actually wrong — a view that admitted a guest with nothing
in its source saying whether that was meant — is fixed.

`test_no_view_admits_a_guest_without_saying_so` is the permanent probe: it
asks the W003 question, not the E001 one, so the next composed gate cannot
slip past it.

## 0.20.0 — 2026-09-08

**The one endpoint the fleet's throttle envelope did not reach was this one.**
`stapel-core` 0.61.0 made every refusal a DRF layer raises — auth, permission,
routing, throttling — answer the fleet error envelope, with a `Throttled`
carrying its wait to the client as `params.retry_after`, truncated exactly the
way DRF truncates its own `Retry-After` header so the two halves of one
response cannot disagree. `DescribeMediaView` overrode `handle_exception` and
converted `Throttled` itself, inside the view, before the handler ever ran: the
bump to 0.61.0 changed nothing at `POST /describe/`, and the view answered
`Throttled.wait + 1` — DRF has already rounded the wait up (`math.ceil`), so
every client of this endpoint was told one second more than the same refusal
reports everywhere else on the fleet, and one second more than the refusal's
own detail sentence said.

- **The interception is gone.** `Throttled` now raises through
  `stapel_exception_handler` like every other DRF refusal this view can
  produce (the 401 and 403 from `DESCRIBE_PERMISSIONS` always did), so the
  429 body is `error.429.too_many_requests` with `params.retry_after`, the
  `Retry-After` header DRF sets is untouched, and the two carry the same
  number. Nothing of the old shape is lost: DRF's English `detail` rides on
  as `params.detail`, where the handler puts every other one.
- **`stapel-core>=0.61.0`** is now the floor. It is the release that
  envelopes DRF refusals, and without it this view would answer a bare
  `{"detail": ...}` — the shape the override existed to avoid.
- **`DESCRIBE_ANON_THROTTLE` is reachable.** DRF checks permissions before
  throttles, so under the shipped guard an anonymous caller was refused at
  the permission and never reached a throttle: the 10/min anon rate could
  brake nothing unless a deployment had opened `DESCRIBE_PERMISSIONS`. The
  view now checks throttles first (counting each request exactly once), so
  the rate bounds anonymous hammering under every guard. An anonymous caller
  over the rate is answered `429` rather than `401`.
- **`tests/conftest.py` wires `EXCEPTION_HANDLER`** the way a host running
  on `stapel_core.django.settings` has it. Without it the suite could only
  assert envelopes a view had built by hand, which is how a view-local
  conversion looked equivalent to the fleet's.

## 0.19.1 — 2026-09-07

**The registry shipped without its catalogs.** `docs/errors.json` has declared
this module's twelve `error.*` keys since 0.11, and no
`translations/errors.<lang>.json` sat beside it. A host frontend that compiles
the fleet's error catalogs reads each installed library's registry and pairs
every code with the owner's catalog; for cdn there was nothing to pair, so
"No file provided", "File is too large" and "Storage quota exceeded" rendered
in English on every localized screen — the one module in an otherwise
translated deployment that spoke only the registry's language.

- **`translations/errors.ru.json` and `translations/errors.es.json`** carry
  all twelve owned keys. Nine take their wording from the stapel-translate
  builtin corpus, which already carried them; the three minted since
  (`error.503.image_decoder_unavailable`, `error.403.storage_quota_exceeded`,
  `error.400.too_many_refs`) are worded in the same register and keep the
  canon's `{extension}` / `{count}` / `{max}` slots. Packaged in the wheel
  (`translations/*.json` joins the package-data list).
- **`tests/test_error_i18n.py`** — the parity gate, so the next key cannot
  ship untranslated: per shipped language, every owned key is present and
  non-empty, nothing but owned keys is carried, every text keeps the canon's
  placeholders, and the set of shipped catalogs is exactly the gated one.
  `generate_error_keys` re-checks the coverage half at emission time now that
  the module ships a language (`check_registry_catalog_pairing`), so `make
  contract-check` fails on the same gap.

## 0.19.0 — 2026-09-02

**An upload nothing ever claimed stayed forever.** The `refs` list has always
answered "who uses this?" — `cdn.refs_sync` adds a reference when an entity
attaches media and drops it on detach or entity delete, and GDPR erasure reaps
a *user's* zero-ref media — but the module had no notion of *when* an object
became unreferenced and no sweeper for the ordinary orphans: the draft
abandoned before submit, the re-upload whose form was closed, the object whose
last detach left `refs == []`. They accumulated without bound, and nothing
ever looked broken, because storing bytes nobody uses fails no request. The
reference counter is now a lifecycle: upload starts UNCLAIMED with a TTL, a
claim stops the clock, losing the last claim restarts it, and a sweeper reaps
what is zero-ref AND expired.

- **`unreferenced_since` on all four media models** (`Image`/`Video`/`File`/
  `Audio`, migration `0008`, indexed): stamped at upload, cleared by
  `services.apply_ref_sync` while `refs` is non-empty, restamped the moment
  the LAST ref is detached. The TTL therefore counts from when the object
  *became* unreferenced, never from `created_at` — media that spent a year on
  a product and was detached this morning gets the full grace window again,
  and anything with a live ref is untouchable regardless of age.
- **`services.sweep_unclaimed()`** deletes bytes + rows for media with
  `refs == []` and a stamp older than `STAPEL_CDN["UNCLAIMED_TTL_HOURS"]`
  (default **48** — a weekend-long draft survives). Deletion is
  `erasure._destroy`, the same machinery subject erasure runs: the blob is
  unlinked only when no other row serves those content-addressed bytes, and a
  blob that cannot be unlinked keeps its row (counted `stranded`) so the file
  stays findable. `gdpr.purge_unreferenced` is refactored onto the same
  function, so account erasure, subject erasure and the sweeper share ONE
  deletion loop instead of three copies of it.
- **Scheduled like everything else here** — nothing schedules itself:
  `tasks.get_cdn_beat_schedule()` now also returns a `cdn-sweep-unclaimed`
  entry (task `stapel_cdn.tasks.sweep_unclaimed`, cadence
  `STAPEL_CDN["SWEEP_UNCLAIMED_SCHEDULE"]`, default hourly), and
  `manage.py cdn_sweep_unclaimed [--dry-run]` wraps the same service function
  for cron-driven hosts and operators.
- **`checks.W013`** (`stapel_cdn.tasks.W013`) — the stapel-agent W017 shape:
  this process provably runs beat for *other* work and carries no sweep
  entry, so unclaimed media accumulates behind a TTL setting that says
  otherwise. Silent when no beat schedule exists at all (a cron host owes
  this check nothing it can see).
- `tests/test_sweep_unclaimed.py` pins the lifecycle red-first: kept inside
  TTL / reaped past it (bytes and row, all four models), claimed media never
  reaped at any age, two claims surviving one detach and reaped only after
  TTL from the second, the draft add-then-remove restamp, the shared-blob
  rule, dry-run, and the task/beat/command/W013 wiring.

## 0.18.0 — 2026-08-30

**This module knew how to erase an account and not how to keep one.** A guest
uploads an avatar, then signs in with an authenticator an existing account
already holds; stapel-auth folds the guest into the survivor and emits
`user.merged`. stapel-cdn subscribed to `user.deleted` and to nothing else, so
the merge went unanswered — and `uploaded_by` is `SET_NULL`, which means the
failure had no symptom at all. The rows survived auth's deletion as
*service-owned* objects: still serving, belonging to nobody, absent from the
survivor's listing and quota, and outside the reach of any future erasure
because no erasure would ever be requested for an id that can no longer sign
in. The first report of that is a person saying the photo they uploaded is
gone.

- **`user.merged` is subscribed in `stapel_cdn.actions`** and re-points
  `uploaded_by` on every media model this module owns — `Image`, `Video`,
  `File` and `Audio` — from the account that ceased to exist onto the one that
  absorbed it. Nothing is erased: a merge is the opposite instruction to a
  deletion.
- **Duplicate bytes are folded, not dropped and not blindly moved.** Dedup
  here is owner-scoped (`ownership`), so both accounts may hold the same
  content — one row each over one blob — and a straight `UPDATE` would break
  `cdn_image_hash_type_owner_unique` / `cdn_video_hash_owner_unique` /
  `cdn_file_hash_owner_unique`. A guest row the survivor already matches has
  its `refs` unioned onto the survivor's row and is then removed; the blob is
  never unlinked, because the row that stays points at the same
  content-addressed path. The columns that make a duplicate are read off each
  model's own `UniqueConstraint` list rather than restated in the handler, so
  a media model added later cannot have its constraint quietly ignored.
  `Audio.file_hash` is globally `unique=True`, so it has no per-owner
  duplicate to fold and its rows simply move.
- **An ordering lag is retried; a bad id is not.** A guest who owns nothing
  here is a quiet no-op (that is also the at-least-once idempotency path); a
  guest who owns media while the survivor has no user row here *yet* raises
  `MergeTargetNotReady`, so the outbox redelivers instead of marking the
  uploads delivered-and-lost. A malformed or missing id is logged and ACKed —
  including `ValidationError`, which Django raises for an uncoercible UUID and
  which is not a `ValueError`, the guard a poison payload otherwise escapes
  through and loops on forever.
- **Quota is deliberately not consulted.** Refusing to carry media over
  because the survivor would exceed `MAX_BYTES_PER_OWNER` would strand exactly
  what this handler exists to save; the ceiling is enforced at their next
  upload, which is where it belongs.
- `schemas/consumes/user.merged.json`, the MODULE.md action table and the
  README consume list carry the contract; `tests/test_user_merged.py` pins the
  four bus-consumer properties (moves the rows, a redelivery moves nothing
  more, every malformed shape ACKs, an event about users with no media here
  does nothing) plus `stapel_core.lifecycle.E001` going green, so the pair
  cannot be broken again without a red test.

Requires no new stapel-core API; the E001 check that names the gap ships in
stapel-core 0.52.1.

## 0.17.1 — 2026-08-26

**The shipped default failed our own boot check.** `ALLOWED_IMAGE_EXTENSIONS`
had carried `.bmp` since the setting existed, and libvips has **no native BMP
reader** — `bmpload` does not exist; BMP is read only through `magickload`,
from an ImageMagick module that the `pyvips[binary]` wheels do not carry. So a
stock `pip install stapel-cdn[images]` host that had configured *nothing* got
`stapel_cdn.images.E004` from `manage.py check` and could not boot until it
overrode the setting. E004 was right — a setting advertising a format the
deployment cannot decode is exactly the defect it was added for in 0.10. The
default was wrong: it advertised, on every host, a format the library's own
install instructions do not produce a decoder for.

- **`ALLOWED_IMAGE_EXTENSIONS` default is now what a stock install decodes**:
  `.jpg .jpeg .png .gif .webp .avif .heic .heif`. `.bmp` is out; `.avif` is in,
  because it comes through the same `heifload` that already backed the
  `.heic`/`.heif` the default advertised. Measured on `python:3.12-slim` +
  `pyvips[binary]` (libvips 8.18.6): `jpegload`, `pngload`, `gifload`,
  `webpload`, `heifload`, `tiffload`, `svgload` registered — `bmpload`,
  `magickload`, `jxlload`, `jp2kload` not.
- **E004 is unchanged and still probes `.bmp`.** Nothing was loosened: `.bmp`
  keeps its entry in `decoders.VIPS_LOADERS`, so a deployment that *widens*
  the list (BMP via ImageMagick, or `.tif`/`.svg`/`.jxl`/`.jp2`) is still told
  at boot whether its own libvips build can honour what it just declared,
  instead of an uploader being told their file is invalid. The check was doing
  its job; the value it was checking is what changed.
- **A test pins the property, not the incident**: the *shipped default* is run
  through the real `VIPS_LOADERS` table against a simulated stock
  `pyvips[binary]` operation registry, so a future extension added to the
  default without a decoder behind it fails here rather than on a user's first
  boot. Skip-safe where libvips is absent.
- Extension lists in the upload serializer's `help_text` and the admin form's
  `accept` attribute follow the default (`bmp` -> `avif`).

### Also

- **`stapel-tools` is declared in the `test` extra**, and CI runs
  `stapel-sibling-lint . --strict` with `STAPEL_TEST_STRICT_SIBLINGS=1`. The
  suite imports `stapel_tools` (the llms.txt and capabilities emitters are
  driven against this repo's own docs in `tests/test_contract.py` and
  `tests/test_capabilities_surface.py`) while `pyproject.toml` declared it
  nowhere — collection succeeded here only because a sibling checkout happened
  to be installed on the box. SIB001, fixed and now gated.

## 0.17.0 — 2026-08-24

**Describe was unreachable from a browser.** 0.16.0 shipped the whole
render-metadata contract as `cdn.describe` / `cdn.describe_many` — comm
Functions, dispatched over the bus. A browser has no bus. So a client could
see `render_meta` only for something it had *just uploaded itself* (inline in
the upload response), or for whatever a consuming module chose to denormalize
into its own serializer. A chat bubble holding somebody else's
`<prefix>/<hash>` had nothing to draw, and an attachment renderer was not
expressible on the front end at all — which the cdn-react audit named as the
structural reason `chat-react` ships none. This release is the missing
transport, and nothing else: the contract itself is unchanged.

### Added — `POST /cdn/api/v1/describe/`

```
POST /cdn/api/v1/describe/   {"refs": ["avatar/<hash>", "video/<hash>", ...]}
200                          {"items": {"<ref>": {…snapshot…}}, "missing": ["<ref>"]}
```

The same snapshot, the same ceiling, the same posture as the comm Function,
because it is literally the same function: the batch body moved into
`services.describe_refs`, and `cdn.describe_many` and this endpoint are two
transports over it. The OpenAPI response schema is built from the same
`render_meta` emitter the upload serializers use (`serializers.
render_meta_schema`), so the two cannot describe different objects either.

- **50 refs** per call (`metadata.DESCRIBE_MANY_LIMIT`, moved there from
  `functions.py` so the endpoint and the serializer can read it without
  importing the comm module). Duplicates collapse **before** the ceiling.
- **Unknown refs are data**: deleted, never stored, or malformed — all of them
  come back in `missing` with a `200`. A page with one dead attachment still
  renders the other thirty-nine. A malformed ref is not a `400` either; one
  bad entry must not cost the caller its other forty-nine snapshots.
- Over the ceiling: **`error.400.too_many_refs`** (new key) with `count` and
  `max` in the params — the fix is mechanical, page the batch.
- Over the rate: `error.429.too_many_requests` with `retry_after` **and** a
  `Retry-After` header. DRF's bare English `detail` was the one refusal shape
  this module did not otherwise emit; every refusal here is a registered,
  localizable key.

### Added — the guard and the rate are settings, not literals

- **`DESCRIBE_PERMISSIONS`** — dotted paths, resolved at request time,
  defaulting to `stapel_cdn.permissions.IsAuthenticatedOrService`: the seam
  `FileExistsView` already uses (signed in, guest sessions included, or an
  internal service call), named as a single importable class because a DRF
  permission *list* means "all must pass" and cannot spell an OR. Pinning
  `permission_classes` on a subclass still wins — the setting is the default,
  not a ceiling.
- **`DESCRIBE_THROTTLE`** (`60/min`) and **`DESCRIBE_ANON_THROTTLE`**
  (`10/min`, dormant under the default guard, the only brake once it is
  opened). Batch size is response size here, so the rate bounds bytes.

**Why that guard is wide enough to answer for refs the caller did not
upload** — which is the whole case the endpoint exists for: a ref is
`<prefix>/<sha256>`, so naming one is already evidence the caller was given
it, and the snapshot is geometry, duration and a ≤4 KB inline preview. It
carries **no uploader identity, no filename, no `refs[]`** — that is the
difference from `FileExistsView`, which returns the entire row and therefore
stays scoped to `uploaded_by`. A deployment that will not accept even that
sets `DESCRIBE_PERMISSIONS` to `IsServiceRequest` and keeps describe
service-side; one with public media opens it to `AllowAny`.

### Added — boot checks for the new seam (`checks.E005`, `checks.W012`)

Both settings are read per request, which is what lets a host swap them
without subclassing a view and also what would turn an authoring mistake into
a 500 on every attachment a page tries to draw. So, exactly as `W009` does for
the media-kind registry, they are checked at boot:

- **`E005`** — a `DESCRIBE_PERMISSIONS` entry that does not import, or a rate
  DRF cannot parse. Either one means this deployment cannot serve `/describe/`
  at all, which is an operator's problem and must be heard at boot.
- **`W012`** — an **empty** `DESCRIBE_PERMISSIONS`. DRF reads no permission
  classes as "everyone passes", so a blank list publishes the endpoint to
  anonymous callers. `AllowAny` says the same thing on purpose and is silent;
  a blank does not.

### Contract

`docs/schema.json` grows one operation (`describe_media`, 9 paths / 10
operations) and `docs/errors.json` one key (54). Nothing existing changed:
the `render_meta` schema is byte-identical after the emitter refactor.

**For the react pair:** `@stapel/cdn-react` can now resolve `render_meta` for
any ref it holds, which unblocks the attachment renderer in `chat-react` and
retires the "stapel-cdn generates no inline blur placeholder" claim in
`src/model/refs.ts`. Regenerate against 0.17 and bump the pinned contract.

## 0.16.0 — 2026-08-24

**An attachment a UI can draw without asking twice.** Reviewing a live
product, the owner named the gap precisely: every media attachment must carry
what a renderer needs *in the payload it already has* — the aspect box to
reserve, the byte size, something to show while the real bytes load, and, for
time-based media, how long it runs. Anything missing became either a request
made mid-scroll or a box that resized under the reader's thumb. This release
is that metadata, generated at ingest, stored, and served through one contract
(SERVICE-BACKLOG §35 item 9а).

### Added — the render-metadata contract

`cdn.describe` grew from a five-field sketch into the full snapshot, and
`cdn.describe_many` batches a whole page of attachments into one call:

```
{ref, kind, mime, ext, bytes, width, height, aspect, square, animated,
 duration_ms, preview_b64, preview_kind, poster_url,
 meta_status, meta_reason, variants[]}
```

The same object is returned by `cdn.describe`, `cdn.describe_many`, the new
`render_meta` field on the image/video/file serializers, and
`stapel_cdn.metadata.build_render_metadata()` in-process — one shape, so an
HTTP client and a service caller cannot drift apart. Existing keys are
unchanged; everything here is additive.

Per media type:

- **images** — `width`/`height`/`aspect`/`bytes` plus `preview_b64`: a 16px
  WebP blur-up (LQIP), produced in the **same libvips pass** that writes
  `16.webp`. The thumbnail ladder now encodes into memory once and writes
  those same bytes to disk, so the placeholder costs no second decode and no
  re-read of the file just written;
- **GIFs** — the same, plus `animated: true`, decided by the kind registry;
- **video** — `VideoProcessingService.process_video` is no longer a stub: one
  `ffprobe` call for dimensions and duration, one `ffmpeg` frame extraction
  that feeds both `MEDIA_ROOT/video/<hash>/poster.webp` and the inline micro
  poster. (The rendition ladder — `variant_240`…`variant_2160` — is still not
  implemented, and the module still says so rather than implying otherwise.);
- **voice messages** — `AudioProcessingService.extract_metadata`: duration
  from `ffprobe` and a waveform strip rendered by `ffmpeg`'s `showwavespic`,
  inlined as base64. Queued from `post_save` like the image pipeline, never
  run on a request thread;
- **documents** — `mime` and `ext`, with `preview_kind: null` so a client
  knows nothing is pending rather than guessing.

### Added — media kinds are an open registry, not an enum

`STAPEL_CDN["MEDIA_KINDS"]` (`stapel_cdn.kinds`), merged over the builtins
`image`/`gif`/`video`/`audio`/`file` with the house semantics: an entry
replaces a builtin, `None` removes one. A kind decides what `preview_b64`
holds (`blur`/`poster`/`waveform`/none) and whether the object moves —
stickers, and whatever comes after them, are a dict literal in a host's
settings rather than a release here. Resolution is by model, narrowed by
extension and (for images) `Image.type`, most specific first with ties broken
by name so the answer never depends on dict ordering. A malformed entry is
`checks.W009`, not a 500 on somebody's attachment.

### Added — a byte budget that downgrades, then refuses

`STAPEL_CDN["MICRO_PREVIEW_MAX_BYTES"]`, default **4096 bytes**, measured on
the finished `data:` URI — base64 expansion included, i.e. exactly what lands
in a JSON payload. A 16px WebP LQIP is ~300-800 B and a 240x40 waveform strip
~1.5-3 KB, so the default is roughly 5x headroom and bounds a 40-attachment
chat page at ~160 KB.

Enforcement is **downgrade-then-refuse**, never truncation: re-encode down the
WebP quality ladder (85 → 60 → 40), re-render the waveform at the smaller
strip size, and if it still does not fit — no preview at all, with
`meta_reason: "preview_over_budget"`. A truncated base64 string is a broken
image in every consumer; a `null` with a named reason is a placeholder every
consumer already draws. The ceiling is applied on **read** as well as at
ingest, so lowering the setting stops shipping older, larger payloads
immediately instead of after a backfill. `cdn.describe_many` is capped at 50
refs per call, because batch size is response size.

### Added — degradation always has a name

Every gap in the snapshot is accompanied by `meta_status`
(`ok`/`partial`/`missing`) and `meta_reason`, one of `not_generated`,
`decoder_missing`, `preview_over_budget`, `source_missing`, `encode_failed`,
`ffprobe_missing`, `ffmpeg_missing`, `probe_failed`, `render_failed`,
`tool_timeout`. There is no path that returns an unexplained null, and no path
that fabricates a measurement: an unmeasured duration is `null`, never `0`.
All ffprobe/ffmpeg use goes through one seam (`stapel_cdn.probes`) with a
timeout on every call (`MEDIA_TOOL_TIMEOUT`), fixed argv and never a shell.

### Added — `manage.py cdn_backfill_media_meta`

The pass over everything stored before this release. Idempotent and resumable
by construction — the candidate query *is* the resume token (only rows still
missing a preview, paged by a primary-key cursor), so a crash halfway is
resumed by re-running the same command and a second run over a finished table
writes nothing. `--limit` drains a large table in bounded slices; `--dry-run`
counts; a row that cannot be completed records its named reason and is counted
with a per-reason tally rather than retried in a loop or reported as success.
`--retry-degraded` re-attempts those rows — the normal sequence after
installing ffmpeg on a deployment that stored a month of voice messages
without it. `retry_unprocessed` now covers videos and recordings too, for the
same reason.

### Added — boot checks for a missing media tool

- **`checks.W009`** (`stapel_cdn.kinds.W009`) — a `MEDIA_KINDS` entry that
  does not parse;
- **`checks.W010`** (`stapel_cdn.media.W010`) — ffmpeg without ffprobe, or
  ffprobe without ffmpeg. E002/E003 probe for the pair; a split install passes
  them and then produces attachments with a waveform and no duration;
- **`checks.W011`** (`stapel_cdn.media.W011`) — an inline-preview budget that
  is not a positive number, so the shipped default is what actually bounds the
  payload;
- **E002/E003** now say what is actually lost when ffmpeg is absent (no
  aspect, no duration, no poster; no waveform) and point at
  `--retry-degraded`.

### Changed

- **`Video.is_processed` now means measured facts exist**, not "the pass was
  called". Through 0.15 `process_video` set it unconditionally while doing no
  work — the same class of untruth as a 201 whose URLs 404. A video the pass
  could not probe stays `is_processed=False` with a named `meta_reason`, so
  the backfill and `retry_unprocessed` can pick it up once the deployment has
  the binary.
- **`Video.poster_url` is `None` until the poster file exists**
  (`Video.has_poster`) — never a URL derived from the hash alone.
- **`aspect` is rounded to 6dp**, so the same image always serializes to the
  same JSON number.
- **`SerializerSeamMixin` is imported from `stapel_core.django.api.views`**
  (core 0.41.0 hoisted it into the canon); the byte-identical local copy is
  gone. Minimum `stapel-core` is now **0.41.0**.
- **`build_render_metadata` moved to `stapel_cdn.metadata`** and is still
  re-exported from `stapel_cdn.services` — every existing import keeps
  working.

### Migration

`0007_media_render_metadata` — pure expand: `preview_b64` + `meta_reason` on
`Image`/`Video`/`Audio`, `has_poster` on `Video`, all with defaults. Existing
rows read as "never generated", which is exactly the candidate set the
backfill walks, so no marker column and no data migration were needed.

## 0.15.0 — 2026-08-24

**A 201 whose URLs 404 forever.** Two defects, one live incident: a fleet's
image pipeline was dead and nothing — not a log line, not a status field, not
a boot check — said so. The upload endpoint answered `201 Created` with the
complete ladder of `variant_*_url`s, because those URLs are computed from
`<type>/<hash>` and exist as strings the instant the row does. The worker that
was supposed to write the files behind them was never listening.

### Fixed — the variant queues were literals nobody could see

`tasks.py` decorated its two generation tasks `@shared_task(queue="thumbnails")`
and `@shared_task(queue="previews")`. Those strings were the entire routing
policy of this library, unreachable from any setting. A deployment that shards
work per service by setting `CELERY_TASK_DEFAULT_QUEUE` — the ordinary way to
shard, one worker per queue — had **zero consumers** on either name. Messages
were published and never delivered; the images stayed unprocessed forever.

- **`STAPEL_CDN["THUMBNAILS_QUEUE"]` / `["PREVIEWS_QUEUE"]`** (default `None`).
  `None` is not "queue named None": the send carries **no** `queue` option at
  all, so the task lands on the app's own default queue and a vanilla
  `celery -A app worker` drains it with zero configuration. A fleet that shards
  sets the names its workers consume. Resolved per send, not at import — a
  value frozen at decoration time could neither see a host's final settings nor
  be overridden in a test.
- Sends now go through `apply_async` (`.delay` cannot carry a queue option).
  The registered task names are unchanged and pinned explicitly
  (`THUMBNAILS_TASK_NAME`, `PREVIEWS_TASK_NAME`, `RETRY_TASK_NAME`), so a
  deployment's existing `task_routes` keeps matching.
- **`checks.W008`** (`stapel_cdn.tasks.W008`) warns when those settings name a
  queue that nothing Django-visible corroborates — `CELERY_TASK_QUEUES`,
  `CELERY_TASK_DEFAULT_QUEUE`, `CELERY_TASK_ROUTES`. It is deliberately narrow
  and says so: a library cannot read a compose file, a systemd unit or a
  worker's `-Q`, so it reports what it can see and names where the other half
  lives — ADO-class verification over the deployment, in stapel-tools
  (`stapel-adoption-lint`), the same family as ADO005. Silent in the default
  single-queue posture.
- **`tasks.get_cdn_beat_schedule()`** — the beat entry for `retry_unprocessed`,
  the safety net that re-queues images stuck at `is_processed=False`. It existed
  as a periodic task with nothing to schedule it; the cadence is now
  configuration (`STAPEL_CDN["RETRY_UNPROCESSED_SCHEDULE"]`, default every 5
  minutes) and a host wires one dict into `CELERY_BEAT_SCHEDULE`.

### Added — `variants_status`, so a response stops claiming what it cannot know

The other half of the same incident: nothing in the 201 distinguished "these
variants are being generated" from "these variants will never exist". Both
states serialized identically, down to the byte.

- **`variants_status`** (`"pending"` | `"ready"`) and **`variants_ready_at`**
  (nullable) on `ImageSerializer` — so they appear on the upload response, on
  the `already exists` 200, and on every later read of the media ref
  (`/file-exists/` serializes through the same DTO). `variants_status` is
  derived from `is_processed` rather than stored beside it: two columns for one
  fact drift, and the fact already had an owner.
- `tasks.generate_previews` stamps `variants_ready_at` in the same save that
  flips `is_processed`. A failed generation leaves both alone — the row stays
  `pending` rather than advertising a ladder that is not there.
- New migration `0006_image_variants_ready_at` (additive, nullable, indexed).
- The endpoint description now tells a consumer to gate on it before rendering
  a variant URL, and the schema carries the enum. Frontend pairs read it from
  the contract; nothing in stapel-react changed in this release.

**Widening a shipped DTO is a minor bump under pre-1.0 semver**, hence 0.15.0
rather than 0.14.1.

**Hosts must:** nothing, if they run a single default-queue worker — that case
now works where it silently did not. A fleet that shards queues sets
`STAPEL_CDN["THUMBNAILS_QUEUE"]` / `["PREVIEWS_QUEUE"]` to the names its workers
consume, and every fleet should wire
`**stapel_cdn.tasks.get_cdn_beat_schedule()` into `CELERY_BEAT_SCHEDULE`.

## 0.14.0 — 2026-08-23

**Erasure stops being account-only.** This module was the one data owner in
the fleet that already receipted an account erasure — and that was all it
could answer. A deleted recording, a deleted workspace or a single deleted
file left their objects in the bucket, because `user.deleted` is the only
subject that event can name. stapel-gdpr 0.5.0 keys erasure by a subject
(`{subject_type, subject_key}`) and names owners that stop answering
(`gdpr.W006`), so this release answers for all four subjects the spec
assigns to `media` and proves it is listening.

### Added — subject-scoped erasure (`account`, `workspace`, `file`, `recording`)

- New `erasure.py`: `erase(subject_type, subject_key) -> counts`.
  - **`file`** — `subject_key` is a media ref `<prefix>/<hash>` (what
    `cdn.import_from_url` returns and `cdn.media_exists` takes). A ref names
    *content*, so every row over those bytes is deleted and the blob with
    them; references still attached are counted (`refs_stranded`) and logged
    rather than treated as a reason to keep the bytes.
  - **`recording`** / **`workspace`** — `subject_key` is the entity id, and
    **no refs have to be passed in the request**: the row's own `refs` list
    (`<service>/<entity_type>/<entity_id>`, the format `cdn.refs_sync`
    writes) is the reverse index. The entity's reference is dropped wherever
    it appears, whichever service wrote it; an object left with no reference
    at all is destroyed with its blob, an object another entity still uses
    keeps serving — the refcount discipline account erasure already had.
  - **`account`** — the existing `CDNGDPRProvider.delete()` policy, now
    reached through the same entry point.
- New consumers in `actions.py`, both in one module — that co-location is
  what makes an `alive` answer evidence the erasure path is *consumed*
  rather than that a container is deployed: `gdpr.erasure.requested` → the
  erase above plus a `gdpr.section.erased` receipt `{owner: "media",
  subject_type, subject_key, receipt_id, counts}` emitted in the same
  transaction; `gdpr.owner.probe` → `gdpr.owner.alive {owner,
  subject_types}`.
- Contracts committed: `schemas/emits/{gdpr.section.erased,
  gdpr.owner.alive}.json` (this module had no `schemas/emits/` at all) and
  `schemas/consumes/{gdpr.erasure.requested,gdpr.owner.probe}.json`.
- `CDNGDPRProvider.delete()` returns `{objects_removed, objects_anonymized}`
  (it returned `None`) — the counts an `account` receipt carries. The base
  `GDPRProvider` ignores a return value, so the orchestrator's in-process
  path is unaffected.

Host wiring (one line, no new setting here):

```python
STAPEL_GDPR = {"DATA_OWNERS": {"media": ["account", "workspace", "file", "recording"]}}
```

**Minor, not patch**: new public module (`stapel_cdn.erasure`), two new
consumed actions, two new emitted ones, and a provider method that now
returns a value.

### Fixed — account erasure skipped `Audio` entirely

`purge_unreferenced()` and `delete()` looped over a hardcoded `(Image,
Video, File)`. `Audio` was added to this module after that loop was written,
so a user's audio recordings — rows *and* bytes — survived their own account
erasure, and the closure was certified anyway. Both now iterate
`erasure.media_models()`, the one place the media model set is named.

### Deprecated — `user.deleted`

Still consumed and still receipted in its 0.4.x shape (`{user_id,
correlation_id, service}`), so a host on the older orchestrator keeps
completing; the erasure itself is now routed through `erase("account", …)`.
stapel-gdpr emits it alongside `gdpr.erasure.requested` for one minor and
removes it in its 0.6.0; this handler goes with it. Two receipts for one
correlation_id are idempotent on the gdpr side — they land on the same part.

## 0.13.0 — 2026-08-22

**`POST /upload/image/` and `POST /images/product/upload/` now agree on
"product."** The generic endpoint stored `type="product"` unconditionally,
never checking it against `STAPEL_CDN["ASSET_TYPES"]` the way
`TypedImageUploadView` already does for its caller-chosen type. On the
shipped default (`ASSET_TYPES = ("avatar",)` only), that meant a POST to
`/upload/image/` created an `Image` row whose `type` wasn't a member of its
own model's choices — and wasn't a member of `docs/schema.json`'s
`TypeEnum` either, which is generated from the same setting — while a POST
of the identical string to `/images/product/upload/` correctly 400'd. One
endpoint silently accepted what the other, correctly, refused.

### Fixed

- `ImageUploadView.post` now validates `"product"` against
  `STAPEL_CDN["ASSET_TYPES"]` before touching the upload, the same guard
  `TypedImageUploadView` runs for its `image_type` path parameter —
  `error.400.invalid_image_type` on a deployment that never added
  `"product"`. This package's own default library, config-driven `ASSET_TYPES`
  (conf.py) was always the intended single source of truth for what
  `Image.type` may hold (MODULE.md: "`TypedImageUploadView` and
  `RandomImageView` validate against it"); the generic endpoint was the one
  path that didn't. The enum wasn't stale — the view was.
- `413` was returned by the three image upload endpoints
  (`ImageUploadView`, `AvatarUploadView`, `TypedImageUploadView`) whenever
  `STAPEL_CDN["MAX_IMAGE_SIZE"]` was exceeded, but only `VideoUploadView`
  declared it in `responses`. All three now declare `413` alongside `400`/
  `401`/`500`, matching what they already return.

### Docs

- MODULE.md anti-patterns: documented, explicitly, that `file/exists/`'s
  owner-scoping (`uploaded_by=request.user`, unconditional) and
  `refs/sync/`'s `IsServiceRequest` are deliberate — there is no public
  "read media by ref" HTTP surface, by design. A consumer that needs
  another principal's media metadata resolves it server-side via
  `cdn.describe`/`cdn.media_exists` and denormalizes into its own response
  (the pattern `@stapel/cdn-react` already had to work around by treating
  refs as opaque strings — the storefront spec §13.6 item 10). Raw
  bytes/variants stay reachable over the public media route by URL
  regardless, subject only to `PRIVATE_MEDIA_PREFIX`.

**Upgrade note.** A deployment that has been relying on `/upload/image/`
silently storing `type="product"` **without** `"product"` in
`STAPEL_CDN["ASSET_TYPES"]` now gets `400 error.400.invalid_image_type`
from that endpoint instead. Add `"product"` (or whatever value that
deployment uses) to `ASSET_TYPES` to keep the endpoint working — the
existing rows are unaffected, and any deployment that already configured
`ASSET_TYPES` to include it (as this package's own test suite always has)
sees no behavior change at all.

## 0.12.0 — 2026-08-22

**This module now emits its own contract triad.** `docs/schema.json`,
`docs/flows.json` and `docs/errors.json` did not exist before this release —
the Makefile said so out loud, and `tests/test_capabilities_contract.py`
called stapel-cdn "the one module with no schema/flows/errors emitter" —
which blocked the react codegen pipeline (`gen:api`/`gen:errors`/
`gen:manifest`) for any `-react` pair generated against this module
(the storefront spec §1.8, §3.10, A1).

### Added

- `_codegen.py` + `_codegen_settings.py` + `codegen_urls.py`: a
  single-module `{cdn + core}` Django harness that emits
  `docs/{schema,flows,errors}.json` at the canonical `/cdn/api/v1` prefix,
  the same mechanism stapel-search/-chat/-forms already use. `make
  contract` / `make contract-check` now cover the triad in addition to the
  existing `surface`/`docs/llms.txt` gates. `docs/capabilities.json`'s
  `provides`/`axes`/`extension_points`/`requires` stay hand-authored — a
  full generator for that document is a separate, tracked project.
- `docs/schema.json` (8 paths — `error-keys/` stays undescribed on purpose,
  the stapel-translate collector's internal listing, not a product route),
  `docs/flows.json` (`[]` — no `@flow` is declared yet, same state as every
  other contract-complete module today), `docs/errors.json` (53 keys: 11
  owned by this module, the rest inherited from stapel-core).
- `tests/test_contract.py`: every mounted route is described in
  `docs/schema.json`; every `CDN_ERRORS` code is declared with the
  correct `owner`.

### Changed

- **Dependency floor:** `stapel-core>=0.24.0` → `>=0.26.0`. Emission needs
  `generate_error_keys`'s `owner` field on every entry (0.26.0+); on 0.24.0
  the key was missing outright rather than carrying `owner: null`, and the
  new drift gate requires it.
- Three fields that used to fall back to an untyped `JSONField` now declare
  their real shape: `Image.variants_meta` is `array[{tier, branch, url,
  width, height}]` (one fixed shape, not a polymorphic union — models.py
  already documented it precisely); `FileExistsResponse.file` is a `oneOf`
  of `Image`/`Video`/`FileModel` (the concrete type is a sibling `type`
  field in the same envelope, so it can't carry an OpenAPI
  `discriminator`, but `oneOf` alone is still real typing); `FileModel.refs`
  is `array[string]` (opaque `service/entity_type/entity_id` ref keys).
  Response bytes are unchanged; only the declared OpenAPI type is.

## 0.11.0 — 2026-08-14

### Security — the video intake gets the bounds every other intake already had

`POST /cdn/api/v1/upload/video/` had **no size cap at all**, and no setting to
give it one. The whole request body was read and SHA-256'd before anything was
checked; the extension allowlist ran after that, and the per-owner byte quota —
which a deployment may switch off — was the only ceiling underneath. Meanwhile
the endpoint's own OpenAPI description told callers **"Maximum file size:
100MB"**: documentation asserting a limit nothing enforced.

It was also the one intake path that never looked at the bytes. The image path
decodes, the generic path sniffs; a `.mp4` whose leading bytes are HTML or a
script was stored under the media root and served from the media origin, where
a browser runs what it is handed regardless of the name.

- **New `STAPEL_CDN["MAX_VIDEO_SIZE"]`, default `100 * 1024 * 1024`** — the
  number the endpoint has been claiming all along. Enforced *before* hashing;
  over it the answer is `413`.
- The video path now runs `sniff_is_active_content()` like the generic path,
  and its extension allowlist moved ahead of the hash.
- A size cap no longer skips a file that cannot state its size. The old form
  (`if uploaded_file.size and uploaded_file.size > cap`) treated a `size` of
  `None` as "small enough"; an unknown size is now refused on both the image
  and video paths. `size == 0` is still not over any ceiling.

**Upgrade note.** A deployment that accepts videos larger than 100MB now gets
`413` for them. Raise `STAPEL_CDN["MAX_VIDEO_SIZE"]` to whatever that
deployment actually intends to store — the point of the change is that the
number is now stated somewhere and enforced, not that 100MB is right for
everyone.

The `**Maximum file size:** 100MB` line in the image/avatar/typed-image
endpoint descriptions was wrong in the other direction (`MAX_IMAGE_SIZE` is
20MB) and now names the setting instead of a stale literal.

### Security — the generic intake's MIME allowlist is no longer opt-out-able

Two halves of the same hole, both in `GenericFileUploadView`:

```python
if content_type and content_type not in set(ALLOWED_FILE_MIME_TYPES):
```

The allowlist ran **only when the caller volunteered a Content-Type**. Omit
the part header and the check was skipped entirely — a gate any client could
decline by saying nothing. And the shipped list ended with
`application/octet-stream`, the universal "some bytes" type any client may
declare for anything, which reduced the gate to a no-op by construction: every
payload the list excludes passes it by naming that.

- **An upload that declares no Content-Type is now refused.** Absent is not
  allowed.
- **`application/octet-stream` is out of the default
  `STAPEL_CDN["ALLOWED_FILE_MIME_TYPES"]`.**

**Upgrade note.** Clients that upload documents without a Content-Type, or
that label everything `application/octet-stream`, now get `400`. The fix in
almost every case is the client sending the real type. A deployment that
genuinely intakes opaque binaries opts back in explicitly:

```python
STAPEL_CDN = {
    "ALLOWED_FILE_MIME_TYPES": (*DEFAULTS["ALLOWED_FILE_MIME_TYPES"],
                                "application/octet-stream"),
}
```

Note what that does *not* buy back: a declared type is still not evidence
about the bytes, and `sniff_is_active_content()` refuses executable content
under any declared type.

`CONFIG.MD` also gains the rows 0.10's ownership/generic-intake work never
added: `DEDUP_SCOPE`, `MAX_OBJECTS_PER_OWNER`, `MAX_BYTES_PER_OWNER`,
`MAX_FILE_SIZE`, `ALLOWED_FILE_EXTENSIONS`, `ALLOWED_FILE_MIME_TYPES`,
`PRIVATE_MEDIA_PREFIX`.

### Security — removing a per-owner ceiling is now something you have to say

`quota_exceeded()` read its ceilings as `int(cdn_settings.X or 0)` and treated
0 as "unbounded", so `0`, `None`, `""` and a missing key **all** meant "no
ceiling" — three of the four by accident rather than by intent. An empty
environment variable, or a refactor that drops a key, silently removed the
storage ceiling of a module whose identities cost one POST to mint. (A
non-numeric value was worse still: `int("lots")` raised `ValueError` out of
the upload path, i.e. a 500 on every upload.)

It also exempted the one principal it could not measure: `if
owner_id(principal) is None: return None`. No owner means no usage to count
against, which is exactly why that caller needs refusing rather than waving
through — its effective ceiling was infinite.

- **`STAPEL_CDN["MAX_OBJECTS_PER_OWNER"]` / `["MAX_BYTES_PER_OWNER"]` accept
  the string `"unlimited"` to remove a ceiling.** That is the only thing that
  removes one.
- Any other unusable value (`0`, `None`, `""`, a word) **falls back to the
  shipped default** — 1000 objects / 2 GiB — instead of to "no ceiling", and
  **`checks.W007`** names it at boot.
- A principal with no primary key is refused with
  `error.403.storage_quota_exceeded` and `params.limit == "owner"`.

**Upgrade note.** A deployment that switched its quotas off with `0` is now
back on the shipped default ceilings and will start refusing uploads from
owners past them. Set the value to `"unlimited"` to restore the previous
behaviour deliberately:

```python
STAPEL_CDN = {
    "MAX_OBJECTS_PER_OWNER": "unlimited",
    "MAX_BYTES_PER_OWNER": "unlimited",
}
```

### Security — a failed erasure is no longer reported as an erasure

`purge_unreferenced()` wrapped the only step that removes the actual bytes in
`except Exception: pass`, then deleted the row anyway and counted the object
as removed:

```python
try:
    obj.original.delete(save=False)
except Exception:
    pass          # <- the bytes stayed; the row went
obj.delete()
removed += 1
```

`CDNGDPRProvider.delete()` then returned normally, which stapel-gdpr's
orchestrator treats as a receipt and which lets a closure flip to `DELETED`.
A fail-open in the one path whose whole contract is provable erasure — and an
unrecoverable one, because the row is the only record of where the file is, so
a failed erasure became personal data nobody can ever locate again.

- A blob that cannot be unlinked **keeps its row** (and its `uploaded_by`, so
  it stays attributable) and is logged at ERROR.
- `purge_unreferenced()` / `delete()` raise the new
  **`stapel_cdn.gdpr.MediaErasureIncomplete`** instead of returning. In
  `handle_user_deleted` that rolls the `gdpr.section.erased` confirmation back
  with it, so the closure stays `DELETING` and at-least-once delivery retries.
  Erasure is idempotent, and an already-missing blob still counts as erased.
- `delete()` raises *before* the anonymisation pass, which would otherwise
  strip `uploaded_by` off objects whose bytes are still on disk.

**Upgrade note.** A deployment with a media root the app cannot write to (a
read-only mount, an S3 policy without `DeleteObject`) now sees account
deletions fail loudly and retry instead of completing. That is the point: they
were completing over data that was never erased. **No opt-out is offered** —
a switch restoring the old behaviour would be a switch for reporting erasures
that did not happen.

### Security — a deployment with no decoder stops storing unverified images

With no libvips installed, `decoders.decode_dimensions()` returns `None` and
`validate_image_file()` degraded to a magic-byte signature check. So
`MAX_IMAGE_PIXELS` — the decompression-bomb cap — was **never reached**, and
nothing confirmed the bytes decode as the image they claim to be. The
degradation was deliberate and documented, and `checks.E001` is red about it,
which is the honest posture; what it was not is a decision anybody made per
deployment.

- **New `STAPEL_CDN["REQUIRE_DECODER"]`, default `True`.** With no decoder,
  image uploads are refused with `error.503.image_decoder_unavailable` — the
  same answer as "this build cannot read that format", because from the
  uploader's side it is the same situation: their file is fine and this
  deployment cannot handle it.
- **The passthrough stays available as the explicit opt-out:**
  `STAPEL_CDN = {"REQUIRE_DECODER": False}` restores the signature-only gate.

**Upgrade note.** A deployment running without libvips (`checks.E001` already
failing) now answers `503` on image uploads instead of storing them. Install
libvips (`apt: libvips-dev` plus `pip install stapel-cdn[images]`), or drop
`"images"` from `ENABLED_SUBMODULES` if it is really file-only storage, or set
`REQUIRE_DECODER` to `False` to keep storing images that nothing verifies.

## 0.10.0 — 2026-08-10

### Changed (BREAKING) — one decoder on the image path; Pillow is gone (#233)

A HEIC avatar was refused on a live deployment with **400 "Invalid image
file"** — and the file was fine. `ALLOWED_IMAGE_EXTENSIONS` declared `.heic`,
the deployment's libvips read HEIC natively (`heifload`), and
`ImageProcessingService` would have processed it. The refusal came from the
*guard*, which decoded with Pillow, which reads HEIF only via the optional
`pillow_heif` package, which was not installed — and whose absence was
swallowed:

```python
try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
except ImportError:
    pass          # <- the deployment's gap, silenced
```

Two decoders, two capability sets, maintained in two places. **The guard was
stricter than the system it guarded**, and it reported the divergence as the
uploader's fault. Adding `pillow_heif` would have fixed this one format and
left the mechanism — they had already drifted in both directions (Pillow read
`.avif`, which libvips builds without libheif do not; libvips reads `.bmp`
only through ImageMagick, which Pillow does natively).

So the fix is the topology, not the package. **libvips is now the only image
decoder in the library, and Pillow is no longer a dependency at all.** The
fast, format-complete decoder had been the optional extra while the slow,
format-incomplete one was mandatory *and* held the gate deciding what ever
reached the fast one. That is inverted, and it is the whole defect.

- **`Pillow>=9.0` removed from `[project] dependencies`.** Every call site
  moved to libvips: `validators.validate_image_file`, `fetch.detect_image_extension`,
  `forms.ImageAdminForm.clean_original`, and the `pillow_heif` registration in
  `apps.CdnConfig.ready` (deleted — libvips needs no registration).
  `stapel-core`'s `PilRenderMetadataProvider` is a separate zero-infrastructure
  read path and is untouched. Pillow remains a **test-only** extra
  (`stapel-cdn[test]`): fixtures are generated with a codec independent of the
  one under test.
- **New `stapel_cdn.decoders`** — the single answer to "what can this
  deployment decode", shared by the validator, the URL-import gate, the admin
  form, `Image.save()` and the boot checks.
- **`ImageAdminForm` HEIC branch deleted.** It skipped decoding entirely
  (Pillow could not read HEIF) and accepted *any* payload named `.heic` on
  trust, storing 1x1 placeholder dimensions. An arbitrary file reached storage
  through the admin as long as it was named right. Now HEIC is validated like
  every other format and reports its real size.
- **`MAX_IMAGE_PIXELS` now means exactly what it says.** Pillow only raised
  above *2x* the configured value, so the effective ceiling was quietly double
  what an operator set. A deployment relying on the old slack must double its
  configured number.
- **Formats follow the libvips build**, not Pillow's table: JPEG, PNG, GIF,
  WebP, TIFF and HEIC/HEIF/AVIF natively; BMP through ImageMagick.

### Added — the deployment's gap is now stated at boot and named at runtime

- **`checks.E001` is tied to `ENABLED_SUBMODULES`** and reworded: `"images"`
  enabled with no importable pyvips is an error naming the system package
  (`apt libvips-dev`), the pip extra (`stapel-cdn[images]`) and the third
  remedy (turn `images` off). Previously unconditional — a deployment running
  stapel-cdn as passthrough file storage was told to install a decoder it has
  no use for. **This is the behaviour change to check if you run cdn without
  images.**
- **`checks.E004`** — libvips is present but *this build* cannot read a format
  `ALLOWED_IMAGE_EXTENSIONS` declares allowed. Names the extension, the missing
  loader, and both remedies (install a libvips that reads it, or stop
  advertising it). Same family as CFG006: a setting the library offers that the
  deployment cannot honour, detectable statically instead of as a 503 on
  somebody's avatar.
- **`error.503.image_decoder_unavailable`** (remediation `contact_support`,
  params `{extension}`) — "this deployment cannot read that format" is an
  operator's problem and no longer wears the uploader's error. `400
  error.400.invalid_format` keeps meaning "your file is broken". Same split as
  stapel-workspaces' `error.503.profiles_not_configured` (env-address-class v2
  §2).

### Fixed — every uploaded image was stored with 1x1 dimensions

`Image.save()` read dimensions from `self.original.path` *before*
`super().save()` wrote the file to storage, so it opened a filename that did
not exist yet and fell into the "unreadable file" branch — for **every format**,
not just HEIC. Verified against a live deployment: the path does not exist at
that point. The §0.3 honest-logging split worked exactly as designed, logging a
per-upload `ERROR`; nobody was reading the logs, so the placeholder shipped
anyway. Dimensions are now read from the open file object the validator just
decoded. Deployments where `process_image` runs had this corrected
asynchronously and saw only the spurious error log; deployments where it does
not kept 1x1 permanently.

### Security

- `detect_image_extension` (the SSRF-hardened URL-import gate) verifies the
  magic-byte signature *and* forces a full libvips pixel pass, replacing
  Pillow's `verify()`. The decompression-bomb cap is applied from the header
  before any pixel is touched.

## 0.9.1 — 2026-08-02

### Added
- `docs/llms.txt` — the fifth contract artifact, an agent-sized slice of
  `docs/capabilities.json`, wired into `make contract` / `make contract-check`
  (badge-canon §3). `docs/capabilities.json` itself stays hand-authored here
  (only its `version` field bumped alongside the package).
- Badge canon in README, classifier 3.14, `migration-lint` enabled in CI.

### Fixed
- `docs/capabilities.json`, `docs/flows.json`, `docs/errors.json`,
  `docs/llms.txt` and `CONFIG.MD` now ship in the wheel via `package-data`
  (#184); previously repo-only, invisible to `--from-installed` tooling.

## 0.9.0 — 2026-07-30

### Changed (BREAKING for anonymous callers) — an upload endpoint stops being open file hosting (#168)

`stapel-core` 0.16 turns the `AUTH_ANONYMOUS` axis into a question this
module never answered, and for a *storage* module it is the sharpest version
of that question. A guest session is `is_authenticated`, so a bare
`IsAuthenticated` gate lets it through — and the anonymous axis removes the
only thing that made an upload endpoint self-limiting, namely an account. A
session costs one unauthenticated POST to mint, so "authenticated upload"
and "open file hosting" become the same sentence. All five upload views were
gated on exactly that bare `IsAuthenticated` (`stapel_core.adoption` W002
reported all five against a real deployment).

The rule they now state:

> **a guest may upload the one artifact it legitimately owns — its own
> avatar — and nothing else.**

**Closed** — `IsNotAnonymousUser`, so an anonymous session gets **403** where
it previously got 201:

- `POST /upload/image/` — general-purpose image intake, bound to nothing the
  caller owns.
- `POST /upload/video/` — the most expensive intake here, with transcoding
  still to come.
- `POST /upload/file/` — 50 MB of arbitrary bytes, no type restriction: the
  plainest open-file-hosting shape in the module.
- `POST /images/{image_type}/upload/` — caller-chosen type is the same
  general-purpose intake wearing a label; a guest that needs an avatar has
  the dedicated route, which is the bounded one.

**Left open, deliberately** — `POST /upload/avatar/`
(`stapel_anonymous_access = ANONYMOUS_ALLOWED`). It is the picture on the
guest's own profile, which `stapel-profiles` already lets a guest have, and
it is a **live surface in a real consumer** (a meeting app's settings screen is
reachable from the header a guest sees, and its profile tab uploads here) —
closing it would have broken a working flow rather than an abuse vector. It
is bounded three ways: the image validator, `MAX_IMAGE_SIZE` /
`MAX_IMAGE_PIXELS`, and SHA-256 deduplication, so re-uploading the same
bytes costs no new storage at all.

Minor, not patch: for a deployment with `AUTH_ANONYMOUS` on this is a
behaviour change on a live surface. Deployments without guest sessions are
unaffected — an ordinary authenticated user passes `IsNotAnonymousUser`
exactly as before.

New `tests/test_guest_surface.py` pins both halves.

### Changed

- Minimum `stapel-core` raised to `>=0.16` (the release that added
  `ANONYMOUS_ALLOWED` / `ANONYMOUS_DENIED`).

## 0.8.2 — 2026-07-26

### Added — `error-keys/` is finally mounted

`CdnErrorKeysView` has existed since the port but no `urls*.py` ever mounted it — in
*any* stapel library. stapel-translate's `error_collector` polls
`/{prefix}/api/v1/error-keys/` on every service, so the whole endpoint class
answered 404 from Django's URL resolver and the collector harvested nothing
while reporting a plain `HTTP 404`. It is now mounted in `urls_v1.py` at
`error-keys/` (v1 canon), service/staff-gated as the base view declares.

Deliberately **not** in the contract triad: `ErrorKeysView` sets
`schema = None` and `/error-keys` is on the flows allowlist, so `make
contract` is a no-op diff — this is infrastructure, not product surface.

### Fixed — `docs/capabilities.json` version drift

The hand-authored `capabilities.json` still said `0.8.0` while `pyproject.toml`
was already at `0.8.1` (this repo has no `make contract` target to regenerate
it). Realigned to the released version.

## 0.8.0 — 2026-07-17

cdn-modularity.md (owner GO, §67): client/server config parity, media
submodule extras (`images`/`video`/`recordings`/`files`) with per-submodule
system checks, and an honest pyvips failure path. Fleet follow-up to
stapel-core 0.12.4 (CdnImageField unfreeze).

### Changed — breaking (pre-1.0: minor = breaking)
- **`STAPEL_CDN["IMAGE_TYPES"]` → `STAPEL_CDN["ASSET_TYPES"]`.** Same
  namespace/semantics (`Image.type` choices, `models.get_image_type_choices`
  callable, accepts `(value, label)` pairs or plain strings) but now the
  **same key** the client-side `stapel_core.django.cdn.CdnImageField`
  reads (core 0.12.4) — a host project sets asset types once, in one dict,
  for both sides of the stack.
- **Default asset types: `("product", "avatar")` → `("avatar",)`.** The
  zero-infrastructure default (cdn-modularity.md §2.1/§5) — no
  marketplace-specific type baked in; a host project adds its own via
  `ASSET_TYPES`. `Image.type`'s field-level `default="product"` is
  unchanged (a static fallback value, not a validated choice) but its
  `help_text` now points at the new config key.
- **`services._IMAGE_PREFIXES` hardcoded `{"product", "avatar"}` set** →
  `_image_ref_prefixes()`, read fresh from `STAPEL_CDN["ASSET_TYPES"]` every
  call. This was a second, independently frozen copy of the exact "half the
  stack is modular, half isn't" gap the spec calls out — just living in the
  ref-resolution service layer instead of a client-side field.
- **`cdn.import_from_url`'s `image_type` validation** now reads
  `ASSET_TYPES` instead of the removed `IMAGE_TYPES` key.

### Added
- **`Audio` model** (`stapel_cdn.models`) — the "recordings" submodule
  (cdn-modularity.md §7.2, coordinator decision): passthrough storage is
  **always** available, no extra required; `is_compressed` tracks the
  separate, still-unimplemented ffmpeg-audio compression pass
  (`services.AudioProcessingService.compress_audio` — a documented stub,
  never silently marks a recording compressed). `AudioAdmin` registered;
  `build_render_metadata`/`_batch_resolve_media` extended for the `audio/`
  ref prefix.
- **`checks.py`** (tag `stapel_cdn`, same pattern as `stapel_core.bus.
  checks` E001): `stapel_cdn.images.E001` — pyvips not importable (fires
  unconditionally; `images` is core, not opt-in). `stapel_cdn.video.E002` /
  `stapel_cdn.recordings.E003` — `ffmpeg` missing while `"video"` /
  `"recordings"` is in the new `STAPEL_CDN["ENABLED_SUBMODULES"]` (default
  `("images",)`).
- **`pyproject.toml` extras**: `video`, `recordings` (both empty — `ffmpeg`
  is a system binary, not a pip package; these extras exist as
  deployment-intent markers, paired with `ENABLED_SUBMODULES`), `files`
  (empty, listed for submodule-table symmetry — no processing, no extra
  needed).
- `STAPEL_CDN["ALLOWED_AUDIO_EXTENSIONS"]` (default `.mp3 .wav .m4a .ogg
  .opus .flac .aac`), `STAPEL_CDN["MAX_AUDIO_SIZE"]` (default 50 MiB).
- `CONFIG.MD` — full `STAPEL_CDN` settings registry (new for this
  package).
- `VideoProcessingService` docstring now documents the ffmpeg-gate/
  VPS-only/poster-canon contract explicitly (same "documented stub, not a
  promise" posture as `stapel_geo.search.elasticsearch.
  ElasticsearchGeoSearchBackend`) — no runtime behavior change.

### Fixed
- **Silent 1x1 image-dimension degradation** (cdn-modularity.md §0.3):
  `Image.save()`'s pyvips dimension extraction was one broad
  `except Exception: pass` — indistinguishable, from the outside, from a
  deliberately tiny image. Now split into two paths, both still falling
  back to 1x1 (`process_image` can retry later) but each logging a loud
  `ERROR` naming the image and the cause: pyvips not installed (a
  deploy/config problem — see `checks.check_submodule_binaries` E001) vs. a
  genuinely unreadable file (corrupt upload, unsupported format).

### Migration
- `0004_alter_image_type_audio` — `Image.type` help_text update (no data
  change) + `Audio` model creation.

## 0.7.1 — 2026-07-17

Fleet follow-up to stapel-core 0.12.0 (legacy shim sweep). No source
changes needed. Full suite green against core 0.12.0.

### Changed
- `stapel-core` dependency ceiling `<0.12` → `<0.13`.

## 0.7.0 — 2026-07-17

Legacy purge (pre-1.0: minor = breaking). Only the current mechanisms
remain; no compatibility shims.

### Removed
- **Legacy flat `CDN_*` settings aliases** (`CDN_MAX_IMAGE_SIZE`,
  `CDN_ALLOWED_IMAGE_EXTENSIONS`, `CDN_MAX_IMAGE_PIXELS`, `CDN_WATERMARK`,
  `CDN_WATERMARK_TEXT`): `CdnAppSettings` is gone, `cdn_settings` is a plain
  `stapel_core.conf.AppSettings`. Configure via the `STAPEL_CDN` dict (or an
  unprefixed flat setting / env var of the same key name).
- **`CDN_ALLOWED_VIDEO_EXTENSIONS` flat setting** replaced by
  `STAPEL_CDN["ALLOWED_VIDEO_EXTENSIONS"]` (default
  `.mp4 .webm .mov .avi .mkv`) — previously required with no default.
- **`models.ImageType` TextChoices** — the authoritative, overridable list
  is `STAPEL_CDN["IMAGE_TYPES"]` via `models.get_image_type_choices`; use
  plain `"product"` / `"avatar"` strings.
- **`Video.variant_720_jpg` field** (migration `0003`, contract-phase) —
  never populated; variants are WebP-only. Dropped from admin too.
- **`ImageProcessingService.generate_image_variants`** backwards-compat
  alias — call `process_image`.
- Stale OpenAPI upload description (720px-JPEG fallback, wrong tier list)
  now documents the real WebP thumbnail/preview ladder.

## 0.6.1 — 2026-07-17

### Changed
- `stapel-core` ceiling raised `>=0.10,<0.11` → `>=0.10,<0.12` (core 0.11
  fleet re-pin: default bus, nav, config-checks, error params/language —
  additive for modules). Suite green against core 0.11.2 (incl. the
  `images`/`s3`/`celery` extras), no code changes needed.

## 0.6.0 — 2026-07-16

Breaking tier semantics (pre-1.0: minor = breaking). Implements the
images-and-cdn.md (§61) aspect-friendly ladder. Alpha policy: **no
compatibility file layouts, no data migrations** — after upgrading run
`manage.py regenerate_media` to rebuild every image's variants under the
new semantics.

### Changed — variant ladder is now aspect-friendly
- **Thumbnail tiers (16/32/64/120) are min-side resized** (`_resize(...,
  axis="min")`): the *smaller* side of the file equals the tier, so square
  avatar/grid slots never upscale regardless of orientation. Previously the
  single ladder resized by height only — a portrait 600×3000 produced a
  24×120 "120px" thumbnail (×5 upscale in a 120×120 slot).
- **Preview tiers (160/240/480/560/720/1080) generate two branches per
  tier**: `{T}w.webp` (width == T) and `{T}h.webp` (height == T), each with
  its own ladder pass — the client picks the branch matching the slot's
  limiting axis (cover/contain × aspect), never upscaling. **560 added** to
  the default ladder between 480 and 720.
- **Square dedup (±1px)**: square images generate only the w-branch; the
  render metadata carries `square: true` (any branch equivalent) instead of
  a duplicate file.
- **`STAPEL_CDN["VARIANT_SIZES"]` replaced** by `THUMBNAIL_SIZES`
  (`(16, 32, 64, 120)`) and `PREVIEW_SIZES` (`(160, 240, 480, 560, 720,
  1080)`). `ImageProcessingService.get_variant_sizes()` removed;
  `get_thumbnail_sizes()` / `get_preview_sizes()` read the new keys.
- **`Image.get_variant_url(size, branch=None)`**: thumbnails resolve to
  `{tier}.webp`, preview tiers to `{tier}{branch}.webp` (default `w`).
  `variant_<size>_url` properties cover the new default ladder (incl. 560).
- **Legacy `720.jpg` fallback removed** (file, `variant_720_jpg_url`
  property, serializer field, admin link). WebP-incapable browsers are not
  a supported target.

### Added
- **`Image.variants_meta` JSONField** (migration `0002`, expand-only):
  per-variant geometry `[{tier, branch, url, width, height}]`, filled by
  the pipeline (branch `null` = min-side thumbnail; previews `"w"`/`"h"`).
  Exposed in `ImageSerializer` as `variants_meta`.
- **`cdn.describe` comm Function** — render-metadata snapshot
  (images-and-cdn.md §5): `{mime, bytes, width, height, aspect,
  duration_ms, preview_b64, square, variants[]}`; `preview_b64` inlines the
  16px micro tier as a `data:image/webp;base64,...` URI (blur-up
  placeholder). `variants[]` = `variants_meta` + the original file. Videos
  report `duration_ms`; generic files report mime/bytes only. Unknown ref
  raises (`LookupError` → `FunctionCallError`).
- **`manage.py regenerate_media`** (`--type`, `--dry-run`) — deletes
  generated variants (old single-ladder files and `720.jpg` included) and
  re-runs the pipeline for every image. The operational launch step of this
  release.

### Changed — HTTP surface (v1 canon, api-versioning.md §2/§6)
- URL set moved to `stapel_cdn.urls_v1` (paths inside unchanged); the root
  `stapel_cdn.urls` now mounts it under the mandatory `v1/` sub-prefix.
  Hosts keep `include('stapel_cdn.urls')` under `.../cdn/api/` — the
  surface becomes `/cdn/api/v1/...`. Bare `/cdn/api/...` no longer exists
  (one-off pre-gate sweep, no deprecation window: the bare path was never a
  published stable contract).

### Fixed
- Shrink-on-load calls now pass an explicit unbounded free axis —
  `vips_thumbnail` defaults `height` to `width` (square bounding box),
  which silently made ladder loads max-side-bound instead of
  axis-bound.
- Admin variant-size display resolved files under the wrong directory
  (`images/` instead of `<type>/`) — file sizes now show for existing
  variants.

## 0.5.3 — 2026-07-16

### Fixed
- **`user.deletion_initiated` is now actually handled.** The consume schema
  (`schemas/consumes/user.deletion_initiated.json`) was declared with no
  `@on_action` handler — a silent contract lie (2026-07-16 audit). The new
  handler purges the user's *unreferenced* media (`refs == []`, binaries +
  rows) at grace start via `CDNGDPRProvider.purge_unreferenced()`; media
  referenced by live content keeps serving and keeps its ownership link
  until `user.deleted` — the closure grace period is cancellable
  (platform precedent: stapel-notifications' soft grace actions, "full
  erasure stays on `user.deleted`"). Idempotent.
- **`user.deleted` now confirms erasure to the gdpr orchestrator.** In the
  remote-deletion protocol the payload carries a `correlation_id` and the
  orchestrator waits for a `gdpr.section.erased` confirmation per service —
  the cdn handler never sent one, so the closure's `media` part stayed
  incomplete and the closure hung in DELETING forever. The handler now
  emits `gdpr.section.erased` (`service: "media"`) in one transaction with
  the erasure; without a `correlation_id` (monolith in-process path)
  nothing is emitted, as before.

### Changed
- `CDNGDPRProvider.delete()` refactored: the unreferenced-purge half is the
  new public `purge_unreferenced()` (shared with the grace handler);
  behavior of `delete()` unchanged (purge orphans + anonymize referenced).

## 0.5.2 — 2026-07-16

### Fixed
- Dependency pin: `stapel-core` requirement was still `>=0.8,<0.9` — three
  releases behind every other stapel-* module (`>=0.10,<0.11`, matching
  stapel-auth / stapel-profiles) and behind the 0.10.1 production fix
  (`users_user.avatar` URLField widening). Bumped to `>=0.10,<0.11`. Full
  suite (275 tests) passes unchanged against core 0.10.1 — no code changes
  were needed.

## 0.5.1 — 2026-07-06

### Security
- `cdn.import_from_url` SSRF hardening: `_ip_is_forbidden` was **not**
  unwrapping the NAT64 well-known prefix (`64:ff9b::/96`, RFC 6052) before
  checking `is_global`, so a forbidden IPv4 address (loopback, RFC1918, the
  `169.254.169.254` cloud-metadata address, or CGNAT) smuggled in as e.g.
  `64:ff9b::a9fe:a9fe` read as an ordinary global IPv6 address and sailed
  past the DNS/IP allowlist — only the unrelated `::ffff:0:0/96`
  (`ipv4_mapped`) and `2002::/16` (`sixtofour`) IPv6 forms were unwrapped.
  `_ip_is_forbidden` now also unwraps the NAT64 prefix to its embedded IPv4
  address and validates that. Also added an explicit `100.64.0.0/10` (RFC
  6598 CGNAT shared address space) check rather than relying solely on
  `ipaddress.is_global` for it, matching the existing "spell the ranges out
  for auditability" approach used for the other forbidden ranges.
- New adversarial tests: NAT64-encoded loopback/RFC1918/metadata/CGNAT
  addresses; plain CGNAT addresses and their range boundaries; and tests
  that exercise the real (non-mocked) `_open()` to confirm `conn.sock`
  pinning stops `http.client` from ever re-resolving/re-connecting via its
  own `auto_open` path (per redirect hop too), and that `HTTP(S)_PROXY`
  environment variables have no effect — the connection always goes
  directly to the pre-validated, pinned IP.


## 0.5.0 — 2026-07-06

### Added
- **`cdn.import_from_url` comm Function** — SSRF-hardened server-side image
  import. Input `{url, image_type, caller?}`, output `{ref: "<type>/<hash>"}`
  pointing at a stored asset with resize variants generated exactly like a
  normal upload. Deliberately a comm Function, **not** an HTTP endpoint, so it
  cannot be driven as an open proxy from outside.
- `stapel_cdn/fetch.py` — the hardened egress fetcher. Controls (each with a
  dedicated adversarial test in `tests/test_import_from_url.py`): https-only
  (enforced on every redirect hop); DNS resolution with allowlisting of **all**
  returned IPs against private RFC1918/ULA, loopback, link-local (incl. the
  `169.254.169.254` cloud-metadata endpoint), multicast, reserved and
  unspecified ranges, plus IPv4-mapped-IPv6 unwrapping; **anti-DNS-rebinding**
  via IP pinning — resolve once, validate, connect to that exact IP while
  presenting the hostname for TLS SNI/`Host`; redirects driven manually with
  per-hop re-validation and a hop cap; streaming body read with a hard size cap
  that aborts before buffering; connect/read timeout; magic-byte content check
  (Pillow decode) routed through the existing
  `validate_image_file`/`ALLOWED_IMAGE_EXTENSIONS`; per-caller fixed-window
  rate limit (Django cache) as an open-proxy/amplification defence. Fails
  closed — no path returns a ref for an unvalidated source.
- New `STAPEL_CDN` settings: `IMPORT_FROM_URL_MAX_BYTES` (10 MB),
  `IMPORT_FROM_URL_TIMEOUT` (5 s), `IMPORT_FROM_URL_MAX_REDIRECTS` (3),
  `IMPORT_FROM_URL_RATE` (`"10/h"`).

Consumed by stapel-profiles' `user.registered` handler to re-host OAuth
provider avatars onto the CDN.


## 0.4.4 — 2026-07-06

### Changed
- Pinned `stapel-core` to the `>=0.8,<0.9` window (library-standard §7.1: one
  minor window; floor `0.8.0` is published on PyPI — no pin into the void).
- CI: added the release-track job (library-standard §7.4) — installs the package
  the way an end user does (`pip install .`, dependencies resolved from PyPI
  strictly by the declared pins, no git-main core, no editable siblings), asserts
  `stapel-core` resolves inside the `0.8` window, and runs an import smoke.
  Advisory (continue-on-error) until the whole stapel graph is on PyPI; becomes
  the blocking precondition for a `vX.Y.Z` tag once it is.


## 0.4.3 — 2026-07-06

### Packaging
- Tests excluded from the built wheel/sdist (the `stapel_cdn.tests`
  subpackage is no longer listed in `[tool.setuptools] packages`). Added
  `[project.urls]`, completed the trove classifiers (MIT/OSI, Python 3.13,
  `Typing :: Typed`, OS Independent, `3 :: Only`, Development Status) and a
  `[tool.ruff]` lint section (single source shared with the git hooks/CI).


## 0.4.2 — 2026-07-05

### Fixed
- OpenAPI: type hints on Image/Video/FileModel serializer URL fields +
  request schema for `ImageUploadView`. `ImageSerializer`,
  `VideoSerializer` and `FileModelSerializer` URL fields now carry explicit
  `string`/`uri` types (via `URLField(read_only=True)` for the
  property-backed image variants and `@extend_schema_field` on the method
  getters), silencing drf-spectacular "unable to resolve type hint"
  warnings. `ImageSerializer.variant_1440_url` / `variant_2160_url` — which
  have no backing `variant_<size>_url` model property (not in
  `DEFAULT_VARIANT_SIZES`) and were silently dropped from responses while
  making drf-spectacular error resolving them against the model — are now
  `SerializerMethodField`s computed from `Image.get_variant_url`.
  `ImageUploadView`'s `@extend_schema` no longer passes `OpenApiExample`
  objects as `responses` values (which drf-spectacular could not resolve);
  201/200 now point at `ImageUploadResponseSerializer` (what the view
  returns) with the example bodies moved into `examples`, and `request` is
  the real `FileUploadSerializer`.


## 0.4.1 — 2026-07-05

### Fixed
- `user_id` in comm schemas typed uuid, was integer — rejected valid
  `user.deleted` events. `schemas/consumes/user.deleted.json` and
  `schemas/consumes/user.deletion_initiated.json` now type `user_id` as
  `{"type": "string", "format": "uuid"}`, matching the UUID-pk canonical
  user and the auth/gdpr producers.


## 0.4.0 — 2026-07-04
### Changed
- **Watermarking is now a pluggable engine, off by default.**
  `STAPEL_CDN["WATERMARK"]` (legacy alias `CDN_WATERMARK`) names a callable
  `(pyvips.Image) -> pyvips.Image` via dotted path; empty (the default)
  disables watermarking. The previous behavior — a hardcoded "Iron" text
  label rendered by pyvips — is gone; the text renderer survives as the
  reference engine `stapel_cdn.watermarks.text_watermark`, configured via
  `STAPEL_CDN["WATERMARK_TEXT"]` (`CDN_WATERMARK_TEXT`). To restore a text
  watermark: `STAPEL_CDN = {"WATERMARK": "stapel_cdn.watermarks.text_watermark",
  "WATERMARK_TEXT": "..."}`.
- `ImageProcessingService._add_watermark` now dispatches to the configured
  engine and takes no `text` argument.

## 0.3.0 — 2026-07-03

No functional changes — version alignment with the Stapel 0.3
release train; stapel-core dependency now `>=0.3.0,<0.4`.


## [0.2.0] - 2026-07-02

### Added
- `stapel_cdn.conf.cdn_settings` — `AppSettings("STAPEL_CDN")` namespace with
  defaults matching the previously hardcoded values:
  - `IMAGE_TYPES` (default: `product`, `avatar`)
  - `VARIANT_SIZES` (default: `16, 32, 64, 120, 160, 240, 480, 720, 1080`)
  - `MAX_IMAGE_SIZE` (default: 20 MB)
  - `ALLOWED_IMAGE_EXTENSIONS` (default: `.jpg .jpeg .png .gif .webp .bmp .heic .heif`)
  - `MAX_IMAGE_PIXELS` (default: 50,000,000 — Pillow decompression-bomb cap)

  Legacy flat settings `CDN_MAX_IMAGE_SIZE`, `CDN_ALLOWED_IMAGE_EXTENSIONS`
  and `CDN_MAX_IMAGE_PIXELS` keep working as aliases.
- comm Function providers in `stapel_cdn.functions`, registered from
  `CdnConfig.ready()`:
  - `cdn.media_exists` — payload `{"ref": "<type>/<id>"}` →
    `{"exists": bool}` (same resolution logic as the refs sync service).
  - `cdn.refs_sync` — comm equivalent of the `RefSyncView` HTTP endpoint,
    delegating to `services.apply_ref_sync`.
- `stapel_core.signals.media_processed` is now sent (with `instance=`) after
  successful variant generation at pipeline completion
  (`ImageProcessingService.process_image`).
- `Image.variant_urls` property — `{size: url}` mapping honoring
  `STAPEL_CDN["VARIANT_SIZES"]` overrides.
- `ImageProcessingService.get_variant_sizes()/get_thumbnail_sizes()/get_preview_sizes()`
  — conf-driven pipeline size lists (split at `THUMBNAIL_MAX_HEIGHT` = 120).
- `py.typed` marker (PEP 561) shipped in the package.

### Changed
- Upload views, validators and the upload serializer read
  `MAX_IMAGE_SIZE` / `ALLOWED_IMAGE_EXTENSIONS` / `MAX_IMAGE_PIXELS` from
  `cdn_settings` instead of hardcoded constants and raw Django settings.
- `Image.type` choices come from the `get_image_type_choices()` callable
  (conf-driven); view-level image type validation uses it too.
- The `variant_16_url` ... `variant_1080_url` properties are now generated
  dynamically from the default size list and delegate to
  `Image.get_variant_url(size)`; names and values are unchanged.
- Image/Video/File `uploaded_by` foreign keys reference
  `settings.AUTH_USER_MODEL` instead of the concrete
  `stapel_core.django.users.models.User` class; migration `0001_initial`
  uses `migrations.swappable_dependency(settings.AUTH_USER_MODEL)`.

### Fixed
- Nothing.
