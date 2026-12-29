"""Usage counters per API key (SPL-227): requests, bytes uploaded and render minutes, and the report of them.

`UsageStore` is the storage seam (`InMemoryUsageStore` here, `postgres_limits.PostgresUsageStore` in hosted mode). The
request path never writes to it directly: `UsageMeter` adds to a small in-memory buffer and flushes it every few seconds
and on shutdown, so counting a request costs no database round trip. What is counted, and where:

- requests: every admitted request of a key, over HTTP and `/mcp` (`Governor.admit`);
- bytes uploaded: the size of a resumable upload when it is joined (`MeteredS3MediaStore.multipart_complete`), once per
  upload, however often the client calls complete again;
- render seconds: the output duration of a finished render, credited to the key that queued it (`LimitedJobs` remembers
  the key per render job, the job-event listener in `hosted_app.py` settles it when the job is `done`).

`usage_report` is the one JSON every door returns: `GET /api/v1/usage`, the MCP `get_usage` tool and
`split-video keys usage`. Counters are per UTC day, so a report can cover any number of days.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable

from split_video.identity_service import IdentityError, IdentityService
from split_video.jobs import RENDER, JobQueue, JobStateChanged

log = logging.getLogger(__name__)

FLUSH_SECONDS = 10.0
MAX_DAYS = 366
DEFAULT_DAYS = 30


@dataclass(frozen=True)
class Counts:
    requests: int = 0
    bytes_uploaded: int = 0
    render_seconds: float = 0.0

    def __add__(self, other: Counts) -> Counts:
        return Counts(
            self.requests + other.requests,
            self.bytes_uploaded + other.bytes_uploaded,
            self.render_seconds + other.render_seconds,
        )


@dataclass(frozen=True)
class Delta:
    key_id: str
    account_id: str
    day: str  # UTC date, YYYY-MM-DD
    counts: Counts


@runtime_checkable
class UsageStore(Protocol):
    def add(self, deltas: list[Delta]) -> None:
        """Add the counts to each (key, day) row, creating it."""
        ...

    def add_once(self, event: str, delta: Delta) -> bool:
        """Like `add` for one delta, but only the first time `event` is seen; returns whether it was added."""
        ...

    def remember_job(self, job_id: str, key_id: str, account_id: str) -> None: ...

    def take_job(self, job_id: str) -> tuple[str, str] | None:
        """The (key id, account id) remembered for the job, forgotten as it is returned (so it is settled once)."""
        ...

    def totals(self, account_id: str, since_day: str) -> dict[str, Counts]:
        """Each of the account's keys' counts from `since_day` (inclusive) to now."""
        ...


class InMemoryUsageStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rows: dict[tuple[str, str], tuple[str, Counts]] = {}  # (key, day) -> (account, counts)
        self._events: set[str] = set()
        self._jobs: dict[str, tuple[str, str]] = {}

    def add(self, deltas: list[Delta]) -> None:
        with self._lock:
            for d in deltas:
                _, have = self._rows.get((d.key_id, d.day), (d.account_id, Counts()))
                self._rows[(d.key_id, d.day)] = (d.account_id, have + d.counts)

    def add_once(self, event: str, delta: Delta) -> bool:
        with self._lock:
            if event in self._events:
                return False
            self._events.add(event)
        self.add([delta])
        return True

    def remember_job(self, job_id: str, key_id: str, account_id: str) -> None:
        with self._lock:
            self._jobs[job_id] = (key_id, account_id)

    def take_job(self, job_id: str) -> tuple[str, str] | None:
        with self._lock:
            return self._jobs.pop(job_id, None)

    def totals(self, account_id: str, since_day: str) -> dict[str, Counts]:
        out: dict[str, Counts] = {}
        with self._lock:
            for (key_id, day), (account, counts) in self._rows.items():
                if account == account_id and day >= since_day:
                    out[key_id] = out.get(key_id, Counts()) + counts
        return out


def day_of(moment: float) -> str:
    return datetime.fromtimestamp(moment, UTC).strftime("%Y-%m-%d")


class UsageMeter:
    """Buffers increments and writes them to the store every `FLUSH_SECONDS` (on the next increment after that), when a
    report is asked for, and on `flush()` (shutdown)."""

    def __init__(
        self,
        store: UsageStore,
        clock: Callable[[], float] = time.time,
        flush_seconds: float = FLUSH_SECONDS,
    ) -> None:
        self.store = store
        self._clock = clock
        self._flush_seconds = flush_seconds
        self._lock = threading.Lock()
        self._pending: dict[tuple[str, str, str], Counts] = {}
        self._last_flush = clock()

    def add(self, key_id: str, account_id: str, **counts: float) -> None:
        now = self._clock()
        key = (key_id, account_id, day_of(now))
        with self._lock:
            self._pending[key] = self._pending.get(key, Counts()) + Counts(**counts)  # type: ignore[arg-type]
            due = now - self._last_flush >= self._flush_seconds
        if due:
            self.flush()

    def flush(self) -> None:
        with self._lock:
            pending, self._pending = self._pending, {}
            self._last_flush = self._clock()
        if pending:
            try:
                self.store.add([Delta(k, a, d, c) for (k, a, d), c in pending.items()])
            except Exception:
                with self._lock:  # keep the counts for the next flush rather than lose them
                    for (k, a, d), c in pending.items():
                        self._pending[(k, a, d)] = self._pending.get((k, a, d), Counts()) + c
                raise

    def remember_job(self, job_id: str, key_id: str, account_id: str) -> None:
        self.store.remember_job(job_id, key_id, account_id)

    def job_finished(self, job_id: str, seconds: float) -> None:
        """A render that `remember_job` knew has finished with an output `seconds` long: credit its key."""
        found = self.store.take_job(job_id)
        if found is not None and seconds > 0:
            self.add(found[0], found[1], render_seconds=seconds)

    def upload_completed(self, upload: str, key_id: str, account_id: str, size: int) -> None:
        """Count an upload's bytes once (`upload` is its id: completing it twice counts it once)."""
        self.flush()
        self.store.add_once(
            f"upload:{upload}", Delta(key_id, account_id, day_of(self._clock()), Counts(bytes_uploaded=size))
        )

    def totals(self, account_id: str, since_day: str) -> dict[str, Counts]:
        self.flush()
        return self.store.totals(account_id, since_day)


