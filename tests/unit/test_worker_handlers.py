"""The render and proxy jobs as data: payloads survive JSON, and a worker's handlers rebuild the same work.

Real ffmpeg on tiny clips. The Postgres half (a worker process-style run through the durable queue, and the
time limit killing a real render) needs SPLIT_VIDEO_TEST_DATABASE_URL and skips without it.
"""

import json
import os
import subprocess
import uuid

import pytest

from split_video import assets, captions, job_work
from split_video import timeline_ops as ops
from split_video.job_specs import SpecWork, WorkerEnv, handler_for
from split_video.jobs import RENDER, InProcessJobQueue
from split_video.local_media_store import LocalMediaStore
from split_video.local_store import LocalProjectStore
from split_video.timeline import empty_project


def _clip(path, seconds=3, size="320x240"):
    cmd = ["ffmpeg", "-y", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=25:duration={seconds}"]
    cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", "-c:v", "libx264", "-preset", "ultrafast"]
    cmd += ["-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)]
    assert subprocess.run(cmd, capture_output=True, check=False).returncode == 0


@pytest.fixture
def world(tmp_path):
    _clip(tmp_path / "gig.mp4")
    media = LocalMediaStore(tmp_path.resolve())
    assets.register_path(media, "gig.mp4")
    project = empty_project()
    project, _ = ops.add_clip(project, project.tracks[0].id, "gig.mp4", 3.0)
    env = WorkerEnv("t", media, LocalProjectStore(tmp_path))
    return tmp_path, media, project, env


def _through_json(work):
    assert isinstance(work, SpecWork)
    return json.loads(json.dumps(work.payload))


def test_the_render_payload_is_plain_json_and_the_handler_rebuilds_the_work(world):
    tmp_path, media, project, env = world
    caption = captions.CaptionRequest(style="classic", range=(0.5, 2.0), tracks=(1, 2))
    work = job_work.render_work(project, media, "out.mp4", "out.mp4", 320, 240, None, "crop", "My cut", caption)
    payload = _through_json(work)
    assert payload["captions"] == {
        "style": "classic",
        "range": [0.5, 2.0],
        "font_size": None,
        "highlight_color": None,
        "position": None,
        "tracks": [1, 2],
    }
    assert job_work._captions_from_json(payload["captions"]) == caption
    payload["captions"] = None  # the clip has no transcript to burn in; the round trip above is the point
    queue = InProcessJobQueue(synchronous=True)
    job_id = queue.submit(RENDER, handler_for(work.handler)(env, payload))
    result = queue.result(job_id)
    assert result["name"] == "My cut" and result["output"] == "out.mp4" and result["width"] == 320
    assert (tmp_path / "out.mp4").stat().st_size > 0


def test_the_proxy_handler_makes_the_proxy_and_the_strip(world):
    tmp_path, media, _, env = world
    asset = assets.get_asset(media, assets.list_assets(media)[0].id)
    work = job_work.proxy_work(media, asset.id, force=True)
    payload = _through_json(work)
    assert payload == {"asset_id": asset.id, "force": True}
    queue = InProcessJobQueue(synchronous=True)
    result = queue.result(queue.submit("proxy", handler_for("proxy")(env, payload)))
    assert len(result["made"]) == 2 and result["proxy"] and result["thumbnails"]


def test_a_local_submit_is_unchanged_because_spec_work_is_callable(world):
    _, media, project, _ = world
    queue = InProcessJobQueue(synchronous=True)
    job_id = queue.submit(RENDER, job_work.render_work(project, media, "again.mp4", "again.mp4"), total=1000)
    assert queue.status(job_id).state == "done"


# --- through the durable queue --------------------------------------------------------------------


@pytest.fixture
def durable(pg_pool):
    pytest.importorskip("psycopg_pool")
    from split_video.postgres_jobs import PostgresJobQueue

    tenant = f"test-{uuid.uuid4().hex}"
    queue = PostgresJobQueue(pg_pool, tenant, poll_interval=0.02)
    yield pg_pool, queue
    with pg_pool.connection() as conn:
        conn.execute("DELETE FROM sv_jobs WHERE tenant = %s", (tenant,))


def _worker(pool, env, kind, **config):
    from split_video.job_worker import JobWorker, WorkerConfig
    from split_video.postgres_jobs import JobClaims

    cfg = WorkerConfig(kinds=(kind,), heartbeat_interval=0.05, poll_interval=0.02, **config)
    return JobWorker(JobClaims(pool, "w"), lambda tenant: env, cfg)


def test_a_render_submitted_to_the_durable_queue_runs_in_a_worker(world, durable):
    tmp_path, media, project, env = world
    pool, queue = durable
    kind = f"render-{uuid.uuid4().hex[:8]}"
    job_id = queue.submit(kind, job_work.render_work(project, media, "dq.mp4", "dq.mp4"), total=job_work.RENDER_STEPS)
    assert _worker(pool, env, kind).run_once()
    info = queue.status(job_id)
    assert info.state == "done" and info.result["output"] == "dq.mp4" and info.completed == job_work.RENDER_STEPS
    assert (tmp_path / "dq.mp4").stat().st_size > 0


def test_the_time_limit_kills_a_real_render_and_leaves_no_file(tmp_path, durable):
    from split_video.job_worker import JobTimeoutError

    pool, queue = durable
    _clip(tmp_path / "long.mp4", seconds=100, size="960x540")
    media = LocalMediaStore(tmp_path.resolve())
    assets.register_path(media, "long.mp4")
    project = empty_project()
    project, _ = ops.add_clip(project, project.tracks[0].id, "long.mp4", 100.0)
    env = WorkerEnv("t", media, LocalProjectStore(tmp_path))
    kind = f"render-{uuid.uuid4().hex[:8]}"
    job_id = queue.submit(kind, job_work.render_work(project, media, "slow.mp4", "slow.mp4"))
    _worker(pool, env, kind, timeouts={kind: 1.0}).run_once()
    info = queue.status(job_id)
    assert info.state == "error" and info.error_code == JobTimeoutError.__name__
    assert not (tmp_path / "slow.mp4").exists()


def test_cancelling_a_real_render_in_the_worker_kills_ffmpeg(tmp_path, durable):
    import threading
    import time

    pool, queue = durable
    _clip(tmp_path / "long.mp4", seconds=100, size="960x540")
    media = LocalMediaStore(tmp_path.resolve())
    assets.register_path(media, "long.mp4")
    project = empty_project()
    project, _ = ops.add_clip(project, project.tracks[0].id, "long.mp4", 100.0)
    env = WorkerEnv("t", media, LocalProjectStore(tmp_path))
    kind = f"render-{uuid.uuid4().hex[:8]}"
    job_id = queue.submit(kind, job_work.render_work(project, media, "gone.mp4", "gone.mp4"))
    worker = _worker(pool, env, kind)
    runner = threading.Thread(target=worker.run_once, daemon=True)
    runner.start()
    deadline = time.monotonic() + 20
    while queue.status(job_id).state != "running" and time.monotonic() < deadline:
        time.sleep(0.02)
    time.sleep(0.5)  # ffmpeg is running
    queue.cancel(job_id)
    runner.join(30)
    assert not runner.is_alive()
    assert queue.status(job_id).state == "cancelled"
    assert not (tmp_path / "gone.mp4").exists()


def test_cpu_limit_pins_the_process_and_its_children(monkeypatch):
    if not hasattr(os, "sched_setaffinity"):
        pytest.skip("no sched_setaffinity on this platform")
    from split_video.worker_cli import limit_cpus

    before = os.sched_getaffinity(0)
    try:
        assert limit_cpus(1) == 1
        assert len(os.sched_getaffinity(0)) == 1
        out = subprocess.run(["nproc"], capture_output=True, text=True, check=True).stdout.strip()
        assert out == "1"  # a child (ffmpeg) sizes its thread pool from the CPUs it can run on
    finally:
        os.sched_setaffinity(0, before)
