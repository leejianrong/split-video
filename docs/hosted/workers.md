# Job queue and workers (hosted mode)

Local mode keeps the in-process queue (`InProcessJobQueue`) and is unchanged. Hosted mode runs the same `JobQueue` interface (`submit`, `status`, `cancel`, `result`, `wait`, `list`, `subscribe`) on Postgres, and the work runs in separate worker processes ([ADR 0005](../adr/0005-hosted-service.md), cards SPL-216 and SPL-219). Install the libraries with `pip install 'split-video[hosted]'`.

```
API process                         Postgres                      worker process(es)
PostgresJobQueue.submit  ──INSERT──> sv_jobs  <──claim/heartbeat── JobWorker (split-video worker)
status / cancel / result ──────────>   │  ^                          runs handler(payload) with ffmpeg
SSE /api/v1/events <──LISTEN sv_jobs───┘  └──NOTIFY on every change
```

## Work is data

A closure cannot leave the process, so durable jobs carry a **handler name and a JSON payload** (`job_specs.py`). `SpecWork(handler, payload, run)` is both: callable like the closures the local queue runs, and serialisable for the durable one. A worker looks the handler up in `HANDLERS` (`@register_handler("name")`), calls it with the payload and the tenant's stores (`WorkerEnv`), and gets the closure back. `PostgresJobQueue.submit` refuses a plain function. The result of a job must be JSON-safe; it is stored in the row and returned by `result`.

## Queue semantics (`postgres_jobs.py`)

