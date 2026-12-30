"""Queue depth per job kind: what an autoscaler (a KEDA scaler, a cron script) polls to size the worker pools (SPL-218).

One JSON, three doors: `GET /api/v1/queue`, the MCP tool `get_queue_depth` and `split-video queue-depth`. It counts
jobs, never shows who owns them or what they are called, so any key with the `read` scope may ask. It works on any
`JobQueue` (the durable queue in hosted mode, the in-process one locally); a `LimitedJobs` adds the depth limits.

```json
{"queued": 3, "running": 1, "oldest_queued_age_seconds": 42.1, "queue_limit": 20,
 "kinds": [{"kind": "transcription", "pool": "transcription", "queued": 2, "running": 1,
            "oldest_queued_age_seconds": 42.1, "queue_limit": 5}, ...]}
```

`pool` is the worker pool that serves the kind (`split-video worker --pool NAME`, `WORKER_POOLS`); a kind with no jobs
is still listed (with zeros) so a scaler sees 0 rather than a missing series. `queue_limit` is the depth at which a new
job of the kind is refused with 503 `queue.full` (null: no limit).
"""

from __future__ import annotations

import time
from typing import Any

from split_video.jobs import (
    ANALYSIS,
    DESCRIBE,
    LIBRARY_SCAN,
    OCR,
    PREVIEW_RANGE,
    PROXY,
    RENDER,
    SCENE_ANALYSIS,
    SPLIT,
    TRANSCRIPTION,
    WAVEFORM,
    JobQueue,
)

# The worker pools: which job kinds one kind of worker process serves (`split-video worker --pool`).
WORKER_POOLS: dict[str, tuple[str, ...]] = {
    "transcription": (TRANSCRIPTION,),
    "analysis": (ANALYSIS, SCENE_ANALYSIS, OCR, DESCRIBE, SPLIT, WAVEFORM, LIBRARY_SCAN),
    "render": (RENDER, PROXY, PREVIEW_RANGE),
}
# The default cap on running jobs of a kind across all workers (capacity model: one transcription at a time).
DEFAULT_KIND_LIMITS: dict[str, int] = {TRANSCRIPTION: 1}


def pool_of(kind: str) -> str | None:
    return next((pool for pool, kinds in WORKER_POOLS.items() if kind in kinds), None)


def report(
    jobs: JobQueue, limits: tuple[dict[str, int], int] | None = None, now: float | None = None
) -> dict[str, Any]:
    """The depth of `jobs`, per kind and in all (see the module description). `limits` is `Limits.queue_limits()`;
    a `LimitedJobs` supplies its own."""
    now = time.time() if now is None else now
    queued, running = jobs.list(state="queued"), jobs.list(state="running")
    if limits is None and hasattr(jobs, "queue_limits"):
        limits = jobs.queue_limits()
    per_kind, overall = limits or ({}, 0)
    kinds = [k for kinds in WORKER_POOLS.values() for k in kinds]
    kinds += sorted({i.kind for i in (*queued, *running)} - set(kinds))

    def summary(waiting: list[Any], busy: list[Any]) -> dict[str, Any]:
        oldest = min((i.created_at for i in waiting), default=None)
        return {
            "queued": len(waiting),
            "running": len(busy),
            "oldest_queued_age_seconds": None if oldest is None else round(max(0.0, now - oldest), 3),
        }

    rows = []
    for kind in kinds:
        row = summary([i for i in queued if i.kind == kind], [i for i in running if i.kind == kind])
        rows.append({"kind": kind, "pool": pool_of(kind), **row, "queue_limit": per_kind.get(kind) or None})
    return {**summary(queued, running), "queue_limit": overall or None, "kinds": rows}
