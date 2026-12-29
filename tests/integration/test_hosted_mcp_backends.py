"""The assembled hosted app (`create_hosted_app`: Postgres projects, S3 media) driven by an MCP client over HTTP.

An agent brings a file in through the upload tools (bytes go straight to the object store, never through a tool call),
works on it through the tools, and a second user's agent sees none of it. Needs SPLIT_VIDEO_TEST_DATABASE_URL (skipped
without it); S3 is moto's in-process server.
"""

import hashlib
import json
import os
import subprocess
import threading
import uuid

import anyio.to_thread
import httpx
import pytest
from conftest import HOSTED_ORIGIN
from fake_oidc import sign_in
from fastapi.testclient import TestClient
from mcp_http import McpWorld, call, call_error, error_of

pytestmark = pytest.mark.anyio

API = "/api/v1"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(scope="module")
def clip_bytes(tmp_path_factory):
    path = tmp_path_factory.mktemp("clip") / "gig.mp4"
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=10:duration=2"]
    cmd += ["-f", "lavfi", "-i", "sine=duration=2", "-shortest", "-pix_fmt", "yuv420p", str(path)]
    try:
        subprocess.run(cmd, check=True, timeout=60, capture_output=True)
    except (FileNotFoundError, subprocess.CalledProcessError) as exc:
        pytest.skip(f"ffmpeg could not make a test clip: {exc}")
    return path.read_bytes()


@pytest.fixture
def hosted_app(pg_pool, s3_area, idp, exclusive_workers):
    from split_video.hosted_app import create_hosted_app

    client, bucket, base = s3_area("s3-moto")
    creds = client._request_signer._credentials.get_frozen_credentials()
    env = {
        "SPLIT_VIDEO_DATABASE_URL": os.environ["SPLIT_VIDEO_TEST_DATABASE_URL"],
        "SPLIT_VIDEO_LIMIT_PUBLIC_RPM": "0",  # every test client shares one address; the limit has its own tests
        "SPLIT_VIDEO_S3_BUCKET": bucket,
        "SPLIT_VIDEO_S3_PREFIX": base,
        "SPLIT_VIDEO_S3_ENDPOINT_URL": client.meta.endpoint_url,
        "SPLIT_VIDEO_S3_ACCESS_KEY_ID": creds.access_key,
        "SPLIT_VIDEO_S3_SECRET_ACCESS_KEY": creds.secret_key,
        "SPLIT_VIDEO_OIDC_ISSUER": "https://idp.test",
        "SPLIT_VIDEO_OIDC_CLIENT_ID": "split-video-test",
        "SPLIT_VIDEO_OIDC_REDIRECT_URI": f"{HOSTED_ORIGIN}/api/v1/auth/callback",
        "SPLIT_VIDEO_SESSION_SECRET": "s" * 40,
        "SPLIT_VIDEO_SIGNUP": "open",
    }
    app = create_hosted_app(env, oidc=idp.client())
    # Every account this test signs in ends with its own tag, so the cleanup cannot delete a concurrent test's accounts
    # (other files share the fake issuer).
    app.state.test_tag = uuid.uuid4().hex[:8]
    yield app
    like = f"%-{app.state.test_tag}"
    with pg_pool.connection() as conn:
        tenants = [r[0] for r in conn.execute("SELECT id FROM sv_accounts WHERE subject LIKE %s", (like,))]
        conn.execute("DELETE FROM sv_projects WHERE tenant = ANY(%s)", (tenants,))
        conn.execute("DELETE FROM sv_jobs WHERE tenant = ANY(%s)", (tenants,))
        conn.execute("DELETE FROM sv_accounts WHERE subject LIKE %s", (like,))


class Assembled(McpWorld):
    """`McpWorld`'s client helpers over an app that already has `/mcp` mounted (by `create_hosted_app`)."""

    def __init__(self, app, idp):
        self.app, self.idp = app, idp
        self.accounts = {}

    def browser(self, who):
        if who not in self.accounts:
            http = TestClient(self.app, base_url=HOSTED_ORIGIN, follow_redirects=False)
            assert sign_in(http, self.idp, f"{who}-{self.app.state.test_tag}").status_code == 302
            info = http.get(f"{API}/auth/session").json()
            http.headers.update({"X-CSRF-Token": info["csrf_token"]})
            self.accounts[who] = http
        return self.accounts[who]


async def test_an_agent_uploads_and_works_while_another_user_sees_nothing(hosted_app, idp, clip_bytes):
    world = Assembled(hosted_app, idp)
    ann_key, bob_key = world.key("ann"), world.key("bob")
    sha = hashlib.sha256(clip_bytes).hexdigest()
    async with world.serving():
        async with world.client(ann_key) as ann:
            started = await call(ann, "start_upload", name="gig.mp4", size=len(clip_bytes), sha256=sha)
            assert started["status"] == "uploading"
            urls = await call(ann, "get_upload_part_urls", upload_id=started["upload_id"], part_numbers=[1])
            part = urls["parts"][0]
            put = await anyio.to_thread.run_sync(
                lambda: httpx.put(part["url"], content=clip_bytes, headers=part["headers"], timeout=60)
            )
            assert put.status_code == 200  # the bytes went to the object store, not through the tool
            done = await call(ann, "complete_upload", upload_id=started["upload_id"])
            assert done["status"] == "complete"
            assert [e["path"] for e in (await call(ann, "list_videos"))["entries"]] == ["gig.mp4"]
            await call(ann, "scan_library", folder="")
            [asset] = (await call(ann, "list_assets"))["assets"]
            await call(ann, "create_timeline", name="reel")
            await call(ann, "add_clip_to_timeline", name="reel", video="gig.mp4")
        async with world.client(bob_key) as bob:
            assert (await call(bob, "list_videos"))["entries"] == []
            assert (await call(bob, "list_assets"))["assets"] == []
            assert (await call(bob, "list_timelines"))["projects"] == []
            assert error_of(await call_error(bob, "list_segments", video="gig.mp4"))["code"] == "source.not_found"
            assert (
                error_of(await call_error(bob, "get_upload", upload_id=started["upload_id"]))["code"]
                == "upload.not_found"
            )
    assert asset["path"] == "gig.mp4"
    # the same project through the HTTP API of the same account
    assert world.browser("ann").get(f"{API}/compose/projects").json()["projects"] == ["reel"]


