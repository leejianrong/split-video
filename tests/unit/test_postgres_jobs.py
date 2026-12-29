"""The durable job queue and its worker, against a real Postgres (SPLIT_VIDEO_TEST_DATABASE_URL; skipped without it).

Each test gets its own tenant and its own job kind, so tests that share a database (xdist, the CI service container)
never claim each other's jobs.
"""

import threading
import time
import uuid
from types import SimpleNamespace

import pytest

pytest.importorskip("psycopg_pool", reason="the hosted extra (psycopg) is not installed")

from split_video.job_specs import HANDLERS, RetryableJobError, SpecWork, WorkerEnv
from split_video.job_worker import JobTimeoutError, JobWorker, WorkerConfig
from split_video.jobs import (
    JobCancelledError,
    JobError,
    JobFailedError,
    JobNotFinishedError,
    JobProgress,
    JobQueue,
    JobStateChanged,
    JobSubmitted,
    UnknownJobError,
)
from split_video.media_store import InMemoryMediaStore
from split_video.postgres_jobs import JobClaims, PostgresJobQueue, backoff_seconds
from split_video.store import InMemoryProjectStore


@pytest.fixture
def world(pg_pool, monkeypatch):
    """A tenant's queue, a unique kind, and helpers to register a handler and build workers for that kind."""
    tenant, kind = f"test-{uuid.uuid4().hex}", f"k{uuid.uuid4().hex[:10]}"
    queue = PostgresJobQueue(pg_pool, tenant, poll_interval=0.02)
    stops = []

    def handler(fn):
        name = f"h-{uuid.uuid4().hex[:8]}"
        monkeypatch.setitem(HANDLERS, name, lambda env, payload: lambda ctx: fn(ctx, payload))
        return name

    def submit(fn, payload=None, *, queue=queue, **kw):
        return queue.submit(kind, SpecWork(handler(fn), payload or {}, lambda ctx: None), **kw)

    def worker(worker_id="w1", **config):
        claims = JobClaims(
            pg_pool, worker_id, lease_seconds=config.pop("lease_seconds", 30), retry_base=0.05, retry_cap=0.2
        )
        cfg = WorkerConfig(kinds=(kind,), heartbeat_interval=0.05, poll_interval=0.02, **config)
        return JobWorker(claims, lambda t: WorkerEnv(t, InMemoryMediaStore(), InMemoryProjectStore()), cfg)

    def run_in_background(w):
        stop = threading.Event()
        thread = threading.Thread(target=w.run, args=(stop,), daemon=True)
        thread.start()
        stops.append((stop, thread))
        return stop

    yield SimpleNamespace(
        queue=queue, tenant=tenant, kind=kind, submit=submit, worker=worker, background=run_in_background, pool=pg_pool
    )
    for stop, thread in stops:
        stop.set()
        thread.join(10)
    queue.shutdown()
    with pg_pool.connection() as conn:
        conn.execute("DELETE FROM sv_jobs WHERE tenant = %s", (tenant,))


def test_it_satisfies_the_job_queue_protocol(world):
    assert isinstance(world.queue, JobQueue)


def test_a_closure_is_refused_because_it_cannot_cross_a_process(world):
    with pytest.raises(JobError, match="SpecWork"):
        world.queue.submit(world.kind, lambda ctx: 1)


def test_a_payload_that_is_not_json_is_refused_up_front():
    with pytest.raises(ValueError, match="JSON-safe"):
        SpecWork("x", {"a": object()}, lambda ctx: None)


def test_submit_run_and_result(world):
    def work(ctx, payload):
        ctx.progress(1, 2, "half")
        ctx.set_result({"partial": True})
        ctx.progress(2, 2, "all")
        return {"sum": payload["a"] + payload["b"]}

    job_id = world.submit(work, {"a": 1, "b": 2}, label="demo", total=2, owner="u1", group="g1")
    queued = world.queue.status(job_id)
    assert (queued.state, queued.label, queued.total, queued.owner, queued.group) == ("queued", "demo", 2, "u1", "g1")
    with pytest.raises(JobNotFinishedError):
        world.queue.result(job_id)

    assert world.worker().run_once()
    done = world.queue.wait(job_id, 5)
    assert done.state == "done" and done.fraction == 1.0
    assert (done.completed, done.total, done.message) == (2, 2, "all")
    assert done.started_at and done.finished_at and done.finished_at >= done.started_at
    assert world.queue.result(job_id) == {"sum": 3}
    assert [j.id for j in world.queue.list(kind=world.kind, state="done", group="g1")] == [job_id]
    assert world.queue.list(kind=world.kind, state="queued") == []


