"""Transcription and analysis as worker jobs (SPL-218): payloads are JSON, handlers rebuild the work, the worker's model
rules, queue depth and the per-kind depth limits. A fake model stands in for faster-whisper; the Postgres half (a real
worker thread claiming real jobs) needs SPLIT_VIDEO_TEST_DATABASE_URL and skips without it."""

import json
import threading
import time
import uuid

import pytest
import typer
from fake_whisper import FakeModel, speech, write_wav

from split_video import assets, job_work, queue_depth, transcribe, transcription_worker
from split_video.cli import app
from split_video.error_catalogue import REGISTRY, describe
from split_video.ffmpeg import MediaInfo
from split_video.job_specs import HANDLERS, SpecWork, WorkerEnv, handler_for
from split_video.jobs import (
    ANALYSIS,
    OCR,
    RENDER,
    SCENE_ANALYSIS,
    SPLIT,
    TRANSCRIPTION,
    WAVEFORM,
    InProcessJobQueue,
    JobInfo,
)
from split_video.limits import LimitedJobs, LimitError, Limits
from split_video.media_store import InMemoryMediaStore
from split_video.store import InMemoryProjectStore
from split_video.usage import InMemoryUsageStore, UsageMeter

STARTS = [0.5 + 1.1 * k for k in range(12)]


@pytest.fixture(autouse=True)
def _reset_settings():
    yield
    transcription_worker.configure(None)


@pytest.fixture
def talk(tmp_path):
    pcm, truth = speech(STARTS, 14.0)
    write_wav(tmp_path / "talk.wav", pcm)
    media = InMemoryMediaStore(materialise=True)
    media.add(
        "talk.wav",
        (tmp_path / "talk.wav").read_bytes(),
        info=MediaInfo(duration=14.0, width=None, height=None, has_audio=True),
    )
    asset = assets.register_path(media, "talk.wav")
    return media, asset, WorkerEnv("t", media, InMemoryProjectStore())


# --- work is data -----------------------------------------------------------------------------------


def test_every_heavy_job_is_a_spec_work_with_a_json_payload_and_a_handler(talk):
    media, asset, env = talk
    works = {
        "analysis": job_work.analysis_work(media, asset.path, _cache(media, asset.path), {"speech": 0.5}),
        "transcription": job_work.transcribe_work(media, asset.id, model="base.en", vocabulary=["Kokoro"], force=True),
        "scene_analysis": job_work.scene_work(media, asset.id, threshold=0.2),
        "ocr": job_work.ocr_work(media, asset.id, interval=10.0),
        "describe": job_work.describe_work(media, asset.id, interval=10.0, model="org/m"),
        "split": job_work.split_work(media, env.store, asset.path, padding=0.3, base_revision=2),
        "waveform": job_work.waveform_work(media, asset.id),
        "report_prepare": job_work.report_prepare_work(media, asset.id),
    }
    for name, work in works.items():
        assert isinstance(work, SpecWork) and work.handler == name and name in HANDLERS
        payload = json.loads(json.dumps(work.payload))
        assert callable(handler_for(name)(env, payload))
    assert works["split"].payload["base_revision"] == 2 and works["transcription"].payload["vocabulary"] == ["Kokoro"]


def _cache(media, source):
    from split_video.editor.cache import ClassificationCache

    return ClassificationCache(media, source)


# --- the worker's model rules -------------------------------------------------------------------


def test_the_transcription_handler_uses_the_workers_default_model_and_factory(talk):
    media, asset, env = talk
    names = []
    transcription_worker.configure(
        transcription_worker.Settings(model="tiny.en", factory=lambda n, d: names.append(n) or FakeModel())
    )
    work = job_work.transcribe_work(media, asset.id)
    queue = InProcessJobQueue(synchronous=True)
    job = queue.submit(TRANSCRIPTION, handler_for("transcription")(env, json.loads(json.dumps(work.payload))))
    result = queue.result(job)
    assert result["made"] is True and result["model"] == "tiny.en" and result["words"] == 12
    assert names == ["tiny.en"]
    # A transcript that exists is reused whatever the default is, and then no model is loaded at all.
    transcription_worker.configure(transcription_worker.Settings(model="base.en", factory=_forbidden))
    again = queue.submit(TRANSCRIPTION, handler_for("transcription")(env, work.payload))
    assert queue.result(again)["made"] is False


def _forbidden(name, directory):
    raise AssertionError("no model should be loaded")


