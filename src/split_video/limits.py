"""Rate limits and job admission for the hosted service (SPL-227, docs/hosted/limits.md).

Three things, all behind small interfaces so the same rules run in tests (in memory) and in hosted mode (Postgres,
`postgres_limits.py`):

- `RateLimiter.hit(bucket, rpm, burst)`: a token bucket. `Governor.admit` charges the caller's key bucket and their user
  bucket for every authenticated request (the HTTP API and `/mcp`), and `Governor.admit_public` charges a per-address
  bucket, with tighter numbers, for the routes that need no credentials (sign-in and the device flow, SPL-222).
- `LimitedJobs`: admission control in front of the job queue. A user may have `renders_queued_per_user` renders waiting
  and the whole service refuses new work above `queued_overall` queued jobs. (How many of a user's renders *run* at once
  is the workers' business: `JobClaims.claim(tenant_kind_limits=...)`.)
- `Governor` also counts usage per key (`usage.py`).

A refusal is a `LimitError`: HTTP answers 429 with `Retry-After` and the catalogue's `code`, MCP returns the same payload
as a tool error. Limits come from the environment with the capacity model's defaults (`Limits.from_env`); a value of 0
turns that limit off.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, fields
from typing import Any, Protocol, runtime_checkable

from split_video.identity import Principal, acting_principal
from split_video.jobs import RENDER, TRANSCRIPTION, JobInfo, JobQueue
from split_video.observability import RATE_LIMITED
from split_video.queue_depth import WORKER_POOLS
from split_video.quota import StorageQuota
from split_video.usage import UsageMeter

ENV_PREFIX = "SPLIT_VIDEO_LIMIT_"
CLIENT_IP_HEADER_ENV = "SPLIT_VIDEO_CLIENT_IP_HEADER"


@dataclass(frozen=True)
class Limits:
    """The numbers. Requests are per minute with a burst (the bucket's size, so a quiet client may send that many at
    once). Env: `SPLIT_VIDEO_LIMIT_` plus the upper-case field name, for example `SPLIT_VIDEO_LIMIT_KEY_RPM=60`."""

    key_rpm: int = 120  # one API key
    key_burst: int = 40
    user_rpm: int = 300  # everything one account does, all keys and the browser together
    user_burst: int = 100
    public_rpm: int = 20  # sign-in and device-flow routes, per client address: nothing there needs more
    public_burst: int = 10
    reports_rpm: int = 1  # abuse reports per account (SPL-233): a refill of one a minute ...
    reports_burst: int = 5  # ... after five at once
    renders_running_per_user: int = 1  # enforced by the workers (`tenant_kind_limits`)
    renders_queued_per_user: int = 5
    queued_overall: int = 20
    queued_transcription: int = 5  # queued transcriptions overall: one runs at a time and each takes minutes (SPL-218)
    queued_analysis: int = 10  # queued analysis jobs (audio, scenes, on-screen text, silence splits, waveforms)

    def queue_limits(self) -> tuple[dict[str, int], int]:
        """`({kind: depth limit}, overall limit)`, for `queue_depth.report`."""
        kinds = [k for ks in WORKER_POOLS.values() for k in ks]
        return {k: self.queue_limit(k) for k in kinds if self.queue_limit(k)}, self.queued_overall

    def queue_limit(self, kind: str) -> int:
        """The most jobs of `kind` that may wait at once, all users together (0: no limit of its own)."""
        if kind == TRANSCRIPTION:
            return self.queued_transcription
        if kind in WORKER_POOLS["analysis"]:
            return self.queued_analysis
        return 0

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Limits:
        import os

        env = os.environ if env is None else env
        values: dict[str, int] = {}
        for field in fields(cls):
            raw = env.get(ENV_PREFIX + field.name.upper(), "").strip()
            if not raw:
                continue
            try:
                number = int(raw)
                if number < 0:
                    raise ValueError
            except ValueError:
                raise ValueError(
                    f"{ENV_PREFIX}{field.name.upper()} must be a whole number of at least 0 (0 turns it off), got {raw!r}"
                ) from None
            values[field.name] = number
        return cls(**values)


@dataclass(frozen=True)
class Decision:
    allowed: bool
    retry_after: float = 0.0  # seconds until a request would be admitted
    limit: int = 0  # requests per minute of the bucket that decided


@runtime_checkable
class RateLimiter(Protocol):
    def hit(self, bucket: str, rpm: int, burst: int) -> Decision:
        """Spend one token of `bucket` (refilled at `rpm` per minute up to `burst`) if there is one."""
        ...


class InMemoryRateLimiter:
    """A token bucket per name, in this process (tests and a single replica). `clock` is injectable."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._buckets: dict[str, tuple[float, float]] = {}  # name -> (tokens, last refill)
        self._since_prune = 0

    def hit(self, bucket: str, rpm: int, burst: int) -> Decision:
        now = self._clock()
        with self._lock:
            tokens, last = self._buckets.get(bucket, (float(burst), now))
            tokens, decision = refill_and_take(tokens, now - last, rpm, burst)
            self._buckets[bucket] = (tokens, now)
            self._since_prune += 1
            if self._since_prune >= 10_000:  # idle buckets are full again, so forgetting them changes nothing
                self._since_prune = 0
                self._buckets = {k: v for k, v in self._buckets.items() if now - v[1] < 3600}
        return decision if decision.allowed else Decision(False, decision.retry_after, rpm)