def test_a_failure_is_recorded_in_the_catalogue_shape_and_not_retried(world):
    calls = []

    def work(ctx, payload):
        calls.append(1)
        raise ValueError("bad input")

    job_id = world.submit(work)
    world.worker().run_once()
    info = world.queue.status(job_id)
    assert (info.state, info.error, info.error_code) == ("error", "bad input", "ValueError")
    assert set(info.error_info) == {"code", "message", "fix"}
    with pytest.raises(JobFailedError, match="bad input"):
        world.queue.result(job_id)
    assert calls == [1]


def test_a_retryable_failure_is_retried_with_backoff_until_it_works(world):
    attempts = []

    def work(ctx, payload):
        attempts.append(time.monotonic())
        if len(attempts) < 3:
            raise RetryableJobError("store hiccup")
        return "ok"

    job_id = world.submit(work)
    worker = world.worker()
    assert worker.run_once()
    retrying = world.queue.status(job_id)
    assert retrying.state == "queued" and "store hiccup" in retrying.message
    assert not worker.run_once()  # the backoff has not passed yet
    deadline = time.monotonic() + 5
    while world.queue.status(job_id).state != "done" and time.monotonic() < deadline:
        worker.run_once()
        time.sleep(0.02)
    assert world.queue.result(job_id) == "ok"
    assert len(attempts) == 3 and attempts[1] - attempts[0] >= 0.04 and attempts[2] - attempts[1] >= 0.09


def test_retries_stop_at_max_attempts(world):
    def work(ctx, payload):
        raise RetryableJobError("still down")

    queue = PostgresJobQueue(world.pool, world.tenant, max_attempts=2)
    job_id = world.submit(work, queue=queue)
    worker = world.worker()
    deadline = time.monotonic() + 5
    while not queue.status(job_id).finished and time.monotonic() < deadline:
        worker.run_once()
        time.sleep(0.02)
    info = queue.status(job_id)
    assert info.state == "error" and info.error == "still down"


def test_backoff_doubles_up_to_the_cap():
    assert [backoff_seconds(n, 5, 40) for n in (1, 2, 3, 4, 5, 6)] == [5, 10, 20, 40, 40, 40]


def test_cancelling_a_queued_job_means_it_never_runs(world):
    ran = []
    job_id = world.submit(lambda ctx, p: ran.append(1))
    info = world.queue.cancel(job_id)
    assert info.state == "cancelled" and info.cancel_requested
    assert world.queue.cancel(job_id).state == "cancelled"  # idempotent
    assert not world.worker().run_once() and ran == []
    with pytest.raises(JobCancelledError):
        world.queue.result(job_id)


def test_cancelling_a_running_job_stops_its_work_through_the_heartbeat(world):
    started = threading.Event()
    stopped_by = []

    def work(ctx, payload):
        ctx.on_cancel(lambda: stopped_by.append("callback"))  # what terminates an ffmpeg
        started.set()
        while True:
            time.sleep(0.01)
            ctx.raise_if_cancelled()

    job_id = world.submit(work)
    world.background(world.worker())
    assert started.wait(5)
    flagged = world.queue.cancel(job_id)
    assert flagged.cancel_requested and flagged.state == "running"
    assert world.queue.wait(job_id, 5).state == "cancelled"
    assert stopped_by == ["callback"]


