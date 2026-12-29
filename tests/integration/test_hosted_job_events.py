"""Job progress over SSE when the job runs in another process (SPL-219).

The API process holds a `PostgresJobQueue`; a worker in a separate Python process claims the job and runs it. The
`/api/v1/events` stream and the polling routes must show the same events and shapes as for an in-process job.
Needs a real Postgres (SPLIT_VIDEO_TEST_DATABASE_URL; skipped without it) and the hosted extra.
"""

import os
import subprocess
import sys
import textwrap
import uuid

import pytest
from test_events_sse import FAST, Live

pytest.importorskip("psycopg_pool", reason="the hosted extra (psycopg) is not installed")

from split_video.job_specs import SpecWork
from split_video.postgres_jobs import PostgresJobQueue

WORKER = textwrap.dedent(
    """
    import sys, threading, time
    from split_video import postgres_store
    from split_video.job_specs import WorkerEnv, register_handler
    from split_video.job_worker import JobWorker, WorkerConfig
    from split_video.media_store import InMemoryMediaStore
    from split_video.postgres_jobs import JobClaims
    from split_video.store import InMemoryProjectStore

    kind = sys.argv[1]

    @register_handler("sse-demo")
    def handler(env, payload):
        def work(ctx):
            for i in range(1, payload["steps"] + 1):
                ctx.progress(i, payload["steps"], f"step {i}")
                for _ in range(30):
                    time.sleep(0.01)
                    ctx.raise_if_cancelled()
            return {"steps": payload["steps"]}
        return work

    pool = postgres_store.pool_from_env()
    env_for = lambda tenant: WorkerEnv(tenant, InMemoryMediaStore(), InMemoryProjectStore())
    config = WorkerConfig(kinds=(kind,), heartbeat_interval=0.05, poll_interval=0.05)
    JobWorker(JobClaims(pool, "sse-worker"), env_for, config).run(threading.Event())
    """
)


@pytest.fixture
def hosted(pg_pool, tmp_path, live_server):
    tenant, kind = f"test-{uuid.uuid4().hex}", f"k{uuid.uuid4().hex[:10]}"
    queue = PostgresJobQueue(pg_pool, tenant, poll_interval=0.05)
    script = tmp_path / "worker_script.py"
    script.write_text(WORKER)
    env = {**os.environ, "SPLIT_VIDEO_DATABASE_URL": os.environ["SPLIT_VIDEO_TEST_DATABASE_URL"]}
    proc = subprocess.Popen([sys.executable, str(script), kind], env=env, stdin=subprocess.DEVNULL)
    server = live_server(FAST, queue)
    try:
        yield queue, kind, server
    finally:
        proc.terminate()
        try:
            proc.wait(15)
        except subprocess.TimeoutExpired:
            proc.kill()
        queue.shutdown()
        with pg_pool.connection() as conn:
            conn.execute("DELETE FROM sv_jobs WHERE tenant = %s", (tenant,))


@pytest.fixture
def live_server(tmp_path):
    made = []

    def make(config, jobs):
        server = Live(tmp_path, jobs, config)
        made.append(server)
        return server

    yield make
    for server in made:
        server.close()


def test_a_job_run_by_another_process_streams_the_same_events(hosted):
    queue, kind, server = hosted
    stream = server.stream()
    job_id = queue.submit(kind, SpecWork("sse-demo", {"steps": 3}, lambda ctx: None), label="demo", total=3)
    frames = stream.until(
        lambda f: f["data"].get("type") == "state" and f["data"]["job"]["state"] == "done", timeout=30, name="job"
    )
    events = [f["data"] for f in frames if f["event"] == "job" and f["data"]["job"]["id"] == job_id]
    assert events[0]["type"] == "submitted" and events[0]["job"]["state"] == "queued"
    assert [e["previous"] for e in events if e["type"] == "state"] == ["queued", "running"]
    # Progress made in the other process arrived. Changes between two reads fold into one event, so which step shows
    # up depends on timing.
    assert any((e["job"]["message"] or "").startswith("step ") for e in events)
    ids = [int(f["id"]) for f in frames]
    assert ids == sorted(ids) and len(set(ids)) == len(ids)
    assert events[-1]["job"] == server.http.get(f"/api/v1/jobs/{job_id}").json()
    assert events[-1]["job"]["result"] == {"steps": 3}


def test_cancelling_over_http_stops_a_job_in_another_process(hosted):
    queue, kind, server = hosted
    stream = server.stream()
    job_id = queue.submit(kind, SpecWork("sse-demo", {"steps": 200}, lambda ctx: None), total=200)
    stream.until(lambda f: f["data"]["job"]["state"] == "running", timeout=30, name="job")
    answer = server.http.post(f"/api/v1/jobs/{job_id}/cancel", timeout=15).json()
    assert answer["state"] == "cancelled"
    frames = stream.until(lambda f: f["data"]["job"]["state"] == "cancelled", timeout=15, name="job")
    assert frames[-1]["data"]["job"]["id"] == job_id
