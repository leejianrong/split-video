"""Transcription and analysis never run in the API process in hosted mode (SPL-218): the HTTP route and the MCP tool
queue a job on the durable queue, a worker (a real thread claiming from real Postgres) runs it with a fake model, and
progress, cancel, scopes and tenant isolation work through the usual routes. Needs SPLIT_VIDEO_TEST_DATABASE_URL."""

import threading
import time

import pytest
from conftest import HOSTED_ORIGIN
from fake_whisper import FakeModel, speech, write_wav
from fastapi.testclient import TestClient
from mcp_http import McpWorld, call

pytest.importorskip("psycopg_pool", reason="the hosted extra (psycopg) is not installed")

from split_video import assets, transcribe, transcription_worker
from split_video.ffmpeg import MediaInfo
from split_video.job_specs import WorkerEnv
from split_video.job_worker import JobWorker, WorkerConfig
from split_video.jobs import TRANSCRIPTION
from split_video.limits import LimitedJobs, Limits
from split_video.media_store import InMemoryMediaStore
from split_video.postgres_jobs import JobClaims, PostgresJobQueue
from split_video.store import InMemoryProjectStore
from split_video.usage import InMemoryUsageStore, UsageMeter

pytestmark = [pytest.mark.anyio, pytest.mark.xdist_group("hosted-heavy-jobs")]
API = "/api/v1"


@pytest.fixture
def anyio_backend():
    return "asyncio"


def bearer(secret):
    return {"Authorization": f"Bearer {secret}"}


@pytest.fixture
def world(tmp_path, hosted, idp, pg_pool, monkeypatch, exclusive_workers):
    # The API process has no model and must not need one: asking would fail the request, a worker does not ask.
    def refuse():
        raise transcribe.TranscriptionUnavailableError("the API process must not check")

    monkeypatch.setattr(transcribe, "require_available", refuse)
    transcription_worker.configure(
        transcription_worker.Settings(model="base.en", factory=lambda name, directory: FakeModel(segment_delay=0.05))
    )
    limits = Limits(key_rpm=0, user_rpm=0, queued_overall=0, queued_transcription=3)
    jobs = LimitedJobs(PostgresJobQueue(pg_pool, None, poll_interval=0.02), limits, UsageMeter(InMemoryUsageStore()))
    world = McpWorld(tmp_path, hosted, idp, jobs=jobs)
    world.tmp = tmp_path
    stop = threading.Event()

    def env_for(tenant):
        return WorkerEnv(tenant, world.media[tenant], world.projects[tenant])

    config = WorkerConfig(kinds=(TRANSCRIPTION,), heartbeat_interval=0.05, poll_interval=0.02)
    worker = threading.Thread(target=JobWorker(JobClaims(pg_pool, "w"), env_for, config).run, args=(stop,), daemon=True)
    worker.start()
    yield world
    stop.set()
    worker.join(15)
    transcription_worker.configure(None)
    with pg_pool.connection() as conn:
        conn.execute("DELETE FROM sv_jobs WHERE tenant = ANY(%s)", (list(world.media),))


def talk(world, who):
    pcm, _ = speech([0.5 + 1.1 * k for k in range(12)], 14.0)
    write_wav(world.tmp / "talk.wav", pcm)
    world.browser(who)
    account = world.accounts[who].account_id
    media = world.media.setdefault(account, InMemoryMediaStore(materialise=True))
    media.add(
        "talk.wav",
        (world.tmp / "talk.wav").read_bytes(),
        info=MediaInfo(duration=14.0, width=None, height=None, has_audio=True),
    )
    world.projects.setdefault(account, InMemoryProjectStore())
    return assets.register_path(media, "talk.wav"), media