def test_a_missing_model_is_a_clear_error_code_and_nothing_is_downloaded(talk, tmp_path, monkeypatch):
    media, asset, env = talk

    class Module:
        @staticmethod
        def WhisperModel(name, **kwargs):
            assert kwargs["local_files_only"] is True, "a download was attempted"
            raise OSError("no such model")

    monkeypatch.setattr(transcribe, "_import_faster_whisper", lambda models_dir=None: Module)
    downloads = []
    monkeypatch.setattr(transcribe, "load_model", lambda *a, **k: downloads.append(a) or FakeModel())
    transcription_worker.configure(transcription_worker.Settings(models_dir=str(tmp_path / "models")))
    queue = InProcessJobQueue(synchronous=True)
    job = queue.submit(TRANSCRIPTION, job_work.transcribe_work(media, asset.id, worker=True))
    info = queue.status(job)
    assert info.state == "error" and info.error_info["code"] == "transcription.model_missing"
    assert "base.en" in info.error and "SPLIT_VIDEO_WORKER_MODEL_DIR" in info.error_info["fix"]
    assert not downloads and "transcription.model_missing" in REGISTRY
    described = describe(transcription_worker.ModelMissingError("base.en", None))
    assert described.code == "transcription.model_missing" and described.details["model"] == "base.en"

    # Only the explicit env flag lets a job download.
    transcription_worker.configure(
        transcription_worker.Settings(models_dir=str(tmp_path / "models"), allow_download=True)
    )
    job = queue.submit(TRANSCRIPTION, job_work.transcribe_work(media, asset.id, worker=True))
    assert queue.status(job).state == "done" and downloads[0][0] == "base.en"


def test_settings_come_from_the_environment():
    s = transcription_worker.Settings.from_env({})
    assert (s.model, s.models_dir, s.allow_download, s.device) == ("base.en", None, False, "cpu")
    s = transcription_worker.Settings.from_env(
        {
            "SPLIT_VIDEO_TRANSCRIPTION_MODEL": "small.en",
            "SPLIT_VIDEO_WORKER_MODEL_DIR": "/models",
            "SPLIT_VIDEO_TRANSCRIPTION_ALLOW_DOWNLOAD": "1",
            "SPLIT_VIDEO_TRANSCRIPTION_DEVICE": "cuda",
        }
    )
    assert (s.model, s.models_dir, s.allow_download, s.device) == ("small.en", "/models", True, "cuda")
    with pytest.raises(ValueError, match="SPLIT_VIDEO_TRANSCRIPTION_DEVICE"):
        transcription_worker.Settings.from_env({"SPLIT_VIDEO_TRANSCRIPTION_DEVICE": "tpu"})


def test_the_device_is_only_passed_through_to_faster_whisper(monkeypatch, tmp_path):
    seen = {}

    class Module:
        @staticmethod
        def WhisperModel(name, **kwargs):
            seen.update(kwargs, name=name)
            return FakeModel()

    monkeypatch.setattr(transcribe, "_import_faster_whisper", lambda models_dir=None: Module)
    monkeypatch.setattr(transcribe, "require_available", lambda: None)
    settings = transcription_worker.Settings(models_dir=str(tmp_path), device="cuda")
    transcription_worker.model_factory(settings)("base.en", "scratch")
    assert seen["device"] == "cuda" and seen["compute_type"] == "float16" and seen["local_files_only"] is True


def test_the_worker_command_takes_pools_and_a_device_and_caps_transcription_at_one():
    from split_video.worker_cli import _kinds

    assert _kinds(None, None) is None
    assert set(_kinds(["render"], ["transcription", "analysis"])) >= {TRANSCRIPTION, ANALYSIS, SCENE_ANALYSIS, RENDER}
    assert queue_depth.DEFAULT_KIND_LIMITS == {TRANSCRIPTION: 1}
    options = {o for p in typer.main.get_command(app).commands["worker"].params for o in p.opts}  # not the colored help
    assert {"--pool", "--device", "--kind-limit"} <= options


# --- queue depth and its limits -------------------------------------------------------------------


class Fake:
    """A queue that lists the given jobs."""

    def __init__(self, *jobs):
        self.jobs = list(jobs)
        self.submitted = []

    def list(self, *, kind=None, state=None, group=None):
        return [j for j in self.jobs if state in (None, j.state) and kind in (None, j.kind)]

    def submit(self, kind, work, **kwargs):
        self.submitted.append(kind)
        return "j1"


def job(kind, state="queued", created=1000.0, owner="u"):
    return JobInfo(id=uuid.uuid4().hex, kind=kind, state=state, created_at=created, owner=owner)


