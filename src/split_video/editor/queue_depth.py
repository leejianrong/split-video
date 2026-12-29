"""HTTP route for the queue depth per job kind: `GET /queue` (SPL-218, `queue_depth.py`)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from split_video import queue_depth
from split_video.jobs import JobQueue


class KindDepthOut(BaseModel):
    kind: str
    pool: str | None = Field(description="The worker pool that serves this kind (`split-video worker --pool`).")
    queued: int
    running: int
    oldest_queued_age_seconds: float | None = Field(description="Age of the longest-waiting queued job; null if none.")
    queue_limit: int | None = Field(description="Queued jobs of this kind above which new ones are refused (503).")


class QueueDepthOut(BaseModel):
    queued: int
    running: int
    oldest_queued_age_seconds: float | None
    queue_limit: int | None = Field(description="Queued jobs overall above which new ones are refused (503).")
    kinds: list[KindDepthOut]


def make_router(jobs: JobQueue) -> APIRouter:
    router = APIRouter()

    @router.get("/queue", response_model=QueueDepthOut, tags=["jobs"])
    async def get_queue_depth() -> dict[str, Any]:
        """How many jobs wait and run, per job kind and in all, with the age of the oldest queued one: what an
        autoscaler polls to size the worker pools. Counts only, whole service (no job ids, labels or owners). CLI
        `queue-depth`, MCP `get_queue_depth`."""
        return await run_in_threadpool(queue_depth.report, jobs)

    return router
