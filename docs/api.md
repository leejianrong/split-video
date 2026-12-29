# HTTP API and API token

The editor's JSON API is versioned under `/api/v1` (media at
`/api/v1/media/source?path=...`). Its OpenAPI schema is committed as
[`openapi.json`](../openapi.json) at the repo root, and CI fails if it drifts
from the code. After changing a route or schema, regenerate it with
`make openapi`. Every route lives under `/api/v1`; there are no unversioned
paths (the earlier `/api/...` and `/media/...` aliases are gone and answer 404).

Project state responses carry a `revision`, and writes take an optional
`If-Match` header; see [Revisions](revisions.md).

`GET /api/v1/events` is a server-sent-events stream of job progress and project
revision changes, including edits made by the CLI or MCP server in another
process (`curl -N localhost:8765/api/v1/events`). The polling endpoints keep
working; the frame format is in the route's description in the schema.

`GET /api/v1/compose/projects/{name}/preview-frame?time=` answers with an image of the edited result at that time,
rendered by the export's own filter graph; `GET /api/v1/project/preview-frame?path=` is the same for a recording's own
timeline (what the editor opens). `POST /api/v1/compose/projects/{name}/preview-range` (and `POST /api/v1/project/preview-range?path=`)
queues a `preview_range` job that renders up to 30 s of the timeline as a low-resolution mp4, cached by project revision;
`GET .../preview-range/{key}` serves it with Range support. The POST takes an optional `Idempotency-Key` header, and
`DELETE /api/v1/preview-range-requests/{key}` cancels the render by it even if the job id was never read. See [Compose](compose.md).

## API token (agents and hosted use)

By default the server is a local single-user tool and the API is open. Start
it with `SPLIT_VIDEO_TOKEN` set and every request under `/api/`
(including the event stream) must carry
`Authorization: Bearer <token>`, or it gets a `401` with a `WWW-Authenticate:
Bearer` header and the body `{"detail": "...", "error": "unauthorized"}`. The
`/` (a redirect to the app), the built app, `/openapi.json` and the docs stay public. `GET /api/v1/whoami`
returns the caller (`id`, `name`, `kind`, `auth_required`), which is an easy
way for an agent to check its token works:

```bash
SPLIT_VIDEO_TOKEN=choose-a-long-random-value split-video edit ~/recordings
curl -H "Authorization: Bearer $SPLIT_VIDEO_TOKEN" localhost:8765/api/v1/whoami
```