def test_a_job_that_overruns_its_time_limit_is_stopped_and_fails(world):
    def work(ctx, payload):
        while True:
            time.sleep(0.01)
            ctx.raise_if_cancelled()

    job_id = world.submit(work)
    world.background(world.worker(timeouts={world.kind: 0.3}))
    info = world.queue.wait(job_id, 5)
    assert info.state == "error" and info.error_code == JobTimeoutError.__name__ and "limit" in info.error


def test_a_lost_worker_is_noticed_when_its_lease_runs_out_and_the_job_is_retried(world):
    ran = []
    job_id = world.submit(lambda ctx, p: ran.append(1) or "second try")
    dead = JobClaims(world.pool, "dead", lease_seconds=0.2, retry_base=0.05)
    taken = dead.claim([world.kind])
    assert taken.id == job_id and taken.attempts == 1  # then the process dies: no heartbeat, no finish
    time.sleep(0.4)
    worker = world.worker()
    deadline = time.monotonic() + 5
    while not world.queue.status(job_id).finished and time.monotonic() < deadline:
        worker.run_once()
        time.sleep(0.02)
    assert world.queue.result(job_id) == "second try"
    assert dead.heartbeat(job_id, completed=0, total=0, message=None) is None  # the dead worker lost its claim


def test_a_job_whose_workers_keep_dying_fails_after_max_attempts(world):
    queue = PostgresJobQueue(world.pool, world.tenant, max_attempts=2)
    job_id = queue.submit(world.kind, SpecWork("never-run", {}, lambda c: None))
    for n in range(2):
        taken = JobClaims(world.pool, f"dead{n}", lease_seconds=0.1, retry_base=0.01).claim([world.kind])
        while taken is None:  # still in its backoff
            time.sleep(0.02)
            taken = JobClaims(world.pool, f"dead{n}", lease_seconds=0.1, retry_base=0.01).claim([world.kind])
        time.sleep(0.25)
    JobClaims(world.pool, "reaper").claim([world.kind])
    info = queue.status(job_id)
    assert info.state == "error" and "stopped responding" in info.error and info.error_code == "WorkerLostError"


def test_a_cancel_that_arrives_while_the_worker_is_lost_wins(world):
    job_id = world.submit(lambda ctx, p: 1)
    JobClaims(world.pool, "dead", lease_seconds=0.1).claim([world.kind])
    world.queue.cancel(job_id)
    time.sleep(0.25)
    JobClaims(world.pool, "reaper").claim([world.kind])
    assert world.queue.status(job_id).state == "cancelled"


def test_a_stopping_worker_hands_its_job_back_without_using_up_an_attempt(world):
    started = threading.Event()

    def work(ctx, payload):
        started.set()
        while True:
            time.sleep(0.01)
            ctx.raise_if_cancelled()

    job_id = world.submit(work)
    stop = world.background(world.worker())
    assert started.wait(5)
    stop.set()
    deadline = time.monotonic() + 5
    while world.queue.status(job_id).state != "queued" and time.monotonic() < deadline:
        time.sleep(0.02)
    with world.pool.connection() as conn:
        (attempts,) = conn.execute("SELECT attempts FROM sv_jobs WHERE id = %s", (job_id,)).fetchone()
    assert world.queue.status(job_id).state == "queued" and attempts == 0


def test_tenants_cannot_see_or_cancel_each_others_jobs(world):
    job_id = world.submit(lambda ctx, p: 1)
    other = PostgresJobQueue(world.pool, f"test-{uuid.uuid4().hex}")
    with pytest.raises(UnknownJobError):
        other.status(job_id)
    with pytest.raises(UnknownJobError):
        other.cancel(job_id)
    assert other.list() == []
    assert world.queue.status(job_id).state == "queued"


def test_a_worker_gets_the_stores_of_the_jobs_tenant(world):
    seen = []
    world.submit(lambda ctx, p: 1)
    claims = JobClaims(world.pool, "w")
    cfg = WorkerConfig(kinds=(world.kind,))
    JobWorker(
        claims, lambda t: seen.append(t) or WorkerEnv(t, InMemoryMediaStore(), InMemoryProjectStore()), cfg
    ).run_once()
    assert seen == [world.tenant]