def refill_and_take(tokens: float, elapsed: float, rpm: int, burst: int) -> tuple[float, Decision]:
    """One bucket step: add `elapsed` seconds of refill, then take a token if one is there. Returns the new level and
    the decision (`retry_after` is how long until a whole token exists)."""
    tokens = min(float(burst), tokens + max(0.0, elapsed) * rpm / 60.0)
    if tokens >= 1.0:
        return tokens - 1.0, Decision(True, 0.0, rpm)
    return tokens, Decision(False, (1.0 - tokens) * 60.0 / rpm, rpm)


class LimitError(Exception):
    """A request or job refused by a limit. `error_code` is the catalogue code, `status` the HTTP answer."""

    def __init__(self, message: str, error_code: str, retry_after: float = 0.0, **details: Any) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.retry_after = retry_after
        self.details = {**details, **({"retry_after": math.ceil(retry_after)} if retry_after else {})}

    def status_for_code(self) -> int:
        """429 for a limit on the caller; 503 when the whole service is full (the caller did nothing wrong)."""
        return 503 if self.error_code in ("queue.full", "capacity.full") else 429

    @property
    def retry_after_header(self) -> str:
        return str(max(1, math.ceil(self.retry_after)))


def rate_limited(scope: str, decision: Decision) -> LimitError:
    RATE_LIMITED.labels(scope).inc()
    return LimitError(
        f"too many requests for this {scope}: at most {decision.limit} a minute",
        "rate.limited",
        decision.retry_after,
        scope=scope,
        limit_per_minute=decision.limit,
    )


class Governor:
    """What the HTTP middleware and the MCP endpoint ask before serving a request, and where usage is recorded."""

    def __init__(
        self,
        limits: Limits,
        limiter: RateLimiter,
        meter: UsageMeter,
        client_ip_header: str | None = None,
        quota: StorageQuota | None = None,
    ) -> None:
        self.quota = quota  # reported with the usage (`usage.usage_report`); enforced by the upload guard
        self.limits = limits
        self.limiter = limiter
        self.meter = meter
        self.client_ip_header = (client_ip_header or "").lower() or None

    @classmethod
    def from_env(cls, env: Mapping[str, str], limiter: RateLimiter, meter: UsageMeter) -> Governor:
        return cls(Limits.from_env(env), limiter, meter, env.get(CLIENT_IP_HEADER_ENV))

    def admit(self, principal: Principal) -> LimitError | None:
        """Charge the caller's buckets for one authenticated request; None if admitted (and counted as usage)."""
        lim = self.limits
        refusals: list[tuple[str, Decision]] = []
        if principal.key_id and lim.key_rpm:
            decision = self.limiter.hit(f"key:{principal.key_id}", lim.key_rpm, max(1, lim.key_burst))
            if not decision.allowed:
                refusals.append(("API key", decision))
        if lim.user_rpm:
            decision = self.limiter.hit(f"user:{principal.id}", lim.user_rpm, max(1, lim.user_burst))
            if not decision.allowed:
                refusals.append(("account", decision))
        if refusals:
            scope, decision = max(refusals, key=lambda r: r[1].retry_after)
            return rate_limited(scope, decision)
        if principal.key_id:
            self.meter.add(principal.key_id, principal.id, requests=1)
        return None

    def admit_public(self, client: str) -> LimitError | None:
        """Charge the per-address bucket of the routes that need no credentials."""
        lim = self.limits
        if not lim.public_rpm:
            return None
        decision = self.limiter.hit(f"public:{client}", lim.public_rpm, max(1, lim.public_burst))
        return None if decision.allowed else rate_limited("address", decision)


