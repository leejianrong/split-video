"""The durable job queue on Postgres (hosted mode; docs/hosted/workers.md).

`PostgresJobQueue` is the `JobQueue` of a hosted API process: it stores jobs as rows in `sv_jobs`, scoped to one
`tenant` like `PostgresProjectStore`, and never runs them. `JobClaims` is the other half, used by worker processes
(`job_worker.py`): it claims queued jobs across all tenants, keeps a lease alive, and records the outcome.

* Claiming is `SELECT ... FOR UPDATE SKIP LOCKED` under a short advisory lock, so two workers never take the same
  job and the per-kind concurrency caps hold across processes.
* A running job holds a lease that its worker renews every heartbeat. A lease that runs out (the worker died) sends
  the job back to `queued` with exponential backoff, up to `max_attempts`, then it fails. A failure the work itself
  reports as retryable (`RetryableJobError`) takes the same path; any other exception fails the job at once.
* Cancel is a flag on the row. A queued job is cancelled in the same statement; a running job's worker sees the flag
  at its next heartbeat and stops the work (killing ffmpeg), the way `JobContext.on_cancel` does in process.
* Every change ends with `NOTIFY sv_jobs, '<job id>'`. `subscribe` LISTENs, re-reads the row of each notified id and
  turns the difference to what it last saw into the same `JobSubmitted` / `JobProgress` / `JobStateChanged` events the
  in-process queue emits, so the SSE stream (`editor/events.py`) works unchanged whichever process ran the job.
  A periodic re-read of recently updated rows covers a missed notification or a reconnect.

Times are epoch seconds from the database clock (`clock_timestamp()`), so workers on different machines agree.
psycopg is the optional `hosted` extra and is imported when a queue is built, not when this module is.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any

from split_video.error_catalogue import describe
from split_video.job_specs import SpecWork
from split_video.jobs import (
    FINISHED_STATES,
    JobCancelledError,
    JobError,
    JobEvent,
    JobFailedError,
    JobInfo,
    JobListener,
    JobNotFinishedError,
    JobProgress,
    JobState,
    JobStateChanged,
    JobSubmitted,
    UnknownJobError,
    _call_quietly,
)
from split_video.postgres_store import _require_psycopg

log = logging.getLogger(__name__)

CHANNEL = "sv_jobs"
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_LEASE_SECONDS = 30.0
RETRY_BASE_SECONDS = 5.0
RETRY_CAP_SECONDS = 300.0
_NOW = "extract(epoch from clock_timestamp())"
_CLAIM_LOCK = "SELECT pg_advisory_xact_lock(hashtextextended('split-video-job-claim', 0))"


def backoff_seconds(attempts: int, base: float = RETRY_BASE_SECONDS, cap: float = RETRY_CAP_SECONDS) -> float:
    """How long to wait before attempt number `attempts + 1`: base, 2 x base, 4 x base ... up to `cap`."""
    return min(cap, base * 2 ** max(0, attempts - 1))


def _rows(conn: Any, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
    from psycopg.rows import dict_row

    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(sql, params)
        return cur.fetchall() if cur.description else []


def _json(value: Any) -> Any:
    from psycopg.types.json import Jsonb

    return None if value is None else Jsonb(value)


def info_of(row: dict[str, Any]) -> JobInfo:
    return JobInfo(
        id=row["id"],
        kind=row["kind"],
        state=row["state"],
        label=row["label"],
        completed=row["completed"],
        total=row["total"],
        message=row["message"],
        result=row["result"],
        error=row["error"],
        created_at=row["created_at"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        cancel_requested=row["cancel_requested"],
        owner=row["owner"],
        error_code=row["error_code"],
        error_info=row["error_info"],
        group=row["group_id"],
    )


def _as_submitted(info: JobInfo) -> JobInfo:
    return replace(
        info,
        state="queued",
        completed=0,
        message=None,
        result=None,
        error=None,
        error_code=None,
        error_info=None,
        started_at=None,
        finished_at=None,
        cancel_requested=False,
    )


def _notify(conn: Any, job_id: str) -> None:
    conn.execute("SELECT pg_notify(%s, %s)", (CHANNEL, job_id))


class PostgresJobQueue:
    """The `JobQueue` of one tenant, over `sv_jobs`. `submit` takes `SpecWork` (see `job_specs.py`), not a closure.

    `tenant=None` is the hosted API process's view: it sees every tenant's rows (the routes and the event bus show a
    caller only the jobs whose `owner` they are, `identity.can_see_job`), and a job it submits is filed under its
    `owner` as the tenant, so the worker builds that owner's stores. A job with no owner is refused in that mode."""

    durable = True  # the work runs in worker processes (`jobs.jobs_are_durable`)

    def __init__(
        self,
        pool: Any,
        tenant: str | None = "",
        *,
        kind_limits: dict[str, int] | None = None,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        poll_interval: float = 0.2,
    ) -> None:
        _require_psycopg()
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        self._pool = pool
        self._tenant = tenant
        # "this tenant's rows", or every row for the all-tenants view: `WHERE {scope_sql}` with `scope_param`.
        self._scope_sql = "tenant = %s" if tenant is not None else "%s"
        self._scope_param: Any = tenant if tenant is not None else True
        self._kind_limits = dict(kind_limits or {})
        self._max_attempts = max_attempts
        self._poll_interval = poll_interval
        self._lock = threading.Lock()
        self._listeners: list[JobListener] = []
        self._listen_thread: threading.Thread | None = None
        self._stop = threading.Event()

    # --- submitting -----------------------------------------------------------------

    def _insert(
        self,
        kind: str,
        handler: str,
        payload: dict[str, Any],
        *,
        state: str,
        label: str | None,
        total: int,
        owner: str | None,
        group: str | None,
        **extra: Any,
    ) -> str:
        job_id = uuid.uuid4().hex
        tenant = self._tenant if self._tenant is not None else owner
        if tenant is None:
            raise JobError("a job needs an owner when the queue serves every tenant")
        columns = {
            "id": job_id,
            "tenant": tenant,
            "kind": kind,
            "handler": handler,
            "payload": _json(payload),
            "label": label,
            "owner": owner,
            "group_id": group,
            "state": state,
            "total": total,
            "max_attempts": self._max_attempts,
            **extra,
        }
        names = ", ".join(columns)
        marks = ", ".join(["%s"] * len(columns))
        with self._pool.connection() as conn:
            conn.execute(
                f"INSERT INTO sv_jobs ({names}, created_at, updated_at) VALUES ({marks}, {_NOW}, {_NOW})",  # type: ignore[arg-type]
                list(columns.values()),
            )
            _notify(conn, job_id)
        return job_id

    def submit(
        self,
        kind: str,
        work: Any,
        *,
        label: str | None = None,
        total: int = 0,
        owner: str | None = None,
        group: str | None = None,
    ) -> str:
        if not isinstance(work, SpecWork):
            raise JobError(
                "the durable queue stores a handler name and a JSON payload, not a function: build the work with "
                "job_specs.SpecWork"
            )
        return self._insert(
            kind, work.handler, work.payload, state="queued", label=label, total=total, owner=owner, group=group
        )

    def record_done(
        self, kind: str, *, result: Any = None, label: str | None = None, total: int = 0, owner: str | None = None
    ) -> str:
        return self._insert(
            kind,
            "",
            {},
            state="done",
            label=label,
            total=total,
            owner=owner,
            group=None,
            result=_json(result),
            completed=total,
            started_at=time.time(),
            finished_at=time.time(),
        )

    def record_failed(
        self,
        kind: str,
        *,
        error: str,
        error_code: str | None = None,
        error_info: dict[str, str] | None = None,
        label: str | None = None,
        total: int = 0,
        owner: str | None = None,
        group: str | None = None,
    ) -> str:
        return self._insert(
            kind,
            "",
            {},
            state="error",
            label=label,
            total=total,
            owner=owner,
            group=group,
            error=error,
            error_code=error_code,
            error_info=_json(error_info),
            finished_at=time.time(),
        )

    def concurrency(self, kind: str) -> int:
        """At most this many jobs of `kind` run at once across all workers (the workers enforce it when claiming)."""
        return self._kind_limits.get(kind, 1_000_000)

    # --- asking ---------------------------------------------------------------------

    def _fetch(self, conn: Any, job_id: str) -> JobInfo:
        rows = _rows(
            conn,
            f"SELECT * FROM sv_jobs WHERE id = %s AND {self._scope_sql}",  # type: ignore[arg-type]
            (job_id, self._scope_param),
        )
        if not rows:
            raise UnknownJobError(f"unknown job id {job_id!r}")
        return info_of(rows[0])

    def status(self, job_id: str) -> JobInfo:
        with self._pool.connection() as conn:
            return self._fetch(conn, job_id)

    def list(self, *, kind: str | None = None, state: str | None = None, group: str | None = None) -> list[JobInfo]:
        where, params = [self._scope_sql], [self._scope_param]
        for column, value in (("kind", kind), ("state", state), ("group_id", group)):
            if value is not None:
                where.append(f"{column} = %s")
                params.append(value)
        with self._pool.connection() as conn:
            rows = _rows(
                conn,
                f"SELECT * FROM sv_jobs WHERE {' AND '.join(where)} ORDER BY created_at DESC LIMIT 1000",  # type: ignore[arg-type]
                params,
            )
        return [info_of(r) for r in rows]

    def result(self, job_id: str) -> Any:
        with self._pool.connection() as conn:
            info = self._fetch(conn, job_id)
        if info.state == "done":
            return info.result
        if info.state == "error":
            raise JobFailedError(info.error or "job failed")
        if info.state == "cancelled":
            raise JobCancelledError("job cancelled")
        raise JobNotFinishedError(f"job {job_id} is still {info.state}")

    def wait(self, job_id: str, timeout: float | None = None) -> JobInfo:
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            info = self.status(job_id)
            if info.finished or (deadline is not None and time.monotonic() >= deadline):
                return info
            time.sleep(self._poll_interval)

    # --- cancelling -----------------------------------------------------------------

    def cancel(self, job_id: str) -> JobInfo:
        with self._pool.connection() as conn:
            self._fetch(conn, job_id)  # unknown (or another tenant's) id
            changed = _rows(
                conn,
                f"UPDATE sv_jobs SET state = 'cancelled', cancel_requested = true, finished_at = {_NOW}, "
                f"updated_at = {_NOW}, lease_until = NULL WHERE id = %s AND {self._scope_sql} AND state = 'queued' "
                "RETURNING id",
                (job_id, self._scope_param),
            ) or _rows(
                conn,
                f"UPDATE sv_jobs SET cancel_requested = true, updated_at = {_NOW} WHERE id = %s AND {self._scope_sql} "
                "AND state = 'running' AND NOT cancel_requested RETURNING id",
                (job_id, self._scope_param),
            )
            if changed:
                _notify(conn, job_id)
            return self._fetch(conn, job_id)

    def shutdown(self) -> None:
        """Stop the event listener. Jobs belong to the database and keep running on their workers."""
        self._stop.set()
        thread = self._listen_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(5)

    # --- events ---------------------------------------------------------------------

    def subscribe(self, listener: JobListener) -> Callable[[], None]:
        with self._lock:
            self._listeners.append(listener)
            if self._listen_thread is None or not self._listen_thread.is_alive():
                self._stop.clear()
                self._listen_thread = threading.Thread(target=self._listen, name="job-events", daemon=True)
                self._listen_thread.start()

        def unsubscribe() -> None:
            with self._lock:
                if listener in self._listeners:
                    self._listeners.remove(listener)
                if not self._listeners:
                    self._stop.set()

        return unsubscribe

    def _emit(self, event: JobEvent) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for listener in listeners:
            _call_quietly(listener, event)

    def _listen(self) -> None:
        """Turn notifications (and a slow re-read of recent rows) into job events until nobody listens."""
        known: OrderedDict[str, JobInfo] = OrderedDict()
        primed = False
        since = 0.0
        while not self._stop.is_set():
            conn = None
            try:
                conn = self._pool.getconn()
                conn.autocommit = True
                conn.execute(f"LISTEN {CHANNEL}")
                if not primed:  # after LISTEN, so a job changed meanwhile is a notification, not a gap
                    for row in _rows(
                        conn,
                        f"SELECT * FROM sv_jobs WHERE {self._scope_sql} AND state IN ('queued', 'running')",  # type: ignore[arg-type]
                        (self._scope_param,),
                    ):
                        known[row["id"]] = info_of(row)
                    since = time.time()
                    primed = True
                last_poll = time.monotonic()
                while not self._stop.is_set():
                    ids = {n.payload for n in conn.notifies(timeout=0.2)}
                    if time.monotonic() - last_poll >= 3.0:
                        last_poll = time.monotonic()
                        recent = _rows(
                            conn,
                            f"SELECT id FROM sv_jobs WHERE {self._scope_sql} AND updated_at >= %s",  # type: ignore[arg-type]
                            (self._scope_param, since - 2.0),
                        )
                        ids |= {r["id"] for r in recent}
                        since = time.time()
                    for job_id in ids:
                        rows = _rows(
                            conn,
                            f"SELECT * FROM sv_jobs WHERE id = %s AND {self._scope_sql}",  # type: ignore[arg-type]
                            (job_id, self._scope_param),
                        )
                        if rows:
                            self._dispatch(known, info_of(rows[0]))
            except Exception:
                if not self._stop.is_set():
                    log.warning("job event listener lost its connection; retrying", exc_info=True)
                    self._stop.wait(1.0)
            finally:
                if conn is not None:
                    if not conn.closed:
                        conn.autocommit = False
                    self._pool.putconn(conn)

    def _dispatch(self, known: OrderedDict[str, JobInfo], info: JobInfo) -> None:
        before = known.get(info.id)
        known[info.id] = info
        known.move_to_end(info.id)
        while len(known) > 2000:
            known.popitem(last=False)
        if before is None:
            # A fast worker can claim a job before this listener reads its row; a job is still announced as queued first.
            self._emit(JobSubmitted(_as_submitted(info)))
            if info.state != "queued":
                self._emit(JobStateChanged(info, "queued"))
        elif before.state != info.state:
            self._emit(JobStateChanged(info, before.state))
        elif before != info:
            self._emit(JobProgress(info))