def test_kind_limits_hold_across_workers(world):
    a, b = world.submit(lambda ctx, p: 1), world.submit(lambda ctx, p: 2)
    one, two = JobClaims(world.pool, "one"), JobClaims(world.pool, "two")
    first = one.claim([world.kind], {world.kind: 1})
    assert first.id == a
    assert two.claim([world.kind], {world.kind: 1}) is None  # the cap is global, not per worker
    one.finish(a, "done", completed=0, total=0)
    assert two.claim([world.kind], {world.kind: 1}).id == b


def test_one_tenant_cannot_fill_every_slot_of_a_kind(world):
    """`tenant_kind_limits` (SPL-227): a user's second render waits while another user's job is taken instead."""
    other = f"test-{uuid.uuid4().hex}"
    mine = [world.submit(lambda ctx, p: 1) for _ in range(2)]
    theirs = world.submit(lambda ctx, p: 2, queue=PostgresJobQueue(world.pool, other))
    claims = JobClaims(world.pool, "w")
    limits = {world.kind: 1}
    try:
        assert claims.claim([world.kind], tenant_kind_limits=limits).id == mine[0]
        assert claims.claim([world.kind], tenant_kind_limits=limits).id == theirs  # not my second one
        assert claims.claim([world.kind], tenant_kind_limits=limits) is None  # both tenants are at their cap
        claims.finish(mine[0], "done", completed=0, total=0)
        assert claims.claim([world.kind], tenant_kind_limits=limits).id == mine[1]
        assert JobClaims(world.pool, "x").claim([world.kind]) is None  # nothing left, with or without the cap
    finally:
        with world.pool.connection() as conn:
            conn.execute("DELETE FROM sv_jobs WHERE tenant = %s", (other,))


def test_concurrent_claimers_never_take_the_same_job(world):
    ids = {world.submit(lambda ctx, p: 1) for _ in range(12)}
    taken, lock = [], threading.Lock()

    def grab(n):
        claims = JobClaims(world.pool, f"c{n}")
        while (job := claims.claim([world.kind])) is not None:
            with lock:
                taken.append(job.id)

    threads = [threading.Thread(target=grab, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert sorted(taken) == sorted(ids)


def test_record_done_and_record_failed(world):
    done = world.queue.record_done(world.kind, result={"cached": True}, total=3)
    failed = world.queue.record_failed(
        world.kind, error="refused", error_code="X", error_info={"code": "c", "message": "m", "fix": "f"}
    )
    assert world.queue.result(done) == {"cached": True} and world.queue.status(done).completed == 3
    assert world.queue.status(failed).error_info["code"] == "c"
    with pytest.raises(JobFailedError):
        world.queue.result(failed)


def test_events_from_a_worker_reach_a_subscriber_in_the_same_shapes_as_in_process(world):
    events, lock = [], threading.Lock()

    def listener(event):
        with lock:
            events.append(event)

    unsubscribe = world.queue.subscribe(listener)
    time.sleep(0.5)  # the listener is connected
    release = threading.Event()

    def work(ctx, payload):
        ctx.progress(1, 3, "one")
        release.wait(5)
        ctx.progress(3, 3, "three")
        return "ok"

    job_id = world.submit(work, total=3)
    world.background(world.worker())
    deadline = time.monotonic() + 5
    while world.queue.status(job_id).message != "one" and time.monotonic() < deadline:
        time.sleep(0.02)
    time.sleep(0.3)
    release.set()
    world.queue.wait(job_id, 5)
    time.sleep(0.5)
    unsubscribe()
    with lock:
        mine = [e for e in events if e.job.id == job_id]
    shapes = [
        (type(e).__name__, e.job.state, getattr(e, "previous", None)) for e in mine if not isinstance(e, JobProgress)
    ]
    assert shapes == [
        (JobSubmitted.__name__, "queued", None),
        (JobStateChanged.__name__, "running", "queued"),
        (JobStateChanged.__name__, "done", "running"),
    ]
    # Changes that land between two reads of the row are folded into one event, so a progress may ride on a state event.
    assert "one" in [e.job.message for e in mine]
    assert mine[-1].job == world.queue.status(job_id)
