# Observability

What the app itself exposes in hosted mode: JSON logs and Prometheus metrics. Running Prometheus, Grafana or an alert manager is the operator's job; this page lists what to scrape, alert on and plot.

## Logs

`split-video hosted` and `split-video worker` write one JSON object per line to stderr: `ts`, `level`, `logger`, `msg`, and when known `request_id` and `principal` (the account id, which is also the tenant). The access line (logger `split_video.access`) adds `method`, `route`, `status` and `duration_ms`. Every response carries the id in `X-Request-Id`, and every log line written while serving that request has it too.

The access line names the route template (`/api/v1/jobs/{job_id}`), never the raw path or query string. Messages and tracebacks pass through a scrubber that replaces `token=`, `key=`, `signature=`, `X-Amz-*=` values and `Bearer ...` credentials with `[redacted]`. Cookies and headers are never logged.

## Metrics

`GET /metrics` (Prometheus text format) exists only when `SPLIT_VIDEO_METRICS_TOKEN` is set, and then needs `Authorization: Bearer <token>`. Without the variable the route does not exist. A bearer was chosen over a separate port because it needs no second listener or network rule; keep `/metrics` off the public ingress anyway. Prometheus scrape config: `authorization: {credentials_file: ...}`.

There are no per-user labels. Label values are route templates, job kinds, statuses and rate-limit scopes.

| Metric | Type | Labels |
| --- | --- | --- |
| `split_video_http_requests_total` | counter | `method`, `route`, `status` |
| `split_video_http_request_duration_seconds` | histogram | `method`, `route` |
| `split_video_jobs_total` | counter | `kind`, `status` (`done`, `failed`, `cancelled`) |
| `split_video_job_duration_seconds` | histogram | `kind`, `status` |
| `split_video_job_queue_wait_seconds` | histogram | `kind` |
| `split_video_queue_jobs` | gauge | `kind`, `state` (`queued`, `running`) |
| `split_video_queue_oldest_queued_age_seconds` | gauge | `kind` |
| `split_video_upload_bytes_total` | counter | none |
| `split_video_rate_limit_rejections_total` | counter | `scope` (`account`, `API key`, `address`, `account (reports)`) |

Limits of what is measured:

* Job metrics come from the job events each API replica listens to, so workers' jobs are counted, but every API replica counts every job. Aggregate them with `max by (...)`, not `sum`, when you run more than one replica.
* Upload bytes are counted by the replica that joins the parts.
* The `/api/v1/events` stream stays open for minutes; exclude `route="/api/v1/events"` from latency panels.
* Worker processes expose no metrics of their own; their job outcomes arrive through the API replicas above.

## Suggested alerts

Thresholds are starting points; tune them to the capacity model ([capacity-model.md](capacity-model.md)).

```yaml
- alert: JobFailureRateHigh        # SLO: under 5% of jobs fail
  expr: sum(rate(split_video_jobs_total{status="failed"}[30m])) / sum(rate(split_video_jobs_total[30m])) > 0.05
  for: 15m
- alert: QueueWaitHigh             # SLO: p95 queue wait under 5 minutes
  expr: histogram_quantile(0.95, sum by (le) (rate(split_video_job_queue_wait_seconds_bucket[15m]))) > 300
  for: 10m
- alert: OldestQueuedJobStuck      # no worker is claiming (pool down or at capacity)
  expr: max(split_video_queue_oldest_queued_age_seconds) > 900
  for: 5m
- alert: ServerErrors              # SLO: under 1% of requests are 5xx
  expr: sum(rate(split_video_http_requests_total{status=~"5.."}[5m])) / sum(rate(split_video_http_requests_total[5m])) > 0.01
  for: 10m
- alert: SlowRequests              # SLO: p95 under 1 s, streams excluded
  expr: histogram_quantile(0.95, sum by (le) (rate(split_video_http_request_duration_seconds_bucket{route!="/api/v1/events"}[10m]))) > 1
  for: 15m
- alert: RateLimitSpike            # abuse or a client in a retry loop
  expr: sum(rate(split_video_rate_limit_rejections_total[5m])) > 5
  for: 10m
- alert: MetricsDown
  expr: up{job="split-video"} == 0
  for: 2m
```

## Suggested dashboard panels

* Requests per second by status class, and 5xx ratio.
* Request latency p50 and p95 by route (top 10 routes by rate).
* Jobs finished per minute by kind and status; job failure ratio per kind.
* Job duration p50 and p95 per kind.
* Queue depth (`split_video_queue_jobs`) and oldest queued age per kind: the same numbers an autoscaler polls ([workers.md](workers.md#queue-depth-for-an-autoscaler)).
* Queue wait p95 per kind.
* Upload bytes per hour.
* Rate-limit rejections per scope.
