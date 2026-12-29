# Error catalogue

<!-- Generated from src/split_video/error_catalogue.py by scripts/export_error_catalogue.py; edit the registry, then
run `make errors`. -->

Every failure of the CLI, the MCP server and the HTTP API carries the same four fields:

```json
{
  "code": "clip.overlap",
  "message": "clip would overlap another clip on the track (until 12s)",
  "fix": "Place the clip at or after the end of the previous clip ...",
  "details": {}
}
```

- `code` is stable and namespaced (`time.*`, `segments.*`, `clip.*`, `asset.*`, ...). Branch on it, not on `message`.
- `message` says what happened. `fix` says what to do next: a tool or command to call, a value to change, or the
  valid choices. `details` is present when there is structured data (a revision number, a range, the valid choices).
- **CLI**: `Error:` and `Fix:` lines on stderr and a non-zero exit code (`1`; `2` for a time argument that cannot be
  parsed; `3` for `revision.conflict`; `4` for a missing optional extra). With `--json` on the command, or `--json-errors` before the command name, the payload is
  also printed to stdout as JSON.
- **MCP**: the tool result has `isError: true`; its text is `Error executing tool NAME: ` followed by the payload as
  JSON (everything from the first `{`).
- **HTTP**: the response body is `{"detail": <message>, "code", "message", "fix", "details"}`; the status is the one in
  the table (routes keep the status they always had). For FastAPI's own argument check (`request.invalid`) `detail` stays
  FastAPI's list of problems, and `details.errors` has one `{argument, in, problem, type}` per problem.
- **Render queue and jobs**: a failed render's `error` is `{code, message, fix}`.
- A rejected edit plan or op batch is `plan.invalid` / `ops.invalid`; the body also keeps its `errors` list, each
  entry with its own `path`, `code` (`plan.*` / `ops.*`, see [edit-plan.md](edit-plan.md) and
  [edit-ops.md](edit-ops.md)) and `hint`.

