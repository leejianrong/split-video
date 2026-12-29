"""MCP over streamable HTTP in the hosted app (SPL-224): bearer keys, scopes per tool, a private workspace per user.

The official MCP client talks to the app in process (no sockets). Stores are in-memory per account; keys and sessions go
through the fake OIDC provider.
"""

import json
import threading
import time
from pathlib import Path

import pytest
from mcp import Client
from mcp_http import URL, McpWorld, call, call_error, error_of

from split_video.mcp_hosted import RENDER_TOOLS
from split_video.mcp_server import create_server
from split_video.store import InMemoryProjectStore

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def world(tmp_path, hosted, idp):
    return McpWorld(tmp_path, hosted, idp)


async def test_no_credentials_or_a_bad_key_is_401_and_a_cookie_is_not_enough(world):
    ann = world.browser("ann")  # signed in: has a session cookie, which MCP must not accept
    async with world.serving(), world.raw() as http:
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        for extra in ({}, {"Authorization": "Bearer svk_00000000_nope"}, {"Authorization": "Basic Zm9vOmJhcg=="}):
            response = await http.post(URL, json=body, headers={**headers, **extra})
            assert response.status_code == 401, extra
            assert response.headers["www-authenticate"].startswith("Bearer")
        cookies = {name: value for name, value in ann.cookies.items()}
        response = await http.post(URL, json=body, headers=headers, cookies=cookies)
        assert response.status_code == 401


async def test_a_full_key_sees_every_tool_the_stdio_server_has(world, tmp_path):
    key = world.key("ann")
    async with world.serving(), world.client(key) as client:
        hosted = {t.name for t in (await client.list_tools()).tools}
    from mcp import Client

    async with Client(create_server(tmp_path)) as local:
        stdio = {t.name for t in (await local.list_tools()).tools}
    assert hosted == stdio and RENDER_TOOLS <= hosted


async def test_scopes_decide_which_tools_exist_and_can_be_called(world):
    read, write = world.key("ann", ["read"], "ro"), world.key("ann", ["read", "write"], "rw")
    async with world.serving():
        async with world.client(read) as client:
            names = {t.name for t in (await client.list_tools()).tools}
            assert "list_videos" in names and "create_timeline" not in names and "render_timeline" not in names
            refused = error_of(await call_error(client, "create_timeline", name="reel"))
            assert refused["code"] == "auth.insufficient_scope" and refused["details"]["needs"] == "write"
            assert (await call(client, "list_timelines"))["projects"] == []
        async with world.client(write) as client:
            names = {t.name for t in (await client.list_tools()).tools}
            assert "create_timeline" in names and not RENDER_TOOLS & names
            await call(client, "create_timeline", name="reel")
            refused = error_of(await call_error(client, "render_timeline", name="reel"))
            assert refused["code"] == "auth.insufficient_scope" and refused["details"]["needs"] == "render"


async def test_two_users_share_nothing(world):
    world.add_media("ann", "ann-secret-gig.mp4")
    ann_key, bob_key = world.key("ann"), world.key("bob")
    async with world.serving():
        async with world.client(ann_key) as ann:
            assert [e["path"] for e in (await call(ann, "list_videos"))["entries"]] == ["ann-secret-gig.mp4"]
            await call(ann, "create_timeline", name="ann-secret-reel")
            await call(ann, "scan_library", folder="")
            assert (await call(ann, "list_assets"))["assets"]
        world.jobs_ann = world.jobs.record_done(
            "analysis", result={"note": "ann-secret"}, owner=world.browser("ann").account_id
        )
        async with world.client(bob_key) as bob:
            assert (await call(bob, "list_videos"))["entries"] == []
            assert (await call(bob, "list_timelines"))["projects"] == []
            assert (await call(bob, "list_assets"))["assets"] == []
            text = await call_error(bob, "get_job", job_id=world.jobs_ann)
            assert "ann-secret" not in text, text
            assert error_of(text)["code"]
            text = await call_error(bob, "show_timeline", name="ann-secret-reel")
            assert "ann-secret" not in text.replace("ann-secret-reel", "")
        async with world.client(ann_key) as ann:
            job = await call(ann, "get_job", job_id=world.jobs_ann)
            assert job["state"] == "done" and job["result"] == {"note": "ann-secret"}


async def test_paths_cannot_leave_the_users_workspace(world):
    world.add_media("ann", "gig.mp4")
    async with world.serving(), world.client(world.key("bob")) as bob:
        for directory in ("..", "../ann", "a/../..", "/etc"):
            result = await bob.call_tool("list_videos", {"directory": directory})
            assert result.is_error, directory
        # an absolute path is just a name inside bob's own, empty, workspace
        assert "gig.mp4" not in json.dumps(await call(bob, "list_videos", directory=""))
        text = await call_error(bob, "list_segments", video="/home/jian/anything.mp4")
        assert error_of(text)["code"]