def test_queue_depth_counts_per_kind_with_the_oldest_age_and_lists_every_kind():
    fake = Fake(job(TRANSCRIPTION, created=900), job(TRANSCRIPTION, created=950), job(TRANSCRIPTION, "running", 800))
    fake.jobs += [job(ANALYSIS, created=990), job("custom", created=999)]
    got = queue_depth.report(fake, ({TRANSCRIPTION: 5}, 20), now=1000.0)
    by_kind = {k["kind"]: k for k in got["kinds"]}
    assert by_kind[TRANSCRIPTION] == {
        "kind": TRANSCRIPTION,
        "pool": "transcription",
        "queued": 2,
        "running": 1,
        "oldest_queued_age_seconds": 100.0,
        "queue_limit": 5,
    }
    assert by_kind[ANALYSIS]["pool"] == "analysis" and by_kind[ANALYSIS]["oldest_queued_age_seconds"] == 10.0
    assert by_kind[RENDER]["queued"] == 0 and by_kind[RENDER]["oldest_queued_age_seconds"] is None
    assert by_kind["custom"]["pool"] is None
    assert {WAVEFORM, SPLIT, OCR, "describe"} <= set(by_kind)
    assert by_kind["describe"]["pool"] == "analysis"
    assert got["queued"] == 4 and got["running"] == 1 and got["oldest_queued_age_seconds"] == 100.0
    assert got["queue_limit"] == 20
    json.dumps(got)  # nothing but numbers and names: no ids, labels or owners
    assert "owner" not in json.dumps(got)


def test_a_full_kind_is_refused_with_503_while_other_kinds_still_queue():
    limits = Limits(queued_transcription=2, queued_analysis=1, queued_overall=0)
    fake = Fake(job(TRANSCRIPTION), job(TRANSCRIPTION), job(SCENE_ANALYSIS))
    jobs = LimitedJobs(fake, limits, UsageMeter(InMemoryUsageStore()))
    for kind, depth in ((TRANSCRIPTION, 2), (SCENE_ANALYSIS, 1)):
        with pytest.raises(LimitError) as full:
            jobs.submit(kind, lambda ctx: None, owner="u")
        assert full.value.error_code == "queue.full" and full.value.status_for_code() == 503
        assert full.value.details["kind"] == kind and full.value.details["queued"] == depth
        assert full.value.retry_after_header == "60"
    assert jobs.submit(RENDER, lambda ctx: None, owner="u") == "j1"  # no kind cap of its own
    assert jobs.submit("ocr", lambda ctx: None, owner="u") == "j1"  # the cap is per kind: no OCR job waits


def test_a_limit_of_zero_turns_the_kind_cap_off():
    fake = Fake(*[job(TRANSCRIPTION) for _ in range(30)])
    jobs = LimitedJobs(fake, Limits(queued_transcription=0, queued_overall=0), UsageMeter(InMemoryUsageStore()))
    assert jobs.submit(TRANSCRIPTION, lambda ctx: None, owner="u") == "j1"
    assert Limits.from_env({"SPLIT_VIDEO_LIMIT_QUEUED_TRANSCRIPTION": "7"}).queued_transcription == 7


# --- a real worker through the durable queue ---------------------------------------------------------


@pytest.fixture
def durable(pg_pool):
    from split_video.postgres_jobs import PostgresJobQueue

    tenants = [f"test-{uuid.uuid4().hex}" for _ in range(2)]
    yield pg_pool, tenants, lambda tenant: PostgresJobQueue(pg_pool, tenant, poll_interval=0.02)
    with pg_pool.connection() as conn:
        conn.execute("DELETE FROM sv_jobs WHERE tenant = ANY(%s)", (tenants,))


def _worker(pool, env_for, kind):
    from split_video.job_worker import JobWorker, WorkerConfig
    from split_video.postgres_jobs import JobClaims

    config = WorkerConfig(kinds=(kind,), heartbeat_interval=0.05, poll_interval=0.02)
    return JobWorker(JobClaims(pool, "w"), env_for, config)


def _run_in_thread(worker):
    stop = threading.Event()
    thread = threading.Thread(target=worker.run, args=(stop,), daemon=True)
    thread.start()
    return stop, thread