async def test_render_on_a_worker_then_download_by_presigned_url(hosted_app, idp, clip_bytes, pg_pool):
    """The whole agent flow of docs/hosted/agents.md: upload, edit, queue a render, wait, download, all by URL."""
    from split_video.identity import Principal
    from split_video.job_specs import WorkerEnv
    from split_video.job_worker import JobWorker, WorkerConfig
    from split_video.postgres_jobs import JobClaims

    provider = hosted_app.state.stores

    def env_for(tenant):
        who = Principal(id=tenant, kind="user")
        return WorkerEnv(tenant, provider.media_store(who), provider.project_store(who))

    worker = JobWorker(
        JobClaims(pg_pool, "test-worker"),
        env_for,
        WorkerConfig(kinds=("render",), heartbeat_interval=0.1, poll_interval=0.05),
    )
    stop = threading.Event()
    thread = threading.Thread(target=worker.run, args=(stop,), daemon=True)
    thread.start()
    log = []

    async def step(client, tool, /, **args):
        result = await call(client, tool, **args)
        log.append({"tool": tool, "arguments": args, "result": result})
        return result

    world = Assembled(hosted_app, idp)
    sha = hashlib.sha256(clip_bytes).hexdigest()
    try:
        async with world.serving(), world.client(world.key("ann")) as agent, world.client(world.key("bob")) as other:
            started = await step(agent, "start_upload", name="gig.mp4", size=len(clip_bytes), sha256=sha)
            urls = await step(agent, "get_upload_part_urls", upload_id=started["upload_id"], part_numbers=[1])
            part = urls["parts"][0]
            put = await anyio.to_thread.run_sync(
                lambda: httpx.put(part["url"], content=clip_bytes, headers=part["headers"], timeout=60)
            )
            assert put.status_code == 200
            await step(agent, "complete_upload", upload_id=started["upload_id"])
            await step(agent, "scan_library", folder="")
            await step(agent, "create_timeline", name="reel")
            await step(agent, "add_clip_to_timeline", name="reel", video="gig.mp4")
            assert error_of(await call_error(agent, "render_timeline", name="reel"))["code"] == "render.use_queue"
            queued = await step(agent, "queue_renders", renders=[{"project": "reel", "output": "reel.mp4"}])
            job_id = queued["jobs"][0]["job_id"]
            early = error_of(await call_error(agent, "get_download_url", job_id=job_id))
            assert early["code"] in ("download.not_ready", "download.not_found")
            for _ in range(8):  # one call of 25 s replaces a polling loop; a few rounds guard a slow runner
                job = await step(agent, "get_job", job_id=job_id, wait_seconds=25)
                if job["state"] in ("done", "error", "cancelled"):
                    break
            assert job["state"] == "done", job
            link = await step(agent, "get_download_url", job_id=job_id, filename="My reel.mp4")
            got = await anyio.to_thread.run_sync(lambda: httpx.get(link["url"], timeout=60))
            assert got.status_code == 200 and len(got.content) == link["size"] > 1000
            assert got.content[4:8] == b"ftyp" and "My%20reel.mp4" in got.headers["content-disposition"]
            # another user cannot get the job's file, by job id or by name
            assert error_of(await call_error(other, "get_download_url", job_id=job_id))["code"]
            assert (
                error_of(await call_error(other, "get_download_url", media_id="reel.mp4"))["code"]
                == "download.not_found"
            )
            # usage: the upload's bytes and the render's minutes are credited to the key that did them
            for _ in range(50):  # the render's minutes are settled from the job event, a moment after `done`
                report = await call(agent, "get_usage", days=1)
                key = max(report["keys"], key=lambda k: k["requests"])
                if key["render_seconds"] > 0:
                    break
                await anyio.sleep(0.2)
        assert key["bytes_uploaded"] == len(clip_bytes) and key["render_seconds"] == pytest.approx(2.0, abs=0.1)
        assert key["requests"] > 10 and report["totals"]["bytes_uploaded"] == len(clip_bytes)
        http = world.browser("ann")
        assert http.get(f"{API}/usage", params={"days": 1}).json()["keys"][0]["bytes_uploaded"] == len(clip_bytes)
        assert http.get(f"{API}/downloads", params={"job_id": job_id}).json()["filename"] == "reel.mp4"
        assert http.get(f"{API}/jobs/{job_id}", params={"wait": 1}).json()["state"] == "done"
    finally:
        stop.set()
        thread.join(30)
    dump_transcript(log)


def dump_transcript(log):
    """How the example in docs/hosted/agents.md was captured: set SPLIT_VIDEO_DUMP_TRANSCRIPT to a file name."""
    target = os.environ.get("SPLIT_VIDEO_DUMP_TRANSCRIPT")
    if target:
        with open(target, "w") as out:
            json.dump(log, out, indent=1)