An unset or blank value means no checking, and the CLI and the MCP server
(local processes) never need a token. The server prints a line at startup
when token authentication is on, never the token. With a token, each caller
only sees its own jobs (the job's `owner`).

**Known limitation:** browsers cannot attach an `Authorization` header to
`<video src>` or `EventSource`, and the bundled web UI sends no token, so with
a token configured the bundled UI cannot use the API (the page loads, its API
calls get `401`). Token mode is for agents, API clients and hosted
deployments; UI support (for example a session cookie) comes with the
frontend rebuild. Project (revision) events on the event stream do not carry
an owner yet and go to every authenticated client.

## Errors

Every failure, on the CLI, the MCP server and the HTTP API, carries a stable `code`, a `message` and a `fix` that names
the next action (`split-video --json-errors ...` prints it as JSON). The codes are listed in [errors.md](errors.md).

## Split endpoints and the timeline project

`/open`, `/state` and `POST /project` keep their shapes and `If-Match` / `409`
behaviour. The segments are now the main track of the video's timeline project
(`<video>.split-video-timeline.json`); a legacy `<video>.split-video-project.json`
opens as the same segments and is migrated by the first save, which leaves the old file
in place. The `revision` is one number across both. See
[the design note](decisions/unified-project-model.md).

## Import, split jobs and a video's own timeline (the Media tab)

These are what the editor's Media tab calls; each is a plain `/api/v1` route that agents can use too.

| Route | What it does |
|---|---|
| `POST /assets/upload?name=&folder=` | The raw request body is a media file: it is written into the workspace through the `MediaStore`, probed and registered. `201` with the asset. A bad name or type is `400` / `415` (`upload.invalid_name`, `upload.unsupported_type`, `upload.empty`), an unreadable file `422` (`media.unreadable`); nothing is left on disk after a failure. A name that is taken becomes `gig (2).mp4`. Files already in the workspace need no upload: `POST /assets/register`. This body upload is for local workspaces and the browser; it has no CLI or MCP twin, because those run next to the files and take a path (`library scan` / `scan_library`). A hosted server refuses it (`403` `upload.use_resumable`): there a file goes up in parts instead: the next five rows, which do have a CLI and MCP twin. |
| `POST /uploads` | Body `{name, size, sha256, folder?}`. Starts a resumable upload straight to the object store (hosted workspaces; on local files `501` `upload.unsupported_backend`). `201` with the upload: `upload_id`, `status`, `media_id`, `part_size` (64 MiB) and `part_count`, `parts_uploaded`, `deduplicated`, `limits`. A file with this SHA-256 and size that is already stored answers `status: complete`, `deduplicated: true` and needs no bytes. Size over 10 GB is `413` `upload.too_large`. CLI `split-video upload start`, MCP `start_upload`. |
| `GET /uploads/{id}` | The upload's state and the parts the store holds: after a failure, send only the parts not listed. CLI `upload status`, MCP `get_upload`. |
| `POST /uploads/{id}/parts` | Body `{part_numbers: [1, 2]}`. One presigned `PUT` per part (`url`, `headers`, exact `size`, `expires_in` 3600 s). The client sends the bytes to `url`, never to the API (a Cloudflare tunnel limits request bodies; parts stay under it). A part may be re-sent. CLI `upload parts`, MCP `get_upload_part_urls`. |
| `POST /uploads/{id}/complete` | Joins the parts and accepts the file: every part present with its exact size (`409` `upload.incomplete` lists what is missing), SHA-256 equal to the one at the start (`422` `upload.checksum_mismatch`), readable media within 6 h, 4096 px wide and high and 60 fps (`422` `upload.limit_exceeded`, `media.unreadable`) that passes the validation gate (`415` `upload.unsafe_input` for a playlist or script, `415` `upload.unsupported_format` for a container or codec off the allow-list; [details](hosted/upload-path.md#validation-gate-spl-238)); otherwise the file is deleted and nothing stays stored. Idempotent. Register the `media_id` as an asset afterwards (`POST /assets/register`). CLI `upload complete`, MCP `complete_upload`. |
| `DELETE /uploads/{id}` | Drops an unfinished upload and its stored parts. CLI `upload abort`, MCP `abort_upload`. |
| `GET /downloads?job_id=&media_id=&filename=&expires_in=` | A short-lived presigned download URL for a finished file, straight from the object store (hosted workspaces; on local files `501` `download.unsupported_backend`). Give exactly one of `job_id` (a finished render or export job: its `output`) and `media_id`. Answer: `url`, `method` `GET`, `headers`, `filename` (signed in as `Content-Disposition: attachment`), `size`, `content_type`, `expires_in` (default 900, at most 3600) and `expires_at`. A job that is not done is `409` `download.not_ready`; an unknown file or another user's id is `404`. Read scope. CLI `download-url MEDIA_ID`, MCP `get_download_url`. |
| `POST /reports`, `GET /reports` | File an abuse report (`reason` `copyright`, `illegal`, `abuse` or `other`; `sha256` or `media_id` or `details`) and list your own; rate limited per account (429). Same JSON as the MCP `report_content` tool and `split-video report create`. The operator resolves them on the server ([safety](hosted/safety.md)). Hosted only. |
| `DELETE /compose/projects/{name}`, `DELETE /assets/{asset_id}`, `GET /trash`, `POST /trash/{id}/restore`, `DELETE /trash/{id}` | Delete with undo: a deleted project or recording waits 7 days in the trash and can be restored; `DELETE /trash/{id}` empties one now. Same JSON as the MCP tools `delete_project`, `delete_asset`, `list_trash`, `restore_trash_item` and `split-video trash`. Hosted only (local files: 501 `trash.unsupported_backend`). See [trash](hosted/trash.md). |
| `POST` and `GET /compose/projects/{name}/shares`, `DELETE /compose/projects/{name}/shares/{share_id}`, `GET /share/project`, `POST /share/ops`, `GET /share/assets/{asset_id}/proxy/url` | Share links: the owner makes a `view` or `edit` link (token shown once, 1 to 90 days, revocable); the link holder, with `Authorization: Bearer svs_...` and no account, reaches only `/share/*` for that one project. Same JSON as the MCP tools `create_share`, `list_shares`, `revoke_share` and `split-video share`. Hosted only. See [sharing](hosted/sharing.md). |
| `GET /account/export` | Your projects in the sidecar format and a presigned link for every original and render ([lifecycle](hosted/lifecycle.md)). Hosted only. `POST /account/close` (`{"confirm": account id}`, browser session) closes the account; its data is deleted 30 days later. |
| `GET /queue` | Jobs queued and running per job kind and in all, with `oldest_queued_age_seconds` and the `queue_limit` above which new jobs get `503` `queue.full` (counts only, whole service, read scope): what an autoscaler polls ([workers](hosted/workers.md#queue-depth-for-an-autoscaler)). CLI `queue-depth`, MCP `get_queue_depth`. |
| `GET /usage?days=&key_id=` | The account's usage per API key over the last `days` UTC days (default 30, at most 366): `requests`, `bytes_uploaded`, `render_seconds` and `render_minutes` per key and in `totals`, and `storage` (`used_bytes`, `uploading_bytes`, `limit_bytes`, `remaining_bytes`, `percent` against the [storage quota](hosted/lifecycle.md)). Hosted only (`501` `auth.not_configured` on a local server); `404` `auth.key_not_found` for an unknown `key_id`. Read scope. Over the request limit any route answers `429` `rate.limited` with `Retry-After`, a sixth queued render `429` `queue.user_limit`, a full service `503` `queue.full` ([limits](hosted/limits.md)). CLI `keys usage`, MCP `get_usage`. |
| `POST /assets/{id}/split` | Queues a `split` job: find the silent gaps (cached next to the video), cut there and save the pieces as the video's segments, replacing the saved ones. Body (all optional): `silence_threshold`, `min_silence_duration`, `min_song_length`, `padding`, `label_prefix` (`"Song"` labels the pieces Song 1, Song 2 ...). Progress is thousandths of the audio; result `{video, segments, revision, labels}`; cancel with `POST /jobs/{id}/cancel` (nothing is saved). `If-Match` makes a stale save a job error. CLI `split-by-silence VIDEO` and MCP `split_by_silence` queue the same job with the same options and `--base-revision` / `base_revision`: MCP answers `{job_id}` at once (poll with `get_job`, stop with `cancel_job`, both in the shape of `/jobs/{id}`); the CLI is one process, so it waits for the job and prints it (Ctrl-C cancels). `propose --apply` and `propose_splits` are the older inline form with the segment-list result. |
| `GET /project/timeline?path=` | The video's own timeline in the compose shape (tracks with their `locked`, `hidden` and `muted` flags, clips with `label`, `label_color` and `included`, `revision`). A video with nothing saved is its recording as one clip, revision 0; reading writes nothing. The compose routes address timelines by a plain name and cannot name a video in a folder; these take the video's path like `/state`. |
| `POST /project/clips?path=` | Add the library asset (`{"asset": "a_...", "index": null}`) to the main video track, at `index` (default: the end), and save. `If-Match` as everywhere. Audio-only assets are `422 media.audio_only`. After this the main track holds more than the recording's own clips, so splitting that video says `segments.main_track_edited` (edit it with the compose tools). CLI `add-asset-clip VIDEO --asset ID [--at N]` and MCP `add_asset_to_video(video, asset, position)` run the same operation (`--at` and `position` count from 1) with `--base-revision` / `base_revision`; a stale one is exit code 3 / `revision_conflict`. They answer with this route's `ProjectOut`, field for field (clips and tracks carry their number as `index`; a clip's source range is `in_point` / `out_point`). **Behaviour change (SPL-130):** CLI `--json` and MCP used to name the range `in` / `out`; a script reading those keys from `compose show`, `add-asset-clip`, any compose command, `undo` / `redo` or an MCP timeline tool must read `in_point` / `out_point`. Edit-ops and plan documents you write still use `in` / `out`. |
| `POST /project/undo?path=`, `POST /project/redo?path=` | Undo or redo the latest edit of the video's timeline as a new revision (`If-Match` as everywhere); the answer is the timeline like `GET /project/timeline`, with `history`. `422 history.empty` when there is nothing to step to. `POST /compose/projects/{name}/undo` and `/redo` do the same for a named project. See [revisions](revisions.md#undo-and-redo). |
| `POST /project/ops?path=&dry_run=` | Apply an [edit-ops document](edit-ops.md) (`trim_clip`, `move_clip`, `place_clip`, `add_clip`, `set_track_flags`, ...) to the video's own timeline, atomically, with the same engine, errors and result as `POST /compose/projects/{name}/ops`. `project` may be left out of the body (given, it must be the `path`). `If-Match` as everywhere (a stale one is `409`); a locked track is `422` with `ops.track.locked`. A video with nothing saved becomes its recording as one clip first. This is what the timeline lanes call for every trim, move, drop and lane toggle; the editor then reads `GET /project/timeline` again. CLI `split-video apply-ops OPS --video PATH` and MCP `apply_ops(..., video=PATH)` run the same operation; `compose show --video PATH` and MCP `show_timeline(video=PATH)` list the clip ids and revision to write against. |
| `POST /assets/{id}/waveform` | Queues a `waveform` job: one streamed decode of the audio (never all in memory), stored next to the recording. `422` for an asset without audio. |
| `GET /assets/{id}/waveform` | The stored waveform: `peaks` (min and max per bucket, 2000 buckets across the file) and `loudness` (RMS dB per `loudness_window` seconds, 1 s). `202 {"status": "preparing"}` until the job has run (not an error; the detail says to `POST`), `404` for an asset without audio. The timeline draws the audio lane from this; the browser never decodes audio. No CLI or MCP twin: `report --prepare` and `prepare_asset` store the same loudness curve (they do not make the peaks). |