async def test_results_are_the_same_json_as_the_stdio_server_gives(world):
    world.add_media("ann", "gig.mp4")
    account = world.browser("ann").account_id
    stdio = create_server(Path("."), world.projects.setdefault(account, InMemoryProjectStore()), world.media[account])
    async with world.serving(), world.client(world.key("ann")) as remote, Client(stdio) as local:
        await call(remote, "create_timeline", name="reel")
        await call(remote, "scan_library", folder="")
        for tool, args in (
            ("list_videos", {}),
            ("list_timelines", {}),
            ("list_assets", {}),
            ("show_timeline", {"name": "reel"}),
            ("list_export_presets", {}),
        ):
            a = (await remote.call_tool(tool, args)).structured_content
            b = (await local.call_tool(tool, args)).structured_content
            assert a == b and a, tool


async def test_revoking_a_key_ends_its_mcp_access(world):
    secret = world.key("ann")
    key_id = world.browser("ann").get("/api/v1/auth/keys").json()["keys"][0]["id"]
    async with world.serving():
        async with world.client(secret) as client:
            await call(client, "list_timelines")
        assert world.browser("ann").delete(f"/api/v1/auth/keys/{key_id}").status_code in (200, 204)
        async with world.raw() as http:
            response = await http.post(
                URL,
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                headers={"Authorization": f"Bearer {secret}", "Accept": "application/json, text/event-stream"},
            )
            assert response.status_code == 401


def test_the_raw_body_upload_is_refused_on_a_hosted_server(world):
    ann = world.browser("ann")
    response = ann.post("/api/v1/assets/upload", params={"name": "gig.mp4"}, content=b"x" * 100)
    assert response.status_code == 403 and response.json()["code"] == "upload.use_resumable"
    assert ann.post("/api/v1/uploads", json={"name": "gig.mp4", "size": 1, "sha256": "0" * 64}).status_code != 403


async def test_queued_renders_belong_to_the_caller_and_render_timeline_is_refused(world):
    world.add_media("ann", "gig.mp4")
    async with world.serving():
        async with world.client(world.key("ann")) as ann:
            await call(ann, "scan_library", folder="")
            await call(ann, "create_timeline", name="reel")
            await call(ann, "add_clip_to_timeline", name="reel", video="gig.mp4")
            assert error_of(await call_error(ann, "render_timeline", name="reel"))["code"] == "render.use_queue"
            queued = await call(ann, "queue_renders", renders=[{"project": "reel", "output": "reel.mp4"}])
            batch = queued["batch_id"]
            assert [j["output"] for j in (await call(ann, "render_queue_status", batch_id=batch))["jobs"]] == [
                "reel.mp4"
            ]
        async with world.client(world.key("bob")) as bob:
            assert (await call(bob, "render_queue_status"))["total"] == 0
            assert error_of(await call_error(bob, "render_queue_status", batch_id=batch))["code"] == "job.unknown"
            assert error_of(await call_error(bob, "cancel_renders", batch_id=batch))["code"] == "job.unknown"


async def test_download_urls_are_a_read_tool_and_take_exactly_one_target(world):
    async with world.serving(), world.client(world.key("ann", ["read"], "ro")) as ann:
        assert "get_download_url" in {t.name for t in (await ann.list_tools()).tools}
        assert error_of(await call_error(ann, "get_download_url"))["code"] == "request.invalid"
        both = await call_error(ann, "get_download_url", job_id="x", media_id="y")
        assert error_of(both)["code"] == "request.invalid"
        assert error_of(await call_error(ann, "get_download_url", job_id="nope"))["code"] == "job.unknown"


async def test_get_job_can_wait_for_the_job_to_finish(world):
    mine = world.jobs.record_done("analysis", result={"n": 1}, owner=world.browser("ann").account_id)
    started = threading.Event()
    release = threading.Event()

    def work(ctx):
        started.set()
        release.wait(10)
        return {"ok": True}

    slow = world.jobs.submit("analysis", work, owner=world.browser("ann").account_id)
    started.wait(5)
    async with world.serving(), world.client(world.key("ann")) as ann:
        t0 = time.monotonic()
        waited = await call(ann, "get_job", job_id=slow, wait_seconds=0.3)
        assert waited["state"] == "running" and 0.25 < time.monotonic() - t0 < 5  # it waited, then answered as it was
        threading.Timer(0.2, release.set).start()
        done = await call(ann, "get_job", job_id=slow, wait_seconds=10)
        assert done["state"] == "done" and done["result"] == {"ok": True}
        assert (await call(ann, "get_job", job_id=mine, wait_seconds=10))["state"] == "done"  # already done: at once
    http = world.browser("ann")
    assert http.get(f"/api/v1/jobs/{slow}", params={"wait": 1}).json()["state"] == "done"
    assert http.get(f"/api/v1/jobs/{slow}", params={"wait": 99}).status_code == 422
    assert world.browser("bob").get(f"/api/v1/jobs/{slow}", params={"wait": 1}).status_code == 404