| Code | HTTP | CLI exit | Meaning | Suggested fix |
| --- | --- | --- | --- | --- |
| `time.invalid` | 422 | 1 | A time could not be read as a number of seconds or a clock time. | Give the time as seconds (83.5) or as a clock time (1:23.5 or 1:02:03); {value} is neither. |
| `time.negative` | 422 | 1 | A time, start or in point is below 0. | Use 0 or a later time: the earliest point of any media is 0 s. |
| `time.out_of_range` | 422 | 1 | A time lies outside the media or the editable span. | Use a time within {range}. The media's duration is in `list_assets` (CLI `split-video library list DIR`, HTTP GET /api/v1/assets). |
| `time.range_inverted` | 422 | 1 | A range ends at or before the point where it starts. | Make the end later than the start (start < end, both in seconds) and send the range again. |
| `preview.range_too_long` | 400 | 1 | A preview range is longer than the 30 s a chunk may cover. | Use a range of at most {max} s (`end` - `start`), then ask for the next consecutive range, starting at the previous end. |
| `plan.empty` | 422 | 1 | A condensed plan has nothing left to keep: every span was outside the asset, cut away as dead time or too short. | Give at least one span of 0.1 s or more inside the asset that is not entirely dead time, or call with `dead_mode` "keep" (CLI `--dead keep`) to leave the dead stretches in. |
| `segments.overlap` | 422 | 1 | Two segments of a split project overlap. | Make each segment start where the previous one ends (no overlap), or remove one with `remove_split`; `list_segments` (CLI `split-video segments VIDEO`) shows the current boundaries. |
| `segments.too_close` | 422 | 1 | A split would sit on top of an existing split. | Choose a time at least a second away from every existing split, or move the existing one with `move_split`; `list_segments` shows where they are. |
| `segments.not_found` | 422 | 1 | A segment or split number does not exist. | Use a number from 1 up to the count `list_segments` (CLI `split-video segments VIDEO`) reports; split N is the cut between segments N and N+1. |
| `segments.invalid` | 422 | 1 | The list of segments breaks a rule (empty, unsorted, duplicate export names). | Send a non-empty list sorted by start time, with unique export names; `list_segments` shows a valid one. |
| `segments.main_track_edited` | 422 | 1 | The main track holds more than the recording's own clips (another recording or a title), so splits cannot be rebuilt from segments. | Edit this timeline with the compose tools (`show_timeline`, `apply_ops`, CLI `split-video compose`), or remove the clips that were added; splitting only works while the main track holds the recording itself. |
| `clip.overlap` | 422 | 1 | A clip would overlap another clip on a track that places clips by start time. | Place the clip at or after the end of the previous clip on that track, or on another track; `show_timeline` (CLI `split-video compose show NAME`) lists every clip's start and end. |
| `clip.too_short` | 422 | 1 | A clip would be shorter than the minimum clip length. | Make out_point at least a tenth of a second after in_point (a clip must be at least 0.1 s long). |
| `clip.not_found` | 404 | 1 | No clip or track with that number or id exists. | Use a clip number from 1 (or an id) that `show_timeline` (CLI `split-video compose show NAME`) lists; numbers are per track. |
| `timeline.rule_violated` | 422 | 1 | The edit breaks one of the timeline's editing rules (crossfades, tracks, crop, text, ...). | Read the message for the rule, inspect the tracks with `show_timeline` (CLI `split-video compose show NAME`), then change the offending value; `dry_run` on `apply_ops` checks an edit without writing. |
| `timeline.invalid` | 422 | 1 | An edit to a timeline was refused (bad argument for the timeline). | Read the message, then correct the argument; `show_timeline` (CLI `split-video compose show NAME`) shows the timeline as it is. |
| `timeline.not_found` | 404 | 1 | No timeline project with that name exists. | Use a name `list_timelines` (CLI `split-video compose list`, HTTP GET /api/v1/compose/projects) returns, or create it with `create_timeline` (or `apply_plan` in mode create). |
| `timeline.exists` | 409 | 1 | A timeline project with that name already exists. | Pick another name, or replace the project with `apply_plan` in mode replace and `base_revision` set to its current revision (`show_timeline`). |
| `timeline.name_invalid` | 422 | 1 | The project name is not usable. | Use a plain name of letters, digits, dashes and underscores, with no slashes or extension. |
| `asset.not_found` | 404 | 1 | No asset with that id is in the workspace's asset table. | List the ids with `list_assets` (CLI `split-video library list DIR`, HTTP GET /api/v1/assets); a new file needs `scan_library` (CLI `split-video library scan DIR`) first. Ids are `a_` plus 16 hex digits. |
| `source.not_found` | 404 | 1 | The media file does not exist under the workspace root. | Use a path relative to the root that `list_videos` (CLI `split-video library list DIR`) shows, or run `scan_library` if the file was just added. |
| `source.outside_root` | 400 | 1 | A path resolves outside the workspace root. | Use a path inside the root (no `..`, no absolute path outside it), or start the server or CLI with `--root` set to the folder that holds the file. |
| `media.unreadable` | 422 | 1 | ffprobe could not read the file as media. | Check the file plays (`ffprobe FILE`) and is not still being written; re-export or re-download it if it is damaged. |
| `media.audio_only` | 422 | 1 | The operation needs a picture and the asset is audio-only. | Pick an asset with a video stream (`list_assets` shows has_video), or use an audio-only operation. |
| `track.locked` | 422 | 1 | The track is locked (the lock toggle of its lane), so its clips cannot be edited. | Unlock it first: `apply_ops` with `set_track_flags` and `locked: false` (the lock button on the lane header in the editor), then repeat the edit. |
| `upload.invalid_name` | 400 | 1 | An uploaded file has no usable name (empty, hidden, or too long). | Rename the file to a plain name such as `gig.mp4`, then import it again. |
| `upload.unsupported_type` | 415 | 1 | An uploaded file does not have a supported video or audio extension. | Use a video or audio file with one of these extensions: {supported}. |
| `upload.empty` | 400 | 1 | An upload carried no bytes. | Make sure the file is not empty (it may still be recording or copying), then import it again. |
| `upload.unsupported_backend` | 501 | 1 | Resumable upload was asked for on a workspace of local files; it needs the hosted object-store backend. | Send the file with `POST /api/v1/assets/upload` (the browser path), or put it in the workspace folder and run `library scan` / `scan_library`. |
| `upload.use_resumable` | 403 | 1 | The raw-body upload `POST /api/v1/assets/upload` was used on a hosted server, which only takes resumable uploads straight to the object store (the raw body would pass through the API and its tunnel). | Use `POST /api/v1/uploads` (MCP `start_upload`, CLI `upload start`): get part URLs, PUT the bytes to them, then complete the upload. |
| `quota.storage_exceeded` | 413 | 1 | The account's storage is full: the upload would take it over its quota (50 GB by default). Unfinished uploads count with the size they announced. | Delete files or renders you no longer need (`details.used` of `details.limit` bytes are in use, this upload needs `details.requested`), then start the upload again. |
| `upload.blocked` | 403 | 1 | This exact file was taken down by the operator and cannot be uploaded to this service. | Use a different file; contact the operator if you think this is a mistake. |
| `upload.too_large` | 413 | 1 | An upload is over the 10 GB size limit. | Send a file of at most {max_bytes} bytes: trim or re-encode it first (the limit is in `limits.max_bytes` of an upload). |
| `upload.invalid_hash` | 400 | 1 | The `sha256` given for an upload is not 64 hexadecimal characters. | Compute the SHA-256 of the whole file (for example `sha256sum FILE`) and send its 64 hex digits. |
| `upload.not_found` | 404 | 1 | No upload has this id (it never existed, was aborted, or was dropped after its parts expired). | Start a new upload (`POST /api/v1/uploads`, MCP `start_upload`, CLI `upload start`); if the file was uploaded before it is accepted at once without sending bytes. |
| `upload.not_active` | 409 | 1 | The upload is already finished or aborted, so parts cannot be added, completed again or aborted. | Read its state (`GET /api/v1/uploads/UPLOAD_ID`, MCP `get_upload`, CLI `upload status`); a complete upload is ready to use as its `media_id`. |
| `upload.invalid_part` | 400 | 1 | A part number is outside 1 to the upload's part count, or none was asked for. | Ask for part numbers from 1 to {part_count} (the upload's `part_count`). |
| `upload.incomplete` | 409 | 1 | The upload was completed before every part was stored, or a part has the wrong size. | Read the upload's `parts_uploaded`, request URLs for the `missing` and `wrong_size` parts in the details, PUT them, then complete again. |
| `upload.checksum_mismatch` | 422 | 1 | The stored file's SHA-256 differs from the one given when the upload started; the file was deleted. | Make sure the file did not change while it was sent, recompute its SHA-256 with `sha256sum`, and start the upload again. |
| `upload.limit_exceeded` | 422 | 1 | The uploaded media is over a limit (6 hours, 4096 px wide or 60 fps); the file was deleted. | Re-encode the file within the limits (`limits` of the upload shows them) and upload it again. |
| `download.not_found` | 404 | 1 | There is no file to download: the media id names nothing in the workspace, or the finished job has no output file. | Pass the `output` of a finished render (a `media_id` from `list_videos`, or the `job_id` of the render), and check that the job is `done` and that its output file exists. |
| `download.not_ready` | 409 | 1 | The job whose output was asked for has not finished (or failed or was cancelled), so there is no file yet. | Wait for it: `get_job` with `wait_seconds` (HTTP `GET /api/v1/jobs/ID?wait=25`) returns when it is done; if it failed, its `error_info` says why. |
| `download.unsupported_backend` | 501 | 1 | A download URL was asked for on a workspace of local files; presigned downloads need the hosted object-store backend. | The output is a file in the workspace folder (`details.path`); copy it from there, or open `GET /api/v1/media/file?path=...` on the local editor. |
| `render.use_queue` | 409 | 1 | `render_timeline` renders inside the server process, which a hosted server never does (renders run on workers). | Use `queue_renders` with one item (the same options plus `project`), then follow it with `get_job` or `render_queue_status`, and fetch the file with `get_download_url`. |
| `rate.limited` | 429 | 1 | Too many requests: the API key, the account or (for the sign-in routes) the client address used up its requests per minute. | Wait `details.retry_after` seconds (the `Retry-After` header says the same), then repeat the request; send fewer requests, for example `get_job` with `wait_seconds` instead of polling, or batch work into `apply_ops`. |
| `queue.user_limit` | 429 | 1 | The account already has the most renders waiting that it may (5 queued). | Wait for one to finish (`get_job` with `wait_seconds`, or `render_queue_status`) or cancel one (`cancel_renders`), then queue again; you have {queued} waiting, the limit is {limit}. |
| `queue.full` | 503 | 1 | The service has the most jobs queued that it takes (20), from all users together. | Try again in `details.retry_after` seconds; the queue drains as renders finish. |
| `capacity.full` | 503 | 1 | The service's storage is above 85% full and takes no new uploads until space is freed. | Try again in `details.retry_after` seconds, or write to the operator if it stays full; uploads already started can finish. |
| `auth.not_configured` | 501 | 1 | Sign-in, sessions or API keys were asked for on a server that runs in local mode (no identity provider is configured). | Use the local editor without signing in, or start the hosted server with the SPLIT_VIDEO_OIDC_* settings (docs/hosted/identity.md). |
| `auth.signup_closed` | 403 | 1 | The identity provider knows this person but the deployment has no account for them and is invite-only. | Ask the operator who runs this deployment to send you an invitation, then sign in again. |
| `account.suspended` | 403 | 1 | The account was suspended by the operator: every request and every API key of it is refused until it is lifted. | Ask the operator who invited you to lift it (`split-video admin user unsuspend ACCOUNT_ID`). |
| `account.closed` | 403 | 1 | The account was closed by its owner and is waiting to be deleted (30 days after closing). | Ask the operator to reopen it (`split-video admin user reopen ACCOUNT_ID`) before the data is deleted. |
| `invite.invalid` | 403 | 1 | The invite code is not valid: it is unknown, already used, expired, revoked, or meant for another email address. | Use a valid code: ask whoever invited you for a new one, then sign in again with it. |
| `invite.not_found` | 404 | 1 | No invite has this id. | List the invites (`split-video admin invite list`) and use an id from that list. |
| `admin.required` | 403 | 1 | The request needs an administrator: a signed-in browser session of an account with the admin flag. | Sign in with an administrator's account (an operator sets the flag with `split-video admin user make-admin`). |
| `admin.confirm_mismatch` | 422 | 1 | `--confirm` did not repeat the account id or hash exactly, so nothing was deleted. | Run the command again with `--confirm` set to exactly the id or hash you are acting on. |
| `admin.user_not_found` | 404 | 1 | No account has this id. | List the accounts (`split-video admin user list`) and use an id from that list. |
| `auth.login_failed` | 400 | 1 | The sign-in could not be completed: the login attempt expired, was started in another browser, or the identity provider refused it. | Use `GET /api/v1/auth/login` again to start a new sign-in. |
| `auth.insufficient_scope` | 403 | 1 | The API key does not hold the scope the request needs: `read` for reading, `write` for changes, `render` for starting a render or export. | Use a key that has the `{needs}` scope (create one in the browser, or `split-video login` with the scopes you need). |
| `auth.session_required` | 403 | 1 | An API key was used for something only a signed-in browser session may do (managing keys): a key cannot mint, list or revoke keys. | Sign in through the browser and use the keys page there, or send the request with the session cookie and its `X-CSRF-Token`. |
| `auth.invalid_key` | 422 | 1 | A key or device request is malformed: no name, an unknown scope, an expiry out of range, or too many active keys. | Send a name of 1 to 80 characters, `scopes` from `read`, `write`, `render`, and `expires_in_days` from 1 to 365; revoke keys you no longer use if you are at the limit of 50. |
| `auth.key_not_found` | 404 | 1 | No API key with this id belongs to the account (it never existed, or it is another account's). | Use `GET /api/v1/auth/keys` to list your keys and send one of their `id`s. |
| `folder.not_writable` | 403 | 1 | The editor's user cannot write into the workspace folder (for example a root-owned folder in Docker): a project save, an undo log, a cache or an upload failed with a permission error. | Make the workspace folder writable by the user the editor runs as (for example `chown` it to your user), then repeat the request. |
| `revision.conflict` | 409 | 3 | The project changed since the revision the write was based on; nothing was written. | Reload the project ({reload}), re-apply your change on top of it, and retry with base_revision={current_revision} (CLI `--base-revision {current_revision}`, HTTP `If-Match: {current_revision}`). |
| `history.empty` | 422 | 1 | There is no edit to undo (or redo) in the project's history. | Check `history.can_undo` / `history.can_redo` on `show_timeline` (CLI `split-video compose show NAME`, HTTP GET /api/v1/compose/projects/{name}) first. A new edit clears what could be redone. |
| `preset.unknown` | 422 | 1 | The export or highlight preset name is not one of the known presets. | Use one of: {choices}. `list_export_presets` (CLI `split-video presets`, HTTP GET /api/v1/presets) describes them. For a highlights preset: Use one of: {choices} (the `preset` of `suggest_highlights`, CLI `split-video highlights --preset`); docs/highlights.md says what each weighs. These are not the export presets of `list_export_presets`. |
| `fit.unknown` | 422 | 1 | The fit is not one of the known framing modes. | Use one of: {choices}. `letterbox` keeps the whole frame with bars, `crop` fills the frame. |
| `caption.style_unknown` | 422 | 1 | The caption style name is not one of the known styles. | Use one of: {choices}. `list_caption_styles` (CLI `split-video caption-styles`, HTTP GET /api/v1/caption-styles) describes them. |
| `caption.invalid` | 422 | 1 | A caption option (range, position, colour, tracks) is not usable. | Fix the option named in the message: positions are top, middle or bottom; colours look like #RRGGBB; a range is {start, end} in timeline seconds with start < end; tracks are 1-based numbers `show_timeline` lists. |
| `chapter_cards.invalid` | 422 | 1 | The chapter cards option is not one of the known modes. | Use `lower_third` (a small title low in the frame), `title_card` (a large title in the middle) or `off`. |
| `render.output_exists` | 409 | 1 | The render's output file already exists. | Pass overwrite=true (CLI `--overwrite`) to replace it, or choose another `output` name. |
| `render.no_clips` | 422 | 1 | The timeline has no clips to render. | Add clips first with `add_clip_to_timeline` (CLI `split-video compose add-clip NAME FILE`) or build the timeline with `apply_plan`. |
| `render.request_invalid` | 422 | 1 | A render request, or a batch of render requests, is malformed. | Send a non-empty list of at most 50 render objects, each with a `project` (a name `list_timelines` returns) and its own `output` name; the other options are those of `render_timeline`. |
| `export.invalid` | 422 | 1 | The export request is unusable: an unknown mode, or the argument its mode needs is missing. | Use mode segments (with `video`), timeline (with `project`, or `video` for a recording's own timeline) or highlights (with `timelines`, the names of the accepted highlights' timelines). |
| `region.invalid` | 422 | 1 | A region request is unusable: the time range or sample count of find_overlay_region is out of range, a hint_corner or hint_width is invalid, or a stacked layout's top_share is. | Use `start` < `end` inside the asset's duration, `samples` from 2 to 12, `hint_corner` one of the four corners, `hint_width` from 0.05 to 0.6, and `top_share` from 0.2 to 0.8. |
| `render.size_invalid` | 422 | 1 | The output size is not usable. | Give both width and height (or a preset), as even whole numbers within limits, e.g. `1080x1920`. |
| `ffmpeg.missing` | 501 | 1 | ffmpeg or ffprobe was not found on PATH. | Install ffmpeg (`sudo apt install ffmpeg` or `brew install ffmpeg`) so `ffmpeg -version` works, or use the Docker image, which bundles it. |
| `ffmpeg.failed` | 500 | 1 | ffmpeg exited with an error while reading or writing media. | Read the ffmpeg output in the message; check the source plays (`ffprobe FILE`) and the disk has room, then retry. Do not retry blindly: the same input fails the same way. |
| `extra.transcription_missing` | 501 | 4 | Transcription needs the optional faster-whisper package, which is not installed. | Install it with `uv sync --extra transcribe` (a source checkout) or `pip install 'split-video[transcribe]'`, or use the Docker image built with `--build-arg WITH_TRANSCRIPTION=1`. |
| `extra.ocr_missing` | 501 | 4 | On-screen text needs the Tesseract OCR program, which is not installed. | Install it with `sudo apt install tesseract-ocr tesseract-ocr-eng` or `brew install tesseract`, or use the Docker image built with `--build-arg WITH_OCR=1`. |
| `model.missing` | 501 | 1 | The audio classification model file is not installed. | Run `make fetch-model` (source checkout) or use the Docker image, which fetches the model at build time. |
| `transcript.missing` | 404 | 1 | The asset has no transcript yet (never made, or the file changed since). | Make one with `transcribe_asset` (CLI `split-video transcribe TARGET`, HTTP POST /api/v1/assets/{id}/transcribe), then ask again. |
| `ocr.missing` | 404 | 1 | The asset has no on-screen text yet (never made, or the file changed since). | Make it with `ocr_asset` (CLI `split-video ocr TARGET`, HTTP POST /api/v1/assets/{id}/ocr), then ask again. |
| `analysis.missing` | 404 | 1 | The asset has nothing to search or score yet (no transcript, on-screen text or scene signals). | Run the step the message names first: `transcribe_asset`, `ocr_asset` or `analyze_scenes` (each also a CLI command and an HTTP POST under /api/v1/assets/{id}/). |
| `job.unknown` | 404 | 1 | No job or render batch with that id is known to this server. | List what exists with `render_queue_status` (CLI `split-video compose render-queue`, HTTP GET /api/v1/jobs); ids do not survive a server restart. |
| `job.failed` | 500 | 1 | The background job failed. | Read the message for the cause, fix it, and submit the job again. |
| `plan.invalid` | 422 | 1 | The edit plan has problems; nothing was written. | Fix every entry of `errors` (each has a `path` into the plan, a `code` and a `hint`) and send the plan again; `dry_run` validates without writing. The codes are in docs/edit-plan.md. |
| `ops.invalid` | 422 | 1 | The edit-op batch has problems; nothing was written. | Fix every entry of `errors` (each has a `path` like /ops/2/clip, a `code` and a `hint`) and send the batch again; `dry_run` checks it without writing. The codes are in docs/edit-ops.md. |
| `request.invalid` | 422 | 1 | An argument is missing, of the wrong type or outside its allowed values. | Compare the arguments with the tool's input schema (MCP), `--help` (CLI) or openapi.json (HTTP) and send corrected values. |
| `error.internal` | 500 | 1 | An unexpected failure inside the engine. | Retry once. If it fails again, report it: send the message and the request that caused it, since it is a bug rather than a mistake in the request. |