def report_limit(limiter: RateLimiter, limits: Limits) -> Callable[[str], None]:
    """The check `ReportService` makes before filing a report: a bucket of its own per account (`reports_rpm`, `reports_burst`),
    so a script cannot flood the operator's queue even within the general request limits."""

    def check(account_id: str) -> None:
        if not limits.reports_rpm:
            return
        decision = limiter.hit(f"report:{account_id}", limits.reports_rpm, max(1, limits.reports_burst))
        if not decision.allowed:
            raise rate_limited("account (reports)", decision)

    return check


class LimitedJobs:
    """`JobQueue` with admission control on `submit`, and the key behind each render remembered so its minutes can be
    counted when it finishes (`Governor.meter`). Everything else is the wrapped queue's."""

    def __init__(self, jobs: JobQueue, limits: Limits, meter: UsageMeter) -> None:
        self._jobs = jobs
        self._limits = limits
        self._meter = meter

    # The rest of `JobQueue` is the wrapped queue's own (spelled out so `isinstance(x, JobQueue)` holds).
    def record_done(self, kind: str, **kwargs: Any) -> str:
        return self._jobs.record_done(kind, **kwargs)

    def record_failed(self, kind: str, **kwargs: Any) -> str:
        return self._jobs.record_failed(kind, **kwargs)

    def concurrency(self, kind: str) -> int:
        return self._jobs.concurrency(kind)

    def status(self, job_id: str) -> JobInfo:
        return self._jobs.status(job_id)

    def cancel(self, job_id: str) -> JobInfo:
        return self._jobs.cancel(job_id)

    def result(self, job_id: str) -> Any:
        return self._jobs.result(job_id)

    def wait(self, job_id: str, timeout: float | None = None) -> JobInfo:
        return self._jobs.wait(job_id, timeout)

    def list(self, **kwargs: Any) -> list[JobInfo]:
        return self._jobs.list(**kwargs)

    def subscribe(self, listener: Callable[..., None]) -> Callable[[], None]:
        return self._jobs.subscribe(listener)

    durable = property(lambda self: getattr(self._jobs, "durable", False))

    def queue_limits(self) -> tuple[dict[str, int], int]:
        """`({kind: depth limit}, overall limit)`, for `queue_depth.report`."""
        return self._limits.queue_limits()

    def _refusal(self, kind: str, owner: str | None) -> LimitError | None:
        lim = self._limits
        queued: list[JobInfo] | None = None
        kind_limit = lim.queue_limit(kind)
        if lim.queued_overall or kind_limit or (kind == RENDER and lim.renders_queued_per_user and owner):
            queued = self._jobs.list(state="queued")
        if kind_limit and queued is not None:
            waiting = sum(1 for i in queued if i.kind == kind)
            if waiting >= kind_limit:
                return LimitError(
                    f"{waiting} {kind} jobs are queued and the service takes no more until some start",
                    "queue.full",
                    60.0,
                    queued=waiting,
                    limit=kind_limit,
                    kind=kind,
                )
        if lim.queued_overall and queued is not None and len(queued) >= lim.queued_overall:
            return LimitError(
                f"the service has {len(queued)} jobs queued and takes no more until some start",
                "queue.full",
                30.0,
                queued=len(queued),
                limit=lim.queued_overall,
            )
        if kind == RENDER and lim.renders_queued_per_user and owner and queued is not None:
            mine = sum(1 for i in queued if i.kind == RENDER and i.owner == owner)
            if mine >= lim.renders_queued_per_user:
                return LimitError(
                    f"you already have {mine} renders waiting (the limit is {lim.renders_queued_per_user})",
                    "queue.user_limit",
                    60.0,
                    queued=mine,
                    limit=lim.renders_queued_per_user,
                )
        return None

    def submit(
        self,
        kind: str,
        work: Callable[..., Any],
        *,
        label: str | None = None,
        total: int = 0,
        owner: str | None = None,
        group: str | None = None,
    ) -> str:
        who = acting_principal()
        owner = owner if owner is not None else (who.id if who else None)
        refusal = self._refusal(kind, owner)
        if refusal is not None:
            if group is None:
                raise refusal
            # One request of a batch: it fails alone ("one job id per request, in order") and the others carry on.
            return self._jobs.record_failed(
                kind,
                error=str(refusal),
                error_code=type(refusal).__name__,
                error_info=_info(refusal),
                label=label,
                total=total,
                owner=owner,
                group=group,
            )
        job_id = self._jobs.submit(kind, work, label=label, total=total, owner=owner, group=group)
        if kind == RENDER and who is not None and who.key_id:
            self._meter.remember_job(job_id, who.key_id, who.id)
        return job_id


def _info(error: LimitError) -> dict[str, str]:
    from split_video.error_catalogue import describe

    described = describe(error)
    return {"code": described.code, "message": str(error), "fix": described.fix}
