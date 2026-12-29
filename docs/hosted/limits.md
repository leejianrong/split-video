# Rate limits, queue caps and usage

Hosted mode only. Nothing here is deployed; it is built and tested. The defaults come from the [capacity model](capacity-model.md). Code: `src/split_video/limits.py` (rules), `usage.py` (counters and report), `postgres_limits.py` (shared state).

## What is limited

| Limit | Default | Applies to | Refusal |
|---|---|---|---|
| Requests per API key | 120 a minute, burst 40 | every request that carries an API key (HTTP and `/mcp`) | 429 `rate.limited` |
| Requests per account | 300 a minute, burst 100 | all of one account's keys and its browser sessions together | 429 `rate.limited` |
| Credential-free routes | 20 a minute, burst 10, per client address | `/auth/login`, `/auth/callback`, `/auth/device`, `/auth/device/code`, `/auth/device/token` | 429 `rate.limited` |
| Renders running per user | 1 | workers will not claim a second render of a user who has one running (the user's others wait) | none, the job waits |
| Renders queued per user | 5 | queueing a sixth render while five wait | 429 `queue.user_limit` |
| Jobs queued overall | 20 | any new job while 20 wait, from all users | 503 `queue.full` |
| Jobs queued per kind | 5 transcriptions, 10 per analysis kind | a new job of that kind while that many wait, from all users ([workers](workers.md#queue-depth-limits)) | 503 `queue.full`, `details.kind` |
| New uploads, whole service | 85% full | starting a new upload (a deduplicated file stores nothing and is not asked) | 503 `capacity.full`, `Retry-After: 300` |
| Abuse reports per account | 5 at once, then 1 a minute (`SPLIT_VIDEO_LIMIT_REPORTS_RPM`, `..._REPORTS_BURST`) | `POST /reports`, MCP `report_content`, `report create`; invalid reports count too ([safety](safety.md)) | 429 `rate.limited` |
| Storage per user | 50 GB | starting an upload, asking for part URLs, joining the parts ([lifecycle](lifecycle.md)) | 413 `quota.storage_exceeded` |

The limiter is a token bucket: a key may burst up to its burst size and then gets its rate. A request that is refused is not counted in usage. The sign-in routes are limited by address, tighter than everything else, because anyone can call them. Behind a proxy, set `SPLIT_VIDEO_CLIENT_IP_HEADER` (for example `CF-Connecting-IP`) so the address is the client's, not the proxy's; only do that when a proxy you control always sets the header, otherwise a caller could choose their own address.

A batch of renders (`queue_renders`, `POST /compose/render-queue`) that goes over the per-user cap does not fail as a whole: the renders that fit are queued and the rest come back as failed jobs with code `queue.user_limit`, like any other per-render error.

## Global admission (SPL-243)

Jobs: nothing more is queued above 20 queued overall (`queue.full`, above). Uploads: `admission.py` refuses a **new** upload while the service's storage is at or above 85% (503 `capacity.full`, `Retry-After: 300`, `details.used_percent` and `threshold_percent`), after the per-user quota check; uploads already started can finish. What "full" means depends on the backend, so the measure is pluggable (`CapacityMetric.used_fraction()`), and there are two, chosen by environment:

| Setting | Measure |
| --- | --- |
| `SPLIT_VIDEO_ADMISSION_DISK_PATH` | the filesystem that holds this path (an object store on the same node), used / (used + available), as `df` shows it |
| `SPLIT_VIDEO_ADMISSION_CAPACITY_BYTES` | the bytes under the deployment's bucket prefix against this budget (a store that does not report its disk); the bucket listing is cached for 60 s |
| `SPLIT_VIDEO_ADMISSION_UPLOAD_THRESHOLD` | the percentage, default `85`, `0` turns it off |

With neither measure set nothing is refused on capacity (the default of a dev setup). The disk path wins if both are set. The refusal comes over HTTP, the MCP `start_upload` tool and the CLI with the same catalogue payload.

## The refusal

HTTP status 429 (503 for `queue.full` and `capacity.full`), header `Retry-After: <seconds>` (whole seconds, at least 1) and the usual error body:

```json
{"detail": "too many requests for this API key: at most 120 a minute", "code": "rate.limited",
 "message": "...", "fix": "...", "details": {"scope": "API key", "limit": 120, "retry_after": 2}}
```

Over MCP the `/mcp` request itself is refused the same way (an HTTP 429 with the same body and header, before any tool runs); a render refused by the queue caps comes back as the tool's error with the same `code`. Agents should wait `Retry-After` seconds, and poll less: `get_job` with `wait_seconds` replaces a polling loop.

## Configuration

Environment variables, read when the server starts. A value of 0 turns that limit off. A value that is not a whole number stops the server with a message naming the variable.

| Variable | Default |
|---|---|
| `SPLIT_VIDEO_LIMIT_KEY_RPM`, `SPLIT_VIDEO_LIMIT_KEY_BURST` | 120, 40 |
| `SPLIT_VIDEO_LIMIT_USER_RPM`, `SPLIT_VIDEO_LIMIT_USER_BURST` | 300, 100 |
| `SPLIT_VIDEO_LIMIT_PUBLIC_RPM`, `SPLIT_VIDEO_LIMIT_PUBLIC_BURST` | 20, 10 |
| `SPLIT_VIDEO_LIMIT_RENDERS_RUNNING_PER_USER` | 1 (workers read it too; `split-video worker --user-kind-limit render=N` overrides) |
| `SPLIT_VIDEO_LIMIT_RENDERS_QUEUED_PER_USER` | 5 |
| `SPLIT_VIDEO_LIMIT_QUEUED_OVERALL` | 20 |
| `SPLIT_VIDEO_LIMIT_QUEUED_TRANSCRIPTION`, `SPLIT_VIDEO_LIMIT_QUEUED_ANALYSIS` | 5, 10 |
| `SPLIT_VIDEO_CLIENT_IP_HEADER` | unset (use the socket address) |

Buckets live in Postgres (`sv_rate_buckets`), so every API replica shares them; each hit is one short transaction on one row. Tests and a single-process server can use `InMemoryRateLimiter` behind the same `RateLimiter` interface.

## Usage per key

Counters per API key and UTC day, in `sv_key_usage`:

- `requests`: admitted requests of the key, over HTTP and `/mcp`.
- `bytes_uploaded`: the size of a resumable upload, counted once when it is completed.
- `render_seconds` (reported also as `render_minutes`): the duration of a finished render's output, credited to the key that queued it. Renders queued from a browser session have no key and are not counted per key.

Requests are buffered in memory and written every 10 seconds and on shutdown, and a report flushes first, so a report is current for this process; another replica's last few seconds may be missing. A crash loses at most the buffered seconds.

One JSON, three doors:

- `GET /api/v1/usage?days=30&key_id=...` (read scope; 501 `auth.not_configured` on a local server)
- MCP tool `get_usage(days, key_id)`
- `split-video keys usage --account ACCOUNT_ID [--key KEY_ID] [--days N]` (operator command, reads `SPLIT_VIDEO_DATABASE_URL`)

```json
{"account": "7c1e...", "days": 30, "since": "2026-12-01",
 "keys": [{"key_id": "k_...", "name": "my agent", "prefix": "svk_ab12", "scopes": ["read", "write", "render"],
           "revoked": false, "expired": false, "last_used_at": 1798000000.0,
           "requests": 412, "bytes_uploaded": 52428800, "render_seconds": 180.0, "render_minutes": 3.0}],
 "totals": {"requests": 412, "bytes_uploaded": 52428800, "render_seconds": 180.0, "render_minutes": 3.0}}
```

A runaway agent shows up as a key whose `requests` grows far faster than its siblings; revoke it with `DELETE /api/v1/auth/keys/{id}` and its next request is a 401.

## Not built

Quotas (storage, render minutes per month) and billing are SPL-215. The Cloudflare WAF rule in front of the device routes is still worth having, since an address limit in the app only protects the app. Limits are not per-route; transcription and analysis no longer run in the API process (they are worker jobs with queue depth caps, [workers](workers.md)), so the request rate no longer bounds them.