def usage_report(
    service: IdentityService,
    meter: UsageMeter,
    account_id: str,
    days: int = DEFAULT_DAYS,
    key_id: str | None = None,
    now: float | None = None,
    storage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The account's usage per API key over the last `days` UTC days (today included), as one JSON object. `storage` is
    the account's stored bytes against its quota (`quota.StorageQuota.report`), when the caller can measure it."""
    if not 1 <= days <= MAX_DAYS:
        raise ValueError(f"days must be between 1 and {MAX_DAYS}")
    moment = time.time() if now is None else now
    since = day_of(moment - (days - 1) * 86400) if days > 1 else day_of(moment)
    account = service.account(account_id)
    if account is None:
        raise IdentityError("unknown account", "auth.key_not_found")
    keys = service.list_keys(account)
    if key_id is not None:
        keys = [k for k in keys if k.id == key_id]
        if not keys:
            raise IdentityError("unknown key", "auth.key_not_found")
    counts = meter.totals(account_id, since)
    rows = []
    for k in sorted(keys, key=lambda k: k.created_at):
        c = counts.get(k.id, Counts())
        rows.append(
            {
                "key_id": k.id,
                "name": k.name,
                "prefix": k.prefix,
                "scopes": list(k.scopes),
                "revoked": k.revoked_at is not None,
                "expired": moment >= k.expires_at,
                "last_used_at": k.last_used_at,
                **_numbers(c),
            }
        )
    total = Counts()
    for c in (counts.get(k.id, Counts()) for k in keys):
        total = total + c
    return {
        "account": account_id,
        "days": days,
        "since": since,
        "keys": rows,
        "totals": _numbers(total),
        "storage": storage,
    }


def _numbers(c: Counts) -> dict[str, Any]:
    return {
        "requests": c.requests,
        "bytes_uploaded": c.bytes_uploaded,
        "render_seconds": round(c.render_seconds, 3),
        "render_minutes": round(c.render_seconds / 60, 3),
    }


def settle_renders(jobs: JobQueue, meter: UsageMeter) -> Callable[[], None]:
    """Credit each finished render's minutes to the key that queued it. Listens to the queue's events (in hosted mode
    these include jobs that workers in other processes finish) and settles on a thread of its own, because a listener
    runs while the queue is locked and must be quick. Returns the function that stops it."""
    pending: queue.SimpleQueue[tuple[str, float] | None] = queue.SimpleQueue()

    def listener(event: Any) -> None:
        job = getattr(event, "job", None)
        if isinstance(event, JobStateChanged) and job.kind == RENDER and job.state == "done":
            duration = job.result.get("duration") if isinstance(job.result, dict) else None
            pending.put((job.id, float(duration) if isinstance(duration, int | float) else 0.0))

    def settle() -> None:
        while (item := pending.get()) is not None:
            try:
                meter.job_finished(*item)
            except Exception:
                log.exception("could not count the render minutes of job %s", item[0])

    thread = threading.Thread(target=settle, name="usage-settle", daemon=True)
    thread.start()
    unsubscribe = jobs.subscribe(listener)

    def stop() -> None:
        unsubscribe()
        pending.put(None)
        thread.join(10)

    return stop
