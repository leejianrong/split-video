# Agent access: MCP over HTTP (SPL-224)

The hosted process serves the same MCP tools as `split-video mcp`, over [streamable HTTP](https://modelcontextprotocol.io/specification/2025-06-18/basic/transports#streamable-http), at **`/mcp`** on the app's own origin. It is the one path outside `/api/v1` (MCP versions itself through its protocol version header), and it is not in `openapi.json`. Local mode is unchanged: `split-video mcp` still speaks stdio over a `--root` folder.

## Connect an agent

Make an API key in the browser (keys page, or `POST /api/v1/auth/keys`; see [identity](identity.md)), then:

```bash
claude mcp add --transport http split-video https://edit.example.com/mcp \
  --header "Authorization: Bearer $SPLIT_VIDEO_KEY"
```

Any MCP client that supports streamable HTTP and a custom header works the same way; a JSON config entry is `{"type": "http", "url": "https://edit.example.com/mcp", "headers": {"Authorization": "Bearer svk_..."}}`. Keep the key in an environment variable or the client's secret store, never in a file you commit.

## What a request is

| Step | Rule |
| --- | --- |
| Authentication | `Authorization: Bearer <api key>` only. The key is resolved by `IdentityService.principal_for_key`, the same function the HTTP API uses, so scopes, expiry, revocation and a disabled account behave identically and take effect on the next request. A session cookie is **not** accepted, and a missing or bad key is `401` with `WWW-Authenticate: Bearer`. |
| Tenant | The key's account is the tenant. Each tool call runs against that account's `ProjectStore` and `MediaStore` (`TenantStoreProvider`: its rows in Postgres, its prefix in the bucket) and its own jobs. The tool server is one object for everyone, but it holds no state: the transport is stateless and the stores are looked up per call from the authenticated principal, so no data or session is shared between users. |
| Scopes | A tool the server marks read-only needs `read`; `render_timeline`, `queue_renders`, `export_project`, `split_by_silence` and `highlights_video` need `render` (as the matching HTTP routes do); every other tool needs `write`. Scopes do not include each other. A tool the key cannot call is left out of `tools/list` and, if called anyway, fails with the catalogue error `auth.insufficient_scope` (`details.needs` names the scope). |
| Paths | There is no local disk. A path argument is an id inside the caller's own storage prefix: `..` escapes are refused, an absolute path is just a name in the caller's own workspace. Files come in with the upload tools (below), and `scan_library` registers what is there. |
| Jobs | A job started through MCP is owned by the caller; another user's job id is "unknown job", as on the HTTP routes. |
| Results | The tools are the stdio server's tools, unchanged, so a result is the same JSON the CLI and the HTTP routes give (tested against the stdio server on the same stores). Errors are the same catalogue payload (`code`, `message`, `fix`) in the tool error text. |
| Body size | A tool call is JSON and capped at 4 MiB. File bytes never go through a tool call: see the upload flow. |

## Bring a file in (SPL-226)

`start_upload` (name, size, sha256) returns the part size and count, or `status: complete` when the same bytes were stored before. `get_upload_part_urls` returns one presigned `PUT` per part; the agent sends each part's bytes straight to the object store with an ordinary HTTP client, then `complete_upload` verifies size and hash and the file is its `media_id`. `get_upload` lists the parts already stored, so an interrupted upload resumes. The raw-body `POST /api/v1/assets/upload` is refused on a hosted server (403 `upload.use_resumable`, SPL-247): it would carry the bytes through the API and its tunnel.

## Get a finished file out (SPL-226)

Renders and exports run on workers, so a hosted agent queues them (`queue_renders`, `export_project`; `render_timeline` renders inside the API process and is refused with `render.use_queue`), waits, and downloads by URL:

- **Wait cheaply.** `get_job` with `wait_seconds` (HTTP `GET /api/v1/jobs/{id}?wait=25`, at most 30) returns the moment the job finishes, or after that long with its current state, so a render is one or a few calls, not a polling loop. A job is `done`, `error` (see `error_info`) or `cancelled`; `render_queue_status` shows a whole batch.
- **Get the URL.** `get_download_url` (HTTP `GET /api/v1/downloads?job_id=...` or `?media_id=...`, CLI `split-video download-url MEDIA_ID`) returns a presigned `GET` for that one object: `url`, `size`, `content_type`, `filename`, `expires_in` (default 900 s, at most 3600) and `expires_at`. `filename` (optional argument) is signed into the URL as `Content-Disposition: attachment`, so a client that saves the response names the file properly; path separators, quotes and control characters are stripped. Range requests work. Ask again after it expires. It needs only the `read` scope: it changes nothing.
- **The bytes never pass through the API or a tool call.** The agent fetches `url` itself (`curl -L -o reel.mp4 "$URL"`). Another user's job id or file name is "unknown", like any id. On a workspace of local files there is no URL (`download.unsupported_backend`; the error names the path).

Upload is the mirror image: `start_upload` / `get_upload_part_urls` give presigned `PUT` URLs, the agent sends the bytes to the object store, `complete_upload` verifies them.

## The same flow from the command line (SPL-225)

An agent that runs shell commands instead of MCP uses `split-video --server URL ...` ([cli](../cli.md#against-a-hosted-server---server)): the same API, the same JSON, a key from `split-video login` (or `SPLIT_VIDEO_API_KEY`).

```bash
export SPLIT_VIDEO_SERVER=https://edit.example.com
split-video login                                   # device flow: approve the code in a browser, key stored 0600
split-video upload put gig.mp4                      # progress on stderr, JSON on stdout; run again to resume
split-video library scan --wait
split-video transcribe gig.mp4 --wait               # on a worker
split-video compose new reel
split-video apply-ops reel-ops.json --base-revision 1
split-video compose render reel --output reel.mp4 --wait
split-video download reel.mp4 -o reel.mp4
split-video usage
```

Exit codes and `--json-errors` are the local CLI's, so a script handles 409 (exit 3), 429 (retried after `Retry-After`, then `rate.limited`) and 503 (`queue.full`, `capacity.full`, `details.retry_after`) without parsing prose. `tests/integration/test_remote_cli.py` runs this flow end to end against the real hosted app (Postgres, moto S3, a real worker and ffmpeg) with the device flow for login; it is in the `hosted-contract` CI job.

### Example: upload, cut, render, download

Captured from `tests/integration/test_hosted_mcp_backends.py::test_render_on_a_worker_then_download_by_presigned_url` (Postgres, moto S3, a real worker and a real ffmpeg render; results trimmed, URL signatures elided):

```text
agent> start_upload {name: "gig.mp4", size: 26512, sha256: "66b39f8a..."}
server> {upload_id: "n2J7SCRn...", status: "uploading", part_size: 67108864, part_count: 1, deduplicated: false}
agent> get_upload_part_urls {upload_id: "n2J7SCRn...", part_numbers: [1]}
server> {parts: [{part_number: 1, size: 26512, method: "PUT", url: "https://storage.example/.../gig.mp4?uploadId=...&partNumber=1&X-Amz-Signature=...", headers: {"Content-Length": "26512"}}]}
agent> (HTTP, not a tool)  PUT <url>  <26512 bytes>            -> 200, straight to the object store
agent> complete_upload {upload_id: "n2J7SCRn..."}
server> {status: "complete", media_id: "gig.mp4", ...}
agent> scan_library {folder: ""}
server> {added: [{id: "a_6f22f42eb28663ff", path: "gig.mp4"}], total: 1, ...}
agent> create_timeline {name: "reel"}
agent> add_clip_to_timeline {name: "reel", video: "gig.mp4"}
server> {name: "reel", revision: 1, duration: 2.0, tracks: [{clips: [{id: "3d944d2d", source: "gig.mp4", ...}]}], ...}
agent> queue_renders {renders: [{project: "reel", output: "reel.mp4"}]}
server> {batch_id: "694bf29b...", counts: {queued: 1, ...}, jobs: [{job_id: "16492975...", output: "reel.mp4", state: "queued"}]}
agent> get_job {job_id: "16492975...", wait_seconds: 25}     (one call; returns when the worker is done)
server> {state: "done", fraction: 1.0, result: {output: "reel.mp4", duration: 2.0, width: 160, height: 120, fps: 30, ...}}
agent> get_download_url {job_id: "16492975...", filename: "My reel.mp4"}
server> {media_id: "reel.mp4", filename: "My reel.mp4", size: 42607, content_type: "video/mp4", method: "GET", url: "https://storage.example/.../reel.mp4?response-content-disposition=attachment...&X-Amz-Signature=...", expires_in: 900, ...}
agent> (HTTP, not a tool)  GET <url>                           -> 200, 42607 bytes, Content-Disposition: attachment; filename="My reel.mp4"
```

## Tests

`tests/integration/test_hosted_mcp.py` drives the app with the official MCP client over HTTP (in process): 401s, scopes per tool, two users sharing nothing (stores, timelines, assets, jobs), path escapes, JSON equal to the stdio server's, revocation. `tests/integration/test_hosted_mcp_backends.py` runs the assembled `create_hosted_app` over Postgres and moto S3: an upload by presigned URL, then work on the file, then a second user who sees none of it (CI job `hosted-contract`); the same file runs the example above, with a worker and a real render.

## Limits

Job closures: tools whose engine code still submits closures instead of `SpecWork` (see [workers](workers.md)) fail in hosted mode with a job error until their handler exists, on MCP as on HTTP. An engine function that fans work out to a thread pool of its own loses the caller context and fails closed (it never reaches another user's data). `display_path` in a few job messages names the bucket and the caller's own prefix.

## Limits and usage

Every key is rate limited, and renders are capped per user; the 429 carries `Retry-After` and a `code` an agent can act on. `get_usage` (also `GET /api/v1/usage`, `split-video keys usage`) reports requests, bytes uploaded and render minutes per key. Defaults, environment variables and the report's shape are in [limits](limits.md).
