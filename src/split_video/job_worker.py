"""The worker that runs jobs from the durable queue (`split-video worker`; docs/hosted/workers.md).

`JobWorker` claims jobs from `JobClaims`, builds the work for each from its handler name and payload
(`job_specs.py`), and runs it on a thread with a `WorkerContext`, which is the `JobContext` of another process:

* `progress` and `set_result` are kept in memory and written by the heartbeat thread, so a busy ffmpeg never waits on
  the database. The same heartbeat renews the lease and reads the cancel flag; a cancel (or a lost lease, or the time
  limit) runs the callbacks the work registered with `on_cancel`, which is how a running ffmpeg is terminated.
* A job that overruns its kind's time limit is stopped the same way and fails with `JobTimeoutError`.
* A failure the work calls retryable (`RetryableJobError`) is requeued with backoff until `max_attempts`; anything
  else fails the job. A worker that stops cleanly (SIGTERM) gives its running jobs back to the queue unharmed.

One worker process is one container: it runs `concurrency` jobs at once (1 by default), and the container's CPU and
memory limits are what bound them (docs/hosted/capacity-model.md).
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from split_video.error_catalogue import describe
from split_video.job_specs import RetryableJobError, WorkerEnv, handler_for
from split_video.jobs import (
    ANALYSIS,
    DESCRIBE,
    OCR,
    PROXY,
    RENDER,
    SCENE_ANALYSIS,
    TRANSCRIPTION,
    JobCancelledError,
    JobError,
    _call_quietly,
    _json_safe,
)
from split_video.postgres_jobs import ClaimedJob, JobClaims

log = logging.getLogger(__name__)

# Hard limits on one attempt, from the capacity model: renders 2 h, proxies 1 h, transcription 3 h (3x real time of a
# 1 h recording on `small.en`; `base.en` needs 3 min per hour, the longest accepted upload is 6 h). Analysis, scenes and
# the rest get the default 1 h; on-screen text reads frames at 1 to 2 s each, so 2 h; descriptions are at most `max_frames` captions of a few seconds each, so 2 h too.
DEFAULT_TIMEOUTS: dict[str, float] = {
    RENDER: 7200.0,
    PROXY: 3600.0,
    TRANSCRIPTION: 10800.0,
    ANALYSIS: 3600.0,
    SCENE_ANALYSIS: 3600.0,
    OCR: 7200.0,
    DESCRIBE: 7200.0,
}
DEFAULT_TIMEOUT = 3600.0


class JobTimeoutError(JobError):
    """The job ran past its kind's time limit and was stopped."""


class WorkerStoppedError(JobError):
    """Internal: the worker is shutting down, so the job goes back to the queue."""


@dataclass
class WorkerConfig:
    kinds: tuple[str, ...] | None = None  # None: every kind
    concurrency: int = 1
    kind_limits: dict[str, int] = field(default_factory=dict)  # global caps per kind, e.g. {"render": 2}
    tenant_kind_limits: dict[str, int] = field(default_factory=dict)  # per-user caps per kind: {"render": 1}
    timeouts: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_TIMEOUTS))
    poll_interval: float = 1.0  # seconds between looks at the queue while idle
    heartbeat_interval: float = 1.0  # also the longest a cancel takes to reach the work
    lease_seconds: float = 30.0

    def timeout_for(self, kind: str) -> float:
        return self.timeouts.get(kind, DEFAULT_TIMEOUT)


class WorkerContext:
    """What the work sees: the same surface as `JobContext`, backed by the heartbeat instead of a lock."""

    def __init__(self, job_id: str, total: float = 0) -> None:
        self.job_id = job_id
        self._lock = threading.Lock()
        self._completed = 0.0
        self._total = float(total)
        self._message: str | None = None
        self._result: Any = None
        self._dirty = True
        self._stopped = threading.Event()  # cancelled, timed out, lease lost or worker stopping
        self.reason: str | None = None  # why: "cancelled" | "timeout" | "lost" | "shutdown"
        self._callbacks: list[Callable[[], None]] = []

    @property
    def cancelled(self) -> bool:
        return self.is_cancelled()

    def is_cancelled(self) -> bool:
        return self._stopped.is_set()

    def raise_if_cancelled(self) -> None:
        if self._stopped.is_set():
            raise JobCancelledError("job cancelled")

    def progress(self, completed: float, total: float | None = None, message: str | None = None) -> None:
        with self._lock:
            self._completed = completed
            if total is not None:
                self._total = total
            if message is not None:
                self._message = message
            self._dirty = True

    def set_result(self, summary: Any) -> None:
        with self._lock:
            self._result = _json_safe(summary)
            self._dirty = True

    def on_cancel(self, callback: Callable[[], None]) -> Callable[[], None]:
        with self._lock:
            already = self._stopped.is_set()
            if not already:
                self._callbacks.append(callback)
        if already:
            _call_quietly(callback)

        def remove() -> None:
            with self._lock:
                if callback in self._callbacks:
                    self._callbacks.remove(callback)

        return remove

    def stop(self, reason: str) -> None:
        """Flag the job as stopped and run the cancel callbacks (once)."""
        with self._lock:
            if self._stopped.is_set():
                return
            self.reason = reason
            self._stopped.set()
            callbacks, self._callbacks = self._callbacks, []
        for callback in callbacks:
            _call_quietly(callback)

    def snapshot(self) -> tuple[float, float, str | None, Any, bool]:
        """`(completed, total, message, result, dirty)`, clearing the dirty flag."""
        with self._lock:
            dirty, self._dirty = self._dirty, False
            return self._completed, self._total, self._message, self._result, dirty


