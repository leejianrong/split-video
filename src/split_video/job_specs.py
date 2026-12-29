"""Work that can cross a process boundary: a handler name plus a JSON payload, instead of a closure.

`JobQueue.submit` takes a function, which only the in-process queue can run. A durable queue stores the job and a
worker in another process runs it, so the work has to be data. `SpecWork` is both: it is the same
`Callable[[JobContext], Any]` the local queue calls (nothing changes locally), and it carries the `handler` name and
JSON `payload` that `PostgresJobQueue` stores. A worker looks the handler up in `HANDLERS`, calls it with the
payload to get the same closure back, and runs it.

A handler is `(env, payload) -> work`, where `env` holds the stores of the job's tenant. Handlers live next to the
work builders (`job_work.py`) so the closure and its payload are described in one place.

This module imports nothing from the rest of the engine except the stores' protocols.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from split_video.jobs import JobContext, JobError
from split_video.media_store import MediaStore
from split_video.store import ProjectStore


class UnknownHandlerError(JobError):
    """A job names a handler this worker does not have (a newer API than the worker image, or a typo)."""


class RetryableJobError(JobError):
    """Raised by work for a failure worth another attempt (a store that was briefly unreachable). Any other
    exception fails the job at once: re-running a deterministic ffmpeg failure only repeats it."""


@dataclass(frozen=True)
class WorkerEnv:
    """What a handler may use: the job's tenant and that tenant's stores."""

    tenant: str
    media: MediaStore
    store: ProjectStore
    jobs: Any = None  # this tenant's queue, for the one handler that queues more jobs (`library_scan` -> `proxy`)


Handler = Callable[[WorkerEnv, dict[str, Any]], Callable[[JobContext], Any]]
HANDLERS: dict[str, Handler] = {}


def register_handler(name: str) -> Callable[[Handler], Handler]:
    """Decorator: make `name` runnable by workers."""

    def decorate(handler: Handler) -> Handler:
        if name in HANDLERS:
            raise ValueError(f"handler {name!r} is already registered")
        HANDLERS[name] = handler
        return handler

    return decorate


def handler_for(name: str) -> Handler:
    try:
        return HANDLERS[name]
    except KeyError:
        raise UnknownHandlerError(f"no worker handler named {name!r}") from None


class SpecWork:
    """A work function plus the `handler` and JSON `payload` that rebuild it in a worker."""

    def __init__(self, handler: str, payload: dict[str, Any], run: Callable[[JobContext], Any]) -> None:
        try:
            json.dumps(payload)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"the payload of a {handler!r} job must be JSON-safe: {exc}") from None
        self.handler = handler
        self.payload = payload
        self._run = run

    def __call__(self, ctx: JobContext) -> Any:
        return self._run(ctx)