| Behaviour | How |
| --- | --- |
| Tenant scoping | A `PostgresJobQueue` is built for one tenant, like `PostgresProjectStore`; another tenant's id is "unknown job" for `status`, `cancel` and `list`. Workers claim across tenants and build each job's stores from its tenant. The API process uses `PostgresJobQueue(pool, None)`, which sees every tenant and files each job under its `owner` as the tenant ([identity](identity.md)). |
| Claiming | `SELECT ... FOR UPDATE SKIP LOCKED` under a short advisory lock, oldest first. Two workers never take one job. |
| Per-kind caps | `--kind-limit render=2` counts running jobs of the kind across all workers (the capacity model's "2 renders overall"). |
| Lease and heartbeat | A running job has a 30 s lease its worker renews every second. A worker that dies stops renewing; the job goes back to `queued`. |
| Retries | A lost worker, or work that raises `RetryableJobError`, requeues the job with backoff 5, 10, 20 ... up to 300 s, at most 3 attempts (`attempts`, `max_attempts`), then it fails (`WorkerLostError`). Any other exception fails the job at once: repeating a deterministic ffmpeg failure helps nobody. |
| Cancel | A queued job becomes `cancelled` in the same statement and never runs. For a running job the flag `cancel_requested` is set; its worker sees it at the next heartbeat (within about a second) and runs the callbacks the work registered with `on_cancel`, which terminates ffmpeg. A cancel that arrives while the worker is lost wins over the retry. |
| Time limit | Per kind, per attempt: render 2 h, proxy 1 h, transcription 3 h, on-screen text 2 h, anything else 1 h (`--kind-timeout KIND=SECONDS`). The worker stops the work like a cancel and the job fails with `JobTimeoutError`. |
| Shutdown | On SIGTERM a worker stops claiming and gives its running jobs back to the queue without using up an attempt. |
| Progress | `ctx.progress` and `ctx.set_result` are kept in memory and written by the heartbeat, so ffmpeg never waits on the database. |

Rows stay after a job finishes (the in-process queue forgets the oldest after 1000); pruning old rows is not built yet. Queue depth is capped (5 queued renders per user, 5 queued transcriptions and 10 queued jobs per analysis kind, 20 queued jobs overall) and a user's second render is not claimed while the first runs; see [limits](limits.md).

## Progress over SSE across processes

Every state change and every progress write ends with `NOTIFY sv_jobs, '<job id>'`. `PostgresJobQueue.subscribe` (what the event bus calls when a browser connects) LISTENs, re-reads the notified row, and emits the same `JobSubmitted`, `JobProgress` and `JobStateChanged` events the in-process queue does, so `GET /api/v1/events` and its payloads are unchanged. Differences from in-process:

- Changes that land between two reads of a row are folded into one event, so a progress may arrive attached to a `state` event. The last state of a job is never lost.
- A job that a worker claims before the listener reads it is still announced as `submitted` (queued) first.
- A slow re-read of recently updated rows (every 3 s) covers a missed notification or a reconnect of the listening connection.
- The listener exists only while somebody is subscribed; with nobody connected the queue costs nothing.

## Running a worker

```bash
export SPLIT_VIDEO_DATABASE_URL=...        # from the cluster's secret store; never an argument
export SPLIT_VIDEO_S3_BUCKET=...           # and the SPLIT_VIDEO_S3_* variables, see storage-backends.md
split-video db migrate                      # once; creates sv_projects and sv_jobs
split-video worker --kind render --kind-limit render=2 --concurrency 1
```

`split-video worker` is an operator command with no API or MCP twin. Options: `--kind` (repeatable, default every kind), `--concurrency` (jobs at once in this process, default 1), `--kind-limit KIND=N`, `--kind-timeout KIND=SECONDS`. Each job's media is the tenant's own prefix of the bucket (`SPLIT_VIDEO_S3_PREFIX` plus the tenant id). One worker process is one container: its CPU and memory limits bound the ffmpeg children.

## Render and proxy workers (SPL-217)

`render` and `proxy` are the two handlers so far. `job_work.render_work` and `proxy_work` return a `SpecWork`, so the editor routes, the render queue and the library scan are unchanged: locally the closure runs in process, and with a `PostgresJobQueue` the same call stores its payload.

| Handler | Payload | Runs |
| --- | --- | --- |
| `render` | `{timeline, out_id, filename, width, height, preset, fit, name, captions}`: a JSON snapshot of the timeline (`timeline.to_dict`) and the options | `timeline_service.run_render` with the tenant's `MediaStore`; the output is written to `out_id` in the object store |
| `proxy` | `{asset_id, force}` | `proxy.prepare`: the 640 px proxy and the thumbnail strip, stored beside the original |

The worker fetches nothing itself: `S3MediaStore.local_path` and `write_local` stage files in `$TMPDIR` for ffmpeg, which every command already runs with `-nostdin`. A cancelled, failed or timed-out render deletes its partial output. Transcription and analysis are the next section; a job whose handler this worker does not know fails with `UnknownHandlerError`, so deploy workers before the API that submits a new handler.

## Transcription and analysis workers (SPL-218)

In hosted mode the API process never transcribes, analyses or reads on-screen text: the HTTP route (or MCP tool) validates the request, queues a job and answers at once, and a worker runs it. Local mode is unchanged (the same functions run in the in-process queue). Every one of these is a `SpecWork` whose payload is plain JSON (asset ids and options, never bytes or paths) and whose result is written back through the tenant's own `MediaStore` or `ProjectStore`:

| Kind | Handler | Payload | Writes |
| --- | --- | --- | --- |
| `transcription` | `transcription` | `{asset_id, model, language, vocabulary, force}` | the transcript and its info, next to the asset |
| `analysis` | `analysis`, `report_prepare` | `{source, thresholds}` (YAMNet audio classes); `{asset_id}` (loudness, silence scan, classification) | the classification cache, report signals |
| `scene_analysis` | `scene_analysis` | `{asset_id, threshold, min_gap, screen_threshold, force}` | scene changes and the activity curve |
| `ocr` | `ocr` | `{asset_id, interval, max_frames, force}` | on-screen text |
| `describe` | `describe` | `{asset_id, interval, max_frames, model, force}` | frame descriptions ([describe](../describe.md)) |
| `split` | `split` | `{source, silence_threshold, ..., base_revision}` | the segments (a revision conflict fails the job) |
| `waveform` | `waveform` | `{asset_id}` | peaks and loudness |
| `library_scan` | `library_scan` | `{folder, proxies, owner}` | the asset table (and `proxy` jobs when asked) |

Highlights (`suggest_highlights`, `highlights_video`'s planning) only read what these jobs stored and are not heavy, so they stay in the API process; `highlights_video` queues its renders like any export. `library_scan` is a worker job too (`analysis` pool kind `library_scan`; with `proxies` its handler queues the `proxy` jobs through `WorkerEnv.jobs`, the tenant's own queue); `preview_range` still holds a closure and is not accepted by the durable queue.

The doors: `POST /assets/{id}/transcribe`, `/scenes`, `/ocr`, `/waveform`, `/report/prepare`, `/assets/{id}/split` and `/analyze` return `{job_id}` as before. The MCP tools `transcribe_asset`, `analyze_audio`, `analyze_scenes`, `ocr_asset`, `describe_asset` and `prepare_asset` do the same on a hosted server (they return `{job_id, kind, queued}`, or the stored result straight away when it is current: a reusable transcript, a cached analysis), so follow them with `get_job` (`wait_seconds`) and stop them with `cancel_job`. Progress, `events` and cancel are the cross-process paths above; a cancelled transcription stops within about a second (the model runs on a helper thread that is abandoned after its current chunk) and stores nothing.

### Worker pools

```bash
split-video worker --pool transcription --concurrency 1 --cpus 4          # base.en, one at a time
split-video worker --pool analysis --concurrency 2 --cpus 4               # analysis, scenes, ocr, describe, split, waveform
split-video worker --pool render --kind-limit render=2 --concurrency 1 --cpus 8   # render, proxy, preview_range
```

`--pool` adds its kinds to `--kind` (`transcription`, `analysis`, `render`; see `queue_depth.WORKER_POOLS`). `--kind-limit transcription=1` is the default and counts running transcriptions across **all** workers (the capacity model's "1 overall"); raise it with a second CPU node. `--concurrency 1` keeps one process to one model in memory (about 0.8 GB for `base.en`).

| Setting | Meaning |
| --- | --- |
| `SPLIT_VIDEO_TRANSCRIPTION_MODEL` | the model used when the request names none; default `base.en` (the capacity model: about 3 min per hour of audio). A transcript that already exists is reused whatever model made it unless the request asks for a model by name. |
| `SPLIT_VIDEO_WORKER_MODEL_DIR` | where the worker finds models (`SPLIT_VIDEO_MODEL_SEED` is the fallback): a mounted volume or the image. Models are not in git or in the bucket. |
| `SPLIT_VIDEO_TRANSCRIPTION_ALLOW_DOWNLOAD=1` | let a job download a model it does not have (needs egress to the model host). Off by default: without it a missing model fails the job with `transcription.model_missing` (the message names the model and the folder; the fix is for the operator). A worker that lacks the optional package fails it with `extra.transcription_missing`. |
| `--device cpu\|cuda` (`SPLIT_VIDEO_TRANSCRIPTION_DEVICE`) | passed to faster-whisper (`cuda` uses float16). CPU is the supported path; `cuda` has not been run: there is no GPU on the development machine. |

The YAMNet model for `analysis` and the Tesseract program for `ocr` and the `describe` extra with its weights (`SPLIT_VIDEO_DESCRIBE_ALLOW_DOWNLOAD=1` or a mounted model folder) must be on the worker image; without them the job fails with `model.missing`, `extra.ocr_missing`, `extra.describe_missing` or `describe.model_missing`, as locally. The API process needs none of these (its routes skip the "is it installed" check when the queue is durable).

### Queue depth for an autoscaler

`GET /api/v1/queue`, the MCP tool `get_queue_depth` and `split-video queue-depth` (an operator command that reads `SPLIT_VIDEO_DATABASE_URL`) return one JSON a scaler can poll. Any key with the `read` scope may ask: it holds counts, no job ids, labels or owners.

```json
{"queued": 3, "running": 1, "oldest_queued_age_seconds": 42.1, "queue_limit": 20,
 "kinds": [{"kind": "transcription", "pool": "transcription", "queued": 2, "running": 1,
            "oldest_queued_age_seconds": 42.1, "queue_limit": 5}, {"kind": "scene_analysis", "pool": "analysis", ...}]}
```

Every kind is listed, with zeros when idle. Scale a pool on `queued` per pool (sum its kinds) or on `oldest_queued_age_seconds`; the capacity model's trigger is "above 1 h of audio queued". No autoscaler manifest is written (SPL-231).

### Queue depth limits

| Limit | Default | Refusal |
| --- | --- | --- |
| queued transcriptions, all users | 5 (`SPLIT_VIDEO_LIMIT_QUEUED_TRANSCRIPTION`) | 503 `queue.full`, `details.kind`, `Retry-After: 60` |
| queued jobs of one analysis kind (`analysis`, `scene_analysis`, `ocr`, `describe`, `split`, `waveform`, `library_scan`) | 10 (`SPLIT_VIDEO_LIMIT_QUEUED_ANALYSIS`) | the same |
| queued jobs overall | 20 | 503 `queue.full` (existing) |

These are the same refusal as SPL-227's global cap ([limits](limits.md)): the whole service is full, the caller did nothing wrong, so 503, not 429. 0 turns a limit off.

### Limits

What the worker enforces itself: the per-attempt time limit (render 2 h, proxy 1 h), the per-kind caps across workers, `--concurrency`, and `--cpus N` (also `SPLIT_VIDEO_WORKER_CPUS`), which pins the process and so its ffmpeg children to N CPUs. Without it ffmpeg sees every core of the node whatever the container's CPU quota says and starts that many threads; the capacity model asks for 8 threads per render. What the container runtime enforces (Kubernetes manifests are SPL-231):

| Worker | CPU limit | Memory limit | Scratch (`emptyDir` at `/scratch`) | Basis |
| --- | --- | --- | --- | --- |
| render, `--concurrency 1 --kind render --kind-limit render=2 --cpus 8` | 8 | 2 GiB | 30 GiB | about 0.8 GB RAM per render, measured; headroom for 4K and captions (est.). Scratch holds the staged sources and the output; 10 GB is the upload cap. |
| proxy, `--concurrency 2 --kind proxy --cpus 2` | 2 | 1 GiB | 30 GiB | cheap, but it delays renders (est.) |

These numbers are proposals for Jian to approve (MVP milestone M2), not measured on the node.

### Image

`Dockerfile.worker` builds a small image: Python, ffmpeg, the `hosted` extra, no frontend and no models. It runs as a non-root user (uid 10001) and writes only to `/scratch`. The rest of the pod hardening in the [threat model](threat-model.md) (read-only root, no egress except Postgres and the object store, dropped capabilities, default seccomp) is runtime configuration for SPL-231 and card N2; none of it can be set in an image. The image has not been built or run yet (no Docker on the development machine); the same install steps were run by hand (`uv sync --frozen --no-dev --extra hosted`, then `split-video worker --help`). One pod per job (threat model U1) is a later step; today a worker pod runs jobs one after another.

## Tests

`tests/unit/test_postgres_jobs.py` (queue, claim races, retries, leases, cancel, timeouts, tenants, events), `tests/unit/test_worker_handlers.py` (a real render and proxy through the queue, the time limit and a cancel killing real ffmpeg) and `tests/integration/test_hosted_job_events.py` (a real worker process and the SSE stream), `tests/unit/test_heavy_workers.py` (transcription and the other heavy handlers through a real worker thread with a fake model, the missing-model rules, queue depth and its limits) and `tests/integration/test_hosted_heavy_jobs.py` (the HTTP routes and MCP tools queue, a worker runs them, cancel, scopes, a second user sees nothing, 503 when full) need a Postgres named by `SPLIT_VIDEO_TEST_DATABASE_URL` and skip without it; the CI `hosted-contract` job runs them. Each test uses its own tenant and job kind, so tests share a database without claiming each other's jobs.
