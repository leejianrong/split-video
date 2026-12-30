# Command line: split and project commands

Split a long recording of back-to-back songs (e.g. a live performance) into one file per song, by detecting the
silence gaps between them. Songs are trimmed to start and end with music: silence between songs is cut out entirely,
aside from a small protective sliver so a quiet attack or decay isn't clipped.

The `split` command and the project commands (scripting the editor's splits). The other commands are in [library.md](library.md), [analysis.md](analysis.md) and [compose.md](compose.md).

## Split a recording (`split`)

Always start with `--dry-run` to check the detected segments before writing
any files — live recordings have a non-zero noise floor, so the right
`--silence-threshold` varies per recording:

```bash
split-video split liveshow.mp4 --dry-run
```

Once the segments look right, drop `--dry-run` to actually split:

```bash
split-video split liveshow.mp4
```

This writes `01 - liveshow.mp4`, `02 - liveshow.mp4`, ... plus a
`manifest.json` into `liveshow_split/` next to the source file. (Drop the
leading `split-video` and run these as
`docker run ... ghcr.io/leejianrong/split-video split ...` if you're using
the Docker image instead of a local install — see
[Command-line split (Docker)](docker.md#command-line-split-docker).)

If thresholds alone don't get every split right, use the
[visual editor](editor.md) instead of guessing at flags.

### Key options (`split`)

- `--silence-threshold` (default `-35dB`): how quiet counts as silence.
  Try a range from `-30dB` to `-40dB` depending on the recording's noise floor.
- `--min-silence-duration` (default `2.0`): how long a quiet passage must be
  to count as a gap between songs.
- `--min-song-length` (default `30.0`): segments shorter than this get
  merged into a neighboring song — guards against a quiet bridge inside a
  song being mistaken for a gap.
- `--silence-padding` (default `0.15`): seconds of near-silence deliberately
  kept on each side of a cut, so a quiet attack or decay transient isn't
  clipped. `--silence-padding 0` gives a hard cut at the exact point ffmpeg
  detected the silence boundary.
- `--precise`: re-encode for frame-accurate cuts (slower). By default,
  splitting uses a fast stream copy, which can land up to a couple of
  seconds off since it snaps to the nearest keyframe.
- `--output-dir`, `--format`, `--overwrite`, `--manifest/--no-manifest`,
  `-v/--verbose`: see `split-video split --help`.

## Project commands (scripting the editor's splits)

**Behaviour change (SPL-130):** every command that prints a timeline with `--json` (`add-asset-clip`, `undo`, `redo`, `compose ...`) now prints the HTTP API's `ProjectOut`. Clips name their source range `in_point` / `out_point` instead of `in` / `out`, and carry `label`, `label_color`, `included`; tracks carry `locked`, `hidden`, `muted`. Scripts reading `in` / `out` must change.

The same saved splits the visual editor keeps (since SPL-116 in the video's timeline
project, `<video>.split-video-timeline.json` next to the video; see
[the design note](decisions/unified-project-model.md)) can be read and changed from the command line — handy for scripts and AI
agents. An edit made here shows up the next time the editor opens that
video, and vice versa. Segments and splits are numbered from 1, as in the
editor's segment table (split 1 is the cut between segments 1 and 2), and
every command takes `--json`. An old `<video>.split-video-project.json` opens as the
same segments, labels and exclusions and is migrated by the first edit, which
writes the timeline file next to it and leaves the old file untouched:

```bash
split-video propose liveshow.mp4 --min-song-length 60 --apply   # detect splits, save them
split-video segments liveshow.mp4                               # list them
split-video add-split liveshow.mp4 --at 12:34.5                 # seconds or [H:]MM:SS
split-video move-split liveshow.mp4 2 --to 25:10
split-video remove-split liveshow.mp4 3
split-video label liveshow.mp4 1 --label "Opener" --color "#d9822b"
split-video label liveshow.mp4 4 --exclude                      # leave it out of exports
split-video compose export segments --video liveshow.mp4 [--only 1,3] [--manifest]   # same as the editor's Export
split-video publish-metadata liveshow.mp4 --title "..." --tags a,b   # publish metadata, see publish-metadata.md
split-video not-speaker liveshow.mp4 --span 1:02-1:35 --label "AI voice"   # skip these ranges in cleanup and highlights, see not-speaker.md
split-video camera-link add liveshow.mp4 camera.mp4 --estimate   # link a separate camera file synced by offset, see camera-link.md
split-video secrets-scan liveshow.mp4                           # flag secrets on screen and spoken, see secret-scan.md
split-video analyze liveshow.mp4                                # YAMNet classification (needs the model, see below)
```

`propose` only prints unless you pass `--apply`, which replaces any splits
already saved. `--label-prefix Song` labels the pieces "Song 1", "Song 2" and so on (MCP: `label_prefix`).

`split-by-silence liveshow.mp4 [--base-revision N] --json` does the same as `propose --apply` but runs as the editor's
`split` job: it waits for the job and prints it as `GET /jobs/{id}` does (its `result` is `{video, segments, revision,
labels}`). The command is one process, so the job lives only as long as it: Ctrl+C cancels it and saves nothing
(exit 1). A stale `--base-revision` fails the job (`revision.conflict`, exit code 3). And `add-asset-clip liveshow.mp4 --asset a_... [--at N]`
adds a library asset as a clip on the video's own timeline (the editor's Media tab). Both take `--base-revision` (stale:
exit code 3). The MCP twins are `split_by_silence` (returns `{job_id}`; follow it with `get_job`, stop it with `cancel_job`) and `add_asset_to_video`; see [api.md](api.md).

## Resumable upload (hosted workspaces)

With an object store configured (`SPLIT_VIDEO_S3_*`, see [storage backends](hosted/storage-backends.md)) a file goes up in parts straight to the store, and an interrupted upload resumes. Every command prints the JSON the [API](api.md) and the MCP tools return; on local files they fail with `upload.unsupported_backend`.

```bash
split-video upload put gig.mp4            # hash, start (or deduplicate), send the missing parts, complete
split-video upload put gig.mp4 --resume UPLOAD_ID
split-video upload start gig.mp4 --size N --sha256 HEX    # the steps, for a caller that sends the bytes itself
split-video upload status UPLOAD_ID
split-video upload parts UPLOAD_ID --part 1 --part 2
split-video upload complete UPLOAD_ID
split-video upload abort UPLOAD_ID
```

## Against a hosted server (`--server`)

`split-video --server URL COMMAND ...` (or `SPLIT_VIDEO_SERVER=URL`) runs the commands an agent needs against a hosted server over `/api/v1`, with the API key `split-video login --server URL` stored (`SPLIT_VIDEO_API_KEY` overrides it, for CI). It is a thin client: each command sends the request, prints the JSON the server answered with (the same shapes as the HTTP routes and the MCP tools, which are the local commands' shapes) and fails like a local command: `Error:` and `Fix:` on stderr, `--json-errors` for the payload `{code, message, fix, details}` on stdout, the catalogue's exit codes (3 for a revision conflict). Progress goes to stderr, so stdout is one JSON document. The key is never printed. The credentials file is `~/.config/split-video/credentials.json`, mode 0600.

| Command | Does |
| --- | --- |
| `login --server URL [--scope ...]`, `logout` | the device flow; `logout` revokes the key. The last server signed in to is the profile's default for the commands marked * |
| `whoami*`, `usage* [--days N] [--key ID]`, `queue-depth` | `GET /whoami`, `/usage`, `/queue` |
| `upload put FILE [--folder F] [--resume ID]`, `upload status ID`, `upload abort ID` | resumable, parts go straight to the object store; running `put` again resumes |
| `library scan [--folder F] [--proxies] [--wait]`, `library list` | record uploaded files as assets |
| `compose list`, `compose new NAME`, `compose show NAME`, `compose delete NAME` | timeline projects (delete goes to the trash) |
| `apply-ops DOC [--base-revision N] [--dry-run]` | an edit batch on the project the document names (`{"schema_version": 1, "project": "reel", "ops": [...]}`); a stale revision exits 3 |
| `compose render NAME [--output F] [--preset P] [--captions S] [--wait]` | queues the render on a worker |
| `analyze VIDEO`, `transcribe TARGET [--model M] [--vocab T] [--force]`, `describe TARGET [--interval S] [--max-frames N] [--model ID]`, `highlights TARGET [--preset P] ...` | submit and, with `--wait [--timeout S]`, poll until done; `highlights` reads stored signals |
| `job status ID`, `job cancel ID`, `job wait ID [--timeout S]`* | jobs; a failed job exits non-zero with its error |
| `download-url MEDIA_ID`, `download* MEDIA_ID [-o FILE]` | a presigned URL; `download` saves the file (`FILE.part`, then renamed) and prints `{path, size}` |

`TARGET` is an asset id or a path in the server's workspace. Without `--wait` a submitting command prints `{"job_id": ...}`; with it, the finished job (`GET /jobs/ID`). Failures a script can act on: 401 is `remote.not_signed_in` (run `login` again), 403 `auth.insufficient_scope`, 409 `revision.conflict`, 429 is retried after its `Retry-After` (up to 5 times) and then reported as `rate.limited`, 503 is `queue.full` or `capacity.full` with `details.retry_after`, an unreachable server `remote.unreachable`. Every other command works on files on this machine and fails with `remote.local_only` when a server is given; leave `--server` out (and unset `SPLIT_VIDEO_SERVER`) to run it locally. Not here: editing a single clip by number (`compose trim` ...), use `apply-ops`, and `--video` timelines.

## Trash (hosted, run on the server)

`split-video trash list|delete-project NAME|delete-asset ID|restore ITEM|purge ITEM --account ID` prints the JSON of the `/api/v1/trash` routes. Deletes wait 7 days in the trash; `admin sweep --trash-days N` removes older items (a dry run unless `--execute`). Details in [trash](hosted/trash.md).

`split-video --server URL share create NAME [--role view|edit] [--days N]`, `share list NAME` and `share revoke NAME ID` make, list and stop share links for a project (the JSON of the `/api/v1/compose/projects/{name}/shares` routes; the token is printed once). See [sharing](hosted/sharing.md).

## Abuse reports and held uploads (hosted, run on the server)

`split-video abuse-report create --account ID --reason copyright|illegal|abuse|other [--sha256 H | --media-id M] [--details T]` files a report as that account (the JSON of `POST /api/v1/reports`). The operator's side: `split-video admin report list|add|resolve` and `admin quarantine list|delete`. Details in [safety](hosted/safety.md).

## Worker (hosted deployments)

`split-video login --server URL [--scope "read write render"]` signs the command line in to a hosted server with the OAuth device flow and keeps the API key it gets in `~/.config/split-video/credentials.json` (mode 0600; never printed). `split-video logout --server URL` revokes it. Account commands with no MCP twin; `--server` commands use the key (above). See [identity](hosted/identity.md).

`split-video queue-depth` prints the job queue depth per kind as JSON (the same as `GET /api/v1/queue`; hosted only, reads `SPLIT_VIDEO_DATABASE_URL`). `split-video worker --pool transcription|analysis|render [--device cpu|cuda]` runs a worker pool ([workers](hosted/workers.md)).

`split-video keys usage --account ID [--key KEY_ID] [--days N]` prints an account's usage per API key (requests, bytes uploaded, render minutes) as JSON, the same as `GET /api/v1/usage` and the MCP `get_usage` tool; hosted only, reads `SPLIT_VIDEO_DATABASE_URL`. See [limits](hosted/limits.md).

`split-video admin ...` (hosted only, run on the server, reads `SPLIT_VIDEO_DATABASE_URL`, prints JSON, writes an audit entry per command): `invite create|list|revoke`, `user list|suspend|unsuspend|make-admin|remove-admin`, `user reopen`, `keys revoke --user ID`, `audit`, and the data commands `purge ID`, `takedown SHA256` and `sweep`, which are dry runs unless `--confirm ID` / `--confirm HASH` / `--execute` is given. `split-video account export --account ID` prints an account's projects and download links. `keys usage` also reports stored bytes against the quota. See [invites and admin](hosted/invites.md) and [quota, retention and deletion](hosted/lifecycle.md).

`split-video download-url MEDIA_ID [--filename NAME] [--expires-in SECONDS]` prints a short-lived presigned download URL for a finished file as JSON, the same as `GET /api/v1/downloads` and the MCP `get_download_url` tool (object store from `SPLIT_VIDEO_S3_*`; `download.unsupported_backend` on local files). See [agent access](hosted/agents.md).

`split-video hosted [--host H] [--port P]` runs the hosted API process (Postgres projects, object-store media, OIDC sign-in, API keys); environment only, an operator command with no API or MCP twin. See [identity](hosted/identity.md).

`split-video worker [--kind K] [--concurrency N] [--kind-limit K=N] [--kind-timeout K=SECONDS]` claims jobs from the hosted Postgres queue and runs them until SIGTERM. It is an operator command with no API or MCP twin; configuration is environment only. See [workers](hosted/workers.md).

## Run without Docker (uv)

Requires `ffmpeg`/`ffprobe` on your `PATH`. Install and run locally with `uv`:

```bash
uv sync
uv run split-video split liveshow.mp4 --dry-run
uv run split-video edit liveshow.mp4
```

The editor's **Analyze audio** feature needs the YAMNet model, which isn't
vendored (same reasoning as `/videos` — no large binaries in git). The
Docker image fetches it automatically at build time; for a local `uv run`
setup, fetch it once yourself:

```bash
make fetch-model
```