def _wait(queue, job_id, states, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        info = queue.status(job_id)
        if info.state in states:
            return info
        time.sleep(0.02)
    raise AssertionError(f"job still {queue.status(job_id).state}")


def test_a_worker_runs_transcription_for_each_tenant_with_its_own_media(durable, tmp_path):
    pool, (ann, bob), queue_of = durable
    envs = {}
    for tenant, shift in ((ann, 0.0), (bob, 0.2)):
        pcm, _ = speech([s + shift for s in STARTS], 14.0)
        write_wav(tmp_path / f"{tenant}.wav", pcm)
        media = InMemoryMediaStore(materialise=True)
        info = MediaInfo(duration=14.0, width=None, height=None, has_audio=True)
        media.add("talk.wav", (tmp_path / f"{tenant}.wav").read_bytes(), info=info)
        envs[tenant] = (WorkerEnv(tenant, media, InMemoryProjectStore()), assets.register_path(media, "talk.wav"))
    transcription_worker.configure(transcription_worker.Settings(factory=lambda n, d: FakeModel()))
    kind = f"transcription-{uuid.uuid4().hex[:8]}"  # this test's worker takes only its own jobs
    stop, thread = _run_in_thread(_worker(pool, lambda tenant: envs[tenant][0], kind))
    try:
        ids = {}
        for tenant in (ann, bob):
            env, asset = envs[tenant]
            work = job_work.transcribe_work(env.media, asset.id)
            ids[tenant] = queue_of(tenant).submit(kind, work, label="talk.wav", total=job_work.TRANSCRIBE_STEPS)
        for tenant in (ann, bob):
            info = _wait(queue_of(tenant), ids[tenant], {"done", "error"})
            assert info.state == "done", info.error
            assert info.result["words"] == 12 and info.result["model"] == "base.en" and info.completed == 1000
            env, asset = envs[tenant]
            assert transcribe.load(env.media, asset.id)["segments"]  # written back through the tenant's own store
        # Bob's transcript starts 0.2 s later than Ann's: each job read its own tenant's media.
        first = {t: transcribe.load(envs[t][0].media, envs[t][1].id)["segments"][0]["start"] for t in (ann, bob)}
        assert first[bob] == pytest.approx(first[ann] + 0.2, abs=0.05)
        # Another tenant's job is unknown to you: status, cancel and listing.
        from split_video.jobs import UnknownJobError

        with pytest.raises(UnknownJobError):
            queue_of(bob).status(ids[ann])
        with pytest.raises(UnknownJobError):
            queue_of(bob).cancel(ids[ann])
        assert all(i.id != ids[ann] for i in queue_of(bob).list())
    finally:
        stop.set()
        thread.join(15)


def test_cancelling_a_running_transcription_stops_it_and_stores_nothing(durable, talk):
    pool, (ann, _), queue_of = durable
    media, asset, env = talk
    transcription_worker.configure(
        transcription_worker.Settings(factory=lambda n, d: FakeModel(per_segment=1, segment_delay=0.3))
    )
    kind = f"transcription-{uuid.uuid4().hex[:8]}"
    stop, thread = _run_in_thread(_worker(pool, lambda tenant: env, kind))
    try:
        queue = queue_of(ann)
        job_id = queue.submit(kind, job_work.transcribe_work(media, asset.id), total=job_work.TRANSCRIBE_STEPS)
        _wait(queue, job_id, {"running"})
        time.sleep(0.5)
        queue.cancel(job_id)
        assert _wait(queue, job_id, {"cancelled", "done", "error"}).state == "cancelled"
        assert transcribe.load(media, asset.id) is None
    finally:
        stop.set()
        thread.join(15)


def test_a_worker_without_the_model_fails_the_job_with_the_code(durable, talk, tmp_path):
    pool, (ann, _), queue_of = durable
    media, asset, env = talk
    transcription_worker.configure(transcription_worker.Settings(models_dir=str(tmp_path / "none")))
    kind = f"transcription-{uuid.uuid4().hex[:8]}"
    stop, thread = _run_in_thread(_worker(pool, lambda tenant: env, kind))
    try:
        queue = queue_of(ann)
        job_id = queue.submit(kind, job_work.transcribe_work(media, asset.id))
        info = _wait(queue, job_id, {"done", "error"})
        # Without faster-whisper installed it is the install hint; with it, the missing model. Never a download.
        assert info.state == "error"
        assert info.error_info["code"] in ("transcription.model_missing", "extra.transcription_missing")
    finally:
        stop.set()
        thread.join(15)


def test_the_depth_of_a_real_queue_and_the_cli(durable):
    pool, (ann, _), queue_of = durable
    queue = queue_of(ann)
    queue.submit(TRANSCRIPTION, SpecWork("transcription", {"asset_id": "x"}, lambda ctx: None), label="secret-name")
    queue.submit(SCENE_ANALYSIS, SpecWork("scene_analysis", {"asset_id": "x"}, lambda ctx: None))
    got = queue_depth.report(queue, Limits().queue_limits())
    by_kind = {k["kind"]: k for k in got["kinds"]}
    assert got["queued"] == 2 and by_kind[TRANSCRIPTION]["queued"] == 1 and by_kind[SCENE_ANALYSIS]["queued"] == 1
    assert by_kind[TRANSCRIPTION]["queue_limit"] == 5 and by_kind[TRANSCRIPTION]["oldest_queued_age_seconds"] >= 0
    assert "secret-name" not in json.dumps(got)