@dataclass(frozen=True)
class ClaimedJob:
    """A job a worker has taken: what to run, for whom, and which attempt this is."""

    id: str
    tenant: str
    kind: str
    handler: str
    payload: dict[str, Any]
    attempts: int
    max_attempts: int
    info: JobInfo


class JobClaims:
    """The worker side of the queue: claim, heartbeat, finish, retry, release. Not tenant-scoped."""

    def __init__(
        self,
        pool: Any,
        worker_id: str,
        *,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
        retry_base: float = RETRY_BASE_SECONDS,
        retry_cap: float = RETRY_CAP_SECONDS,
    ) -> None:
        _require_psycopg()
        self._pool = pool
        self.worker_id = worker_id
        self._lease = lease_seconds
        self._retry_base = retry_base
        self._retry_cap = retry_cap

    def reap(self, conn: Any) -> int:
        """Handle running jobs whose lease ran out: cancelled if a cancel was pending, failed once out of attempts,
        else back to `queued` after a backoff."""
        count = 0
        rows = _rows(
            conn,
            f"SELECT * FROM sv_jobs WHERE state = 'running' AND lease_until < {_NOW} FOR UPDATE SKIP LOCKED",
        )
        for row in rows:
            if row["cancel_requested"]:
                sql, params = f"state = 'cancelled', finished_at = {_NOW}", []
            elif row["attempts"] >= row["max_attempts"]:
                message = f"the worker running this job stopped responding (attempt {row['attempts']} of {row['max_attempts']})"
                info = describe(JobError(message))
                sql = f"state = 'error', finished_at = {_NOW}, error = %s, error_code = 'WorkerLostError', error_info = %s"
                params = [message, _json({"code": info.code, "message": message, "fix": info.fix})]
            else:
                delay = backoff_seconds(row["attempts"], self._retry_base, self._retry_cap)
                sql, params = (
                    f"state = 'queued', run_after = {_NOW} + %s, message = 'retrying: the worker was lost'",
                    [delay],
                )
            conn.execute(
                f"UPDATE sv_jobs SET {sql}, lease_until = NULL, worker = NULL, updated_at = {_NOW} WHERE id = %s",  # type: ignore[arg-type]
                [*params, row["id"]],
            )
            _notify(conn, row["id"])
            count += 1
        return count

    def claim(
        self,
        kinds: Sequence[str] | None = None,
        kind_limits: dict[str, int] | None = None,
        tenant_kind_limits: dict[str, int] | None = None,
    ) -> ClaimedJob | None:
        """Take the oldest runnable job of one of `kinds` (any if None) whose kind is under its cap (`kind_limits`,
        counted across every worker) and whose tenant is under its own cap for the kind (`tenant_kind_limits`: one
        user's renders cannot fill every slot), or None. A job skipped for its tenant's cap stays queued and a later
        job of another tenant is taken instead. Also reaps expired leases first."""
        with self._pool.connection() as conn:
            conn.execute(_CLAIM_LOCK)
            self.reap(conn)
            rows = _rows(
                conn,
                f"""
                SELECT j.* FROM sv_jobs j
                WHERE j.state = 'queued' AND j.run_after <= {_NOW}
                  AND (%(kinds)s::text[] IS NULL OR j.kind = ANY(%(kinds)s::text[]))
                  AND (SELECT count(*) FROM sv_jobs r WHERE r.state = 'running' AND r.kind = j.kind)
                      < COALESCE((%(limits)s::jsonb ->> j.kind)::int, 1000000)
                  AND (SELECT count(*) FROM sv_jobs r
                       WHERE r.state = 'running' AND r.kind = j.kind AND r.tenant = j.tenant)
                      < COALESCE((%(tenant_limits)s::jsonb ->> j.kind)::int, 1000000)
                ORDER BY j.created_at
                FOR UPDATE OF j SKIP LOCKED
                LIMIT 1
                """,  # type: ignore[arg-type]
                {
                    "kinds": list(kinds) if kinds else None,
                    "limits": json.dumps(kind_limits or {}),
                    "tenant_limits": json.dumps(tenant_kind_limits or {}),
                },
            )
            if not rows:
                return None
            job = rows[0]
            updated = _rows(
                conn,
                f"UPDATE sv_jobs SET state = 'running', attempts = attempts + 1, started_at = {_NOW}, "
                f"lease_until = {_NOW} + %s, worker = %s, message = NULL, updated_at = {_NOW} WHERE id = %s RETURNING *",
                (self._lease, self.worker_id, job["id"]),
            )[0]
            _notify(conn, job["id"])
        return ClaimedJob(
            id=updated["id"],
            tenant=updated["tenant"],
            kind=updated["kind"],
            handler=updated["handler"],
            payload=updated["payload"],
            attempts=updated["attempts"],
            max_attempts=updated["max_attempts"],
            info=info_of(updated),
        )

    def heartbeat(
        self,
        job_id: str,
        *,
        completed: float,
        total: float,
        message: str | None,
        result: Any = None,
        notify: bool = True,
    ) -> bool | None:
        """Renew the lease and publish progress. Returns whether a cancel was requested, or None when this worker no
        longer owns the job (its lease was reaped): the work must stop."""
        with self._pool.connection() as conn:
            rows = _rows(
                conn,
                f"UPDATE sv_jobs SET lease_until = {_NOW} + %s, completed = %s, total = %s, message = %s, "
                f"result = COALESCE(%s, result), updated_at = {_NOW} "
                "WHERE id = %s AND state = 'running' AND worker = %s RETURNING cancel_requested",
                (self._lease, completed, total, message, _json(result), job_id, self.worker_id),
            )
            if rows and notify:
                _notify(conn, job_id)
        return rows[0]["cancel_requested"] if rows else None

    def finish(
        self,
        job_id: str,
        state: JobState,
        *,
        completed: float,
        total: float,
        message: str | None = None,
        result: Any = None,
        error: str | None = None,
        error_code: str | None = None,
        error_info: dict[str, str] | None = None,
    ) -> bool:
        """Record the outcome (done, error or cancelled). False if this worker no longer owns the job."""
        assert state in FINISHED_STATES
        with self._pool.connection() as conn:
            rows = _rows(
                conn,
                f"UPDATE sv_jobs SET state = %s, finished_at = {_NOW}, updated_at = {_NOW}, lease_until = NULL, "
                "completed = %s, total = %s, message = %s, result = COALESCE(%s, result), error = %s, "
                "error_code = %s, error_info = %s WHERE id = %s AND state = 'running' AND worker = %s RETURNING id",
                (
                    state,
                    completed,
                    total,
                    message,
                    _json(result),
                    error,
                    error_code,
                    _json(error_info),
                    job_id,
                    self.worker_id,
                ),
            )
            if rows:
                _notify(conn, job_id)
        return bool(rows)

    def requeue(self, job_id: str, reason: str, *, delay: float, count_attempt: bool = True) -> bool:
        """Put a running job of this worker back in the queue after `delay` seconds. `count_attempt=False` (a worker
        shutting down) gives the attempt back."""
        with self._pool.connection() as conn:
            rows = _rows(
                conn,
                f"UPDATE sv_jobs SET state = 'queued', run_after = {_NOW} + %s, lease_until = NULL, worker = NULL, "
                f"attempts = attempts - %s, message = %s, updated_at = {_NOW} "
                "WHERE id = %s AND state = 'running' AND worker = %s RETURNING id",
                (delay, 0 if count_attempt else 1, reason, job_id, self.worker_id),
            )
            if rows:
                _notify(conn, job_id)
        return bool(rows)

    def retry_delay(self, attempts: int) -> float:
        return backoff_seconds(attempts, self._retry_base, self._retry_cap)
