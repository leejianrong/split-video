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
| Tenant scoping | A `PostgresJobQueue` is built for one tenant, like `PostgresProjectStore`; another tenant's id is "unknown job" for `status`, `cancel` and `list`. Workers claim across tenants and build each job's stores from its tenant. |
| Claiming | `SELECT ... FOR UPDATE SKIP LOCKED` under a short advisory lock, oldest first. Two workers never take one job. |
| Per-kind caps | `--kind-limit render=2` counts running jobs of the kind across all workers (the capacity model's "2 renders overall"). |
| Lease and heartbeat | A running job has a 30 s lease its worker renews every second. A worker that dies stops renewing; the job goes back to `queued`. |
| Retries | A lost worker, or work that raises `RetryableJobError`, requeues the job with backoff 5, 10, 20 ... up to 300 s, at most 3 attempts (`attempts`, `max_attempts`), then it fails (`WorkerLostError`). Any other exception fails the job at once: repeating a deterministic ffmpeg failure helps nobody. |
| Cancel | A queued job becomes `cancelled` in the same statement and never runs. For a running job the flag `cancel_requested` is set; its worker sees it at the next heartbeat (within about a second) and runs the callbacks the work registered with `on_cancel`, which terminates ffmpeg. A cancel that arrives while the worker is lost wins over the retry. |
| Time limit | Per kind, per attempt: render 2 h, proxy 1 h, anything else 1 h (`--kind-timeout KIND=SECONDS`). The worker stops the work like a cancel and the job fails with `JobTimeoutError`. |
| Shutdown | On SIGTERM a worker stops claiming and gives its running jobs back to the queue without using up an attempt. |
| Progress | `ctx.progress` and `ctx.set_result` are kept in memory and written by the heartbeat, so ffmpeg never waits on the database. |

Rows stay after a job finishes (the in-process queue forgets the oldest after 1000); pruning old rows is not built yet. There is no cap on queued jobs per user or in total yet (the capacity model's "refuse above 20 queued" belongs to the quota card SPL-215 and rate limits SPL-227).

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

## Tests

`tests/unit/test_postgres_jobs.py` (queue, claim races, retries, leases, cancel, timeouts, tenants, events) and `tests/integration/test_hosted_job_events.py` (a real worker process and the SSE stream) need a Postgres named by `SPLIT_VIDEO_TEST_DATABASE_URL` and skip without it; the CI `hosted-contract` job runs them. Each test uses its own tenant and job kind, so tests share a database without claiming each other's jobs.
