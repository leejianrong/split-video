"""What the hosted service shows an operator: JSON logs and Prometheus metrics (SPL-232, docs/hosted/observability.md).

Logs are one JSON object per line with the request id and the acting principal (the account id, which is also the
tenant). Metrics have no per-user labels: only route templates, job kinds, statuses and scopes, so cardinality is fixed.
`GET /metrics` exists only when `SPLIT_VIDEO_METRICS_TOKEN` is set and needs it as a bearer.
"""

from __future__ import annotations

import contextvars
import hmac
import json
import logging
import re
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Histogram, generate_latest
from prometheus_client.core import GaugeMetricFamily
from starlette.concurrency import run_in_threadpool
from starlette.responses import PlainTextResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from split_video import queue_depth
from split_video.identity import acting_principal
from split_video.jobs import JobQueue, JobStateChanged

METRICS_TOKEN_ENV = "SPLIT_VIDEO_METRICS_TOKEN"
REQUEST_ID_HEADER = "X-Request-Id"

request_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("request_id", default=None)

REGISTRY = CollectorRegistry()
REQUESTS = Counter(
    "split_video_http_requests_total",
    "HTTP requests by route template",
    ["method", "route", "status"],
    registry=REGISTRY,
)
LATENCY = Histogram(
    "split_video_http_request_duration_seconds", "HTTP request latency", ["method", "route"], registry=REGISTRY
)
JOBS = Counter("split_video_jobs_total", "Finished jobs", ["kind", "status"], registry=REGISTRY)
JOB_DURATION = Histogram(
    "split_video_job_duration_seconds",
    "Run time of finished jobs",
    ["kind", "status"],
    buckets=(1, 5, 15, 60, 300, 900, 1800, 3600, 7200),
    registry=REGISTRY,
)
JOB_WAIT = Histogram(
    "split_video_job_queue_wait_seconds",
    "Time from submit to start",
    ["kind"],
    buckets=(1, 5, 15, 60, 300, 900, 3600),
    registry=REGISTRY,
)
UPLOAD_BYTES = Counter("split_video_upload_bytes_total", "Bytes of completed uploads", registry=REGISTRY)
RATE_LIMITED = Counter(
    "split_video_rate_limit_rejections_total", "Requests refused by a rate limit", ["scope"], registry=REGISTRY
)


class _QueueDepth:
    """The queue's depth, read when scraped (the numbers are the ones `GET /api/v1/queue` serves)."""

    jobs: JobQueue | None = None

    def collect(self) -> Iterable[GaugeMetricFamily]:
        if self.jobs is None:
            return
        report = queue_depth.report(self.jobs)
        depth = GaugeMetricFamily("split_video_queue_jobs", "Jobs per kind and state", labels=["kind", "state"])
        oldest = GaugeMetricFamily(
            "split_video_queue_oldest_queued_age_seconds", "Age of the oldest queued job", labels=["kind"]
        )
        for row in report["kinds"]:
            depth.add_metric([row["kind"], "queued"], row["queued"])
            depth.add_metric([row["kind"], "running"], row["running"])
            oldest.add_metric([row["kind"]], row["oldest_queued_age_seconds"] or 0)
        yield depth
        yield oldest


_depth = _QueueDepth()
REGISTRY.register(_depth)


def watch_jobs(jobs: JobQueue) -> Callable[[], None]:
    """Count the jobs `jobs` finishes (workers' too, in hosted mode) and expose its depth. Returns the unsubscribe."""
    _depth.jobs = jobs

    def listener(event: Any) -> None:
        job = getattr(event, "job", None)
        if not isinstance(event, JobStateChanged) or job.state not in ("done", "failed", "cancelled"):
            return
        JOBS.labels(job.kind, job.state).inc()
        if job.started_at is not None:
            JOB_WAIT.labels(job.kind).observe(max(0.0, job.started_at - job.created_at))
            if job.finished_at is not None:
                JOB_DURATION.labels(job.kind, job.state).observe(max(0.0, job.finished_at - job.started_at))

    return jobs.subscribe(listener)


# Signed URLs, tokens and keys must never reach a log line, including inside an exception message.
_SECRET = re.compile(
    r"(?i)((?:x-amz-[a-z-]+|signature|sig|token|key|secret|password)=)[^&\s\"']+|(bearer\s+)\S+|\bsv[ks]_\w+"
)


def scrub(text: str) -> str:
    return _SECRET.sub(lambda m: f"{m.group(1) or m.group(2) or ''}[redacted]", text)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        who = acting_principal()
        entry: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "logger": record.name,
            "msg": scrub(record.getMessage()),
            "request_id": request_id.get(),
            "principal": who.id if who else None,
            **getattr(record, "fields", {}),
        }
        if record.exc_info:
            entry["exc"] = scrub(self.formatException(record.exc_info))
        return json.dumps({k: v for k, v in entry.items() if v is not None})


def configure_logging(level: int = logging.INFO) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=level, handlers=[handler], force=True)


log = logging.getLogger("split_video.access")


class ObservabilityMiddleware:
    """The outermost layer: a request id, the access log line, the request metrics, and `/metrics`."""

    def __init__(self, app: ASGIApp, env: Mapping[str, str]) -> None:
        self.app = app
        self.token = env.get(METRICS_TOKEN_ENV, "")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if scope["path"] == "/metrics" and self.token:
            await self._metrics(scope, receive, send)
            return
        rid = uuid.uuid4().hex
        reset = request_id.set(rid)
        status = 500
        start = time.perf_counter()

        async def send_with_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message.setdefault("headers", []).append((REQUEST_ID_HEADER.lower().encode(), rid.encode()))
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        finally:
            elapsed = time.perf_counter() - start
            route = getattr(scope.get("route"), "path", None) or "unmatched"
            method = scope["method"]
            REQUESTS.labels(method, route, str(status)).inc()
            LATENCY.labels(method, route).observe(elapsed)
            principal = scope.get("state", {}).get("principal")
            log.info(
                "%s %s %s",
                method,
                route,
                status,
                extra={
                    "fields": {
                        "method": method,
                        "route": route,
                        "status": status,
                        "duration_ms": round(elapsed * 1000, 1),
                        "principal": principal.id if principal else None,
                    }
                },
            )
            request_id.reset(reset)

    async def _metrics(self, scope: Scope, receive: Receive, send: Send) -> None:
        sent = dict(scope["headers"]).get(b"authorization", b"").decode()
        response: Response
        if hmac.compare_digest(sent.encode(), f"Bearer {self.token}".encode()):
            body = await run_in_threadpool(generate_latest, REGISTRY)
            response = Response(body, media_type=CONTENT_TYPE_LATEST)
        else:
            response = PlainTextResponse("unauthorized", 401, {"WWW-Authenticate": "Bearer"})
        await response(scope, receive, send)