class JobWorker:
    """Claims and runs jobs until `stop` is set. `env_for(tenant)` supplies that tenant's stores."""

    def __init__(
        self,
        claims: JobClaims,
        env_for: Callable[[str], WorkerEnv],
        config: WorkerConfig | None = None,
    ) -> None:
        self._claims = claims
        self._env_for = env_for
        self._config = config or WorkerConfig()
        self._threads: set[threading.Thread] = set()
        self._contexts: dict[str, WorkerContext] = {}
        self._lock = threading.Lock()

    def run(self, stop: threading.Event) -> None:
        """Run jobs until `stop` is set, then hand unfinished ones back to the queue and return."""
        cfg = self._config
        while not stop.is_set():
            if self._running() < cfg.concurrency:
                try:
                    job = self._claims.claim(cfg.kinds, cfg.kind_limits, cfg.tenant_kind_limits)
                except Exception:
                    log.exception("could not claim a job; will retry")
                    job = None
                if job is not None:
                    self._start(job)
                    continue
            stop.wait(cfg.poll_interval)
        with self._lock:
            contexts = list(self._contexts.values())
            threads = list(self._threads)
        for ctx in contexts:
            ctx.stop("shutdown")
        for thread in threads:
            thread.join(30)

    def run_once(self) -> bool:
        """Claim one job and run it to its outcome on this thread. False if nothing was runnable. For tests."""
        job = self._claims.claim(self._config.kinds, self._config.kind_limits, self._config.tenant_kind_limits)
        if job is None:
            return False
        self._execute(job)
        return True

    def _running(self) -> int:
        with self._lock:
            self._threads = {t for t in self._threads if t.is_alive()}
            return len(self._threads)

    def _start(self, job: ClaimedJob) -> None:
        thread = threading.Thread(target=self._execute, args=(job,), name=f"job-{job.id[:8]}", daemon=True)
        with self._lock:
            self._threads.add(thread)
        thread.start()

    # --- one attempt ---------------------------------------------------------------

    def _execute(self, job: ClaimedJob) -> None:
        ctx = WorkerContext(job.id, job.info.total)
        with self._lock:
            self._contexts[job.id] = ctx
        done = threading.Event()
        heart = threading.Thread(target=self._heartbeat, args=(job, ctx, done), name=f"beat-{job.id[:8]}", daemon=True)
        heart.start()
        outcome: dict[str, Any] = {"state": "done"}
        try:
            work = handler_for(job.handler)(self._env_for(job.tenant), job.payload)
            outcome["value"] = work(ctx)
        except JobCancelledError:
            outcome["state"] = "cancelled"
        except Exception as exc:
            log.info("job %s (%s) attempt %d failed", job.id, job.kind, job.attempts, exc_info=True)
            outcome = {"state": "error", "exc": exc}
        finally:
            done.set()
            heart.join(5)
            with self._lock:
                self._contexts.pop(job.id, None)
        try:
            self._record(job, ctx, outcome)
        except Exception:
            log.exception(
                "could not record the outcome of job %s; its lease will run out and it will be retried", job.id
            )

    def _heartbeat(self, job: ClaimedJob, ctx: WorkerContext, done: threading.Event) -> None:
        deadline = time.monotonic() + self._config.timeout_for(job.kind)
        while not done.wait(self._config.heartbeat_interval):
            if time.monotonic() >= deadline:
                ctx.stop("timeout")
            completed, total, message, result, dirty = ctx.snapshot()
            try:
                cancel = self._claims.heartbeat(
                    job.id, completed=completed, total=total, message=message, result=result, notify=dirty
                )
            except Exception:
                log.warning("heartbeat of job %s failed", job.id, exc_info=True)
                continue
            if cancel is None:
                ctx.stop("lost")
            elif cancel:
                ctx.stop("cancelled")

    def _record(self, job: ClaimedJob, ctx: WorkerContext, outcome: dict[str, Any]) -> None:
        completed, total, message, _result, _ = ctx.snapshot()
        claims = self._claims
        state, exc = outcome["state"], outcome.get("exc")
        if ctx.reason == "lost":
            return  # another worker owns it now (or it was cancelled); writing would only fail
        if state != "done":  # work that finished anyway keeps its result, as in the in-process queue
            if ctx.reason == "shutdown":
                claims.requeue(job.id, "worker stopped; will run again", delay=0, count_attempt=False)
                return
            if ctx.reason == "timeout":
                limit = self._config.timeout_for(job.kind)
                exc, state = JobTimeoutError(f"the job ran longer than its {limit:g} s limit and was stopped"), "error"
            elif ctx.reason == "cancelled":
                state = "cancelled"  # stopping it (e.g. killing ffmpeg) is what made it fail
        if state == "done":
            summary = _json_safe(outcome.get("value"))
            claims.finish(job.id, "done", completed=completed, total=total, message=message, result=summary)
        elif state == "cancelled":
            claims.finish(job.id, "cancelled", completed=completed, total=total, message=message)
        elif isinstance(exc, RetryableJobError) and job.attempts < job.max_attempts:
            delay = claims.retry_delay(job.attempts)
            claims.requeue(job.id, f"attempt {job.attempts} failed: {exc}; retrying in {delay:g} s", delay=delay)
        else:
            error = str(exc) or type(exc).__name__
            info = describe(exc)
            claims.finish(
                job.id,
                "error",
                completed=completed,
                total=total,
                message=message,
                error=error,
                error_code=type(exc).__name__,
                error_info={"code": info.code, "message": error, "fix": info.fix},
            )