def wait_done(http, key, job_id, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = http.get(f"{API}/jobs/{job_id}", headers=bearer(key)).json()
        if job["state"] in ("done", "error", "cancelled"):
            return job
        time.sleep(0.05)
    raise AssertionError(f"job is {job['state']}")


def test_the_http_route_queues_and_a_worker_runs_it_with_isolation_and_scopes(world):
    asset, media = talk(world, "ann")
    ann, reader, bob = world.key("ann"), world.key("ann", scopes=("read",), name="r"), world.key("bob")
    http = TestClient(world.app, base_url=HOSTED_ORIGIN)
    # A key without `write` may not start the job; the refusal is the usual scope error.
    refused = http.post(f"{API}/assets/{asset.id}/transcribe", headers=bearer(reader), json={})
    assert refused.status_code == 403 and refused.json()["error"] == "insufficient_scope"
    started = http.post(f"{API}/assets/{asset.id}/transcribe", headers=bearer(ann), json={})
    assert started.status_code == 200, started.text
    job_id = started.json()["job_id"]
    job = wait_done(http, ann, job_id)
    assert job["state"] == "done" and job["result"]["words"] == 12 and job["result"]["model"] == "base.en"
    assert job["completed"] == job["total"] > 0 and job["kind"] == "transcription"
    assert transcribe.load(media, asset.id) is not None  # written back through the tenant's own store
    # Bob neither sees nor cancels Ann's job; his own media has no such asset.
    assert http.get(f"{API}/jobs/{job_id}", headers=bearer(bob)).status_code == 404
    assert http.post(f"{API}/jobs/{job_id}/cancel", headers=bearer(bob)).status_code == 404
    assert http.post(f"{API}/assets/{asset.id}/transcribe", headers=bearer(bob), json={}).status_code == 404
    # The depth route answers a read-only key, with counts only.
    depth = http.get(f"{API}/queue", headers=bearer(reader))
    assert depth.status_code == 200
    kinds = {k["kind"]: k for k in depth.json()["kinds"]}
    assert kinds["transcription"]["queue_limit"] == 3 and kinds["transcription"]["pool"] == "transcription"
    assert http.get(f"{API}/queue").status_code == 401


def test_cancelling_a_running_transcription_over_http_stops_the_worker(world):
    asset, media = talk(world, "ann")
    ann = world.key("ann")
    transcription_worker.configure(
        transcription_worker.Settings(factory=lambda n, d: FakeModel(per_segment=1, segment_delay=0.4))
    )
    http = TestClient(world.app, base_url=HOSTED_ORIGIN)
    job_id = http.post(f"{API}/assets/{asset.id}/transcribe", headers=bearer(ann), json={}).json()["job_id"]
    deadline = time.monotonic() + 20
    while http.get(f"{API}/jobs/{job_id}", headers=bearer(ann)).json()["state"] != "running":
        assert time.monotonic() < deadline
        time.sleep(0.05)
    time.sleep(0.5)
    http.post(f"{API}/jobs/{job_id}/cancel", headers=bearer(ann))
    assert wait_done(http, ann, job_id)["state"] == "cancelled"
    assert transcribe.load(media, asset.id) is None


async def test_the_mcp_tools_queue_heavy_work_and_report_the_same_depth_json(world):
    asset, media = talk(world, "ann")
    ann = world.key("ann")
    http = TestClient(world.app, base_url=HOSTED_ORIGIN)
    async with world.serving(), world.client(ann) as client:
        queued = await call(client, "transcribe_asset", asset=asset.id)
        assert queued["queued"] is True and queued["kind"] == "transcription"
        job = await call(client, "get_job", job_id=queued["job_id"], wait_seconds=25)
        assert job["state"] == "done" and job["result"]["words"] == 12
        # A current transcript is answered without any job.
        again = await call(client, "transcribe_asset", asset=asset.id)
        assert again["made"] is False and "job_id" not in again
        # Analysis queues too (no analysis worker runs here, so it waits) and a queued job cancels at once.
        analysis = await call(client, "analyze_audio", video="talk.wav")
        assert analysis["kind"] == "analysis" and analysis["queued"] is True
        cancelled = await call(client, "cancel_job", job_id=analysis["job_id"])
        assert cancelled["state"] == "cancelled"
        scenes = await call(client, "analyze_scenes", asset=asset.id)
        assert scenes["kind"] == "scene_analysis"
        await call(client, "cancel_job", job_id=scenes["job_id"])
        depth = await call(client, "get_queue_depth")
        over_http = http.get(f"{API}/queue", headers=bearer(ann)).json()
        assert set(depth) == set(over_http) and [k["kind"] for k in depth["kinds"]] == [
            k["kind"] for k in over_http["kinds"]
        ]


async def test_a_full_transcription_queue_is_a_503_with_retry_after(world):
    asset, _ = talk(world, "ann")
    ann = world.key("ann")
    http = TestClient(world.app, base_url=HOSTED_ORIGIN)
    transcription_worker.configure(  # nothing gets claimed: the slow fake keeps the single worker busy
        transcription_worker.Settings(factory=lambda n, d: FakeModel(per_segment=1, segment_delay=0.5))
    )
    sent = [
        http.post(f"{API}/assets/{asset.id}/transcribe", headers=bearer(ann), json={"force": True}) for _ in range(6)
    ]
    refused = [r for r in sent if r.status_code == 503]
    assert refused, [r.status_code for r in sent]
    body = refused[0].json()
    assert body["code"] == "queue.full" and body["details"]["kind"] == "transcription"
    assert int(refused[0].headers["retry-after"]) >= 1
    for r in sent:
        if r.status_code == 200:
            http.post(f"{API}/jobs/{r.json()['job_id']}/cancel", headers=bearer(ann))
