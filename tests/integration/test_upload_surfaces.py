"""Resumable upload on all three surfaces (SPL-214): `/api/v1/uploads`, `split-video upload` and the MCP `*_upload`
tools return the same JSON for the same state. S3 is moto's in-process server (and the real one in the CI job)."""

import hashlib
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from mcp import Client
from mcp_http import call_error, error_of
from typer.testing import CliRunner

from split_video import resumable_upload as ru
from split_video.cli import app
from split_video.editor.app import create_app
from split_video.editor.schemas import StateParams
from split_video.mcp_server import create_server
from split_video.store import InMemoryProjectStore

DEFAULTS = StateParams(silence_threshold=-35.0, min_silence_duration=2.0, min_song_length=2.0, padding=0.15)
runner = CliRunner()


@pytest.fixture(params=["s3-moto", "s3-real"])
def world(request, tmp_path, s3_area, monkeypatch):
    """(S3 store, the same bucket as environment variables for the CLI, a workspace folder for the local parts)."""
    from split_video.s3_media_store import S3MediaStore

    client, bucket, prefix = s3_area(request.param)
    endpoint = client.meta.endpoint_url
    creds = client._request_signer._credentials.get_frozen_credentials()
    for key, value in {
        "SPLIT_VIDEO_S3_BUCKET": bucket,
        "SPLIT_VIDEO_S3_PREFIX": prefix,
        "SPLIT_VIDEO_S3_ENDPOINT_URL": endpoint,
        "SPLIT_VIDEO_S3_ACCESS_KEY_ID": creds.access_key,
        "SPLIT_VIDEO_S3_SECRET_ACCESS_KEY": creds.secret_key,
    }.items():
        monkeypatch.setenv(key, value)
    return S3MediaStore(client, bucket, prefix), tmp_path


@pytest.fixture
def clip(tmp_path_factory):
    import subprocess

    path = tmp_path_factory.mktemp("c") / "gig.mp4"
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10:duration=2"]
    cmd += ["-f", "lavfi", "-i", "sine=duration=2", "-shortest", "-pix_fmt", "yuv420p", str(path)]
    try:
        subprocess.run(cmd, check=True, timeout=60, capture_output=True)
    except (FileNotFoundError, subprocess.CalledProcessError) as exc:
        pytest.skip(f"ffmpeg could not make a test clip: {exc}")
    return path


def cli(*args):
    result = runner.invoke(app, [str(a) for a in args])
    return result, (json.loads(result.stdout) if result.stdout.strip().startswith("{") else None)


def scrub(parts):
    """Presigned URLs carry a signature that depends on the second they were made in."""
    return [{k: v for k, v in p.items() if k != "url"} for p in parts]


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_the_same_json_on_the_api_the_cli_and_mcp(world, clip, anyio_backend):
    media, workspace = world
    data = clip.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    api = TestClient(create_app(workspace, DEFAULTS, store=InMemoryProjectStore(), media=media))

    # start over HTTP; the part is sent to the object store, not to the API
    started = api.post("/api/v1/uploads", json={"name": "gig.mp4", "size": len(data), "sha256": digest})
    assert started.status_code == 201, started.text
    state = started.json()
    assert state["status"] == "uploading" and state["part_count"] == 1 and state["media_id"] == "gig.mp4"
    upload_id = state["upload_id"]

    # the state, as read over HTTP, from the CLI and over MCP
    http_state = api.get(f"/api/v1/uploads/{upload_id}").json()
    result, cli_state = cli("upload", "status", upload_id, "--root", workspace)
    assert result.exit_code == 0, result.output
    async with Client(create_server(workspace, media=media)) as mcp:
        tools = {t.name for t in (await mcp.list_tools()).tools}
        assert {"start_upload", "get_upload", "get_upload_part_urls", "complete_upload", "abort_upload"} <= tools
        mcp_state = (await mcp.call_tool("get_upload", {"upload_id": upload_id})).structured_content
        assert http_state == cli_state == mcp_state == {**state}

        # part URLs: the same on all three (apart from the signature in the URL)
        http_parts = api.post(f"/api/v1/uploads/{upload_id}/parts", json={"part_numbers": [1]}).json()
        _, cli_parts = cli("upload", "parts", upload_id, "--part", 1, "--root", workspace)
        mcp_parts = (
            await mcp.call_tool("get_upload_part_urls", {"upload_id": upload_id, "part_numbers": [1]})
        ).structured_content
        assert scrub(http_parts["parts"]) == scrub(cli_parts["parts"]) == scrub(mcp_parts["parts"])
        part = http_parts["parts"][0]
        async with httpx.AsyncClient(timeout=60) as sender:
            assert (await sender.put(part["url"], content=data)).status_code == 200

        # complete over MCP; the others read the same finished state
        done = (await mcp.call_tool("complete_upload", {"upload_id": upload_id})).structured_content
    assert done["status"] == "complete" and done["media_id"] == "gig.mp4"
    assert api.get(f"/api/v1/uploads/{upload_id}").json() == done
    assert cli("upload", "status", upload_id, "--root", workspace)[1] == done
    assert api.post(f"/api/v1/uploads/{upload_id}/complete").json() == done

    # the same file again is accepted at once, with the same shape, on every surface
    again_http = api.post("/api/v1/uploads", json={"name": "x.mp4", "size": len(data), "sha256": digest}).json()
    _, again_cli = cli("upload", "start", "x.mp4", "--size", len(data), "--sha256", digest, "--root", workspace)
    async with Client(create_server(workspace, media=media)) as mcp:
        again_mcp = (
            await mcp.call_tool("start_upload", {"name": "x.mp4", "size": len(data), "sha256": digest})
        ).structured_content
    assert again_http == again_cli == again_mcp
    assert again_http["deduplicated"] is True and again_http["status"] == "complete"


def test_errors_carry_the_catalogue_code_and_status_on_http_and_the_cli(world, clip):
    media, workspace = world
    api = TestClient(create_app(workspace, DEFAULTS, store=InMemoryProjectStore(), media=media))
    big = api.post("/api/v1/uploads", json={"name": "a.mp4", "size": ru.MAX_BYTES + 1, "sha256": "a" * 64})
    assert big.status_code == 413 and big.json()["code"] == "upload.too_large" and big.json()["fix"]
    assert api.get("/api/v1/uploads/nothing-here-123").status_code == 404
    bad = api.post("/api/v1/uploads", json={"name": "a.mp4", "size": 5, "sha256": "nope"})
    assert bad.status_code == 400 and bad.json()["code"] == "upload.invalid_hash"
    missing = api.post("/api/v1/uploads", json={"name": "a.mp4"})
    assert missing.status_code == 422 and missing.json()["code"] == "request.invalid"

    result, _ = cli("--json-errors", "upload", "start", "a.mp4", "--size", 5, "--sha256", "nope", "--root", workspace)
    assert result.exit_code == 1 and "upload.invalid_hash" in result.output


def test_a_local_workspace_answers_501_with_what_to_do(tmp_path, monkeypatch):
    for key in ("SPLIT_VIDEO_S3_BUCKET",):
        monkeypatch.delenv(key, raising=False)
    api = TestClient(create_app(tmp_path, DEFAULTS))
    response = api.post("/api/v1/uploads", json={"name": "a.mp4", "size": 5, "sha256": "a" * 64})
    assert response.status_code == 501 and response.json()["code"] == "upload.unsupported_backend"
    result, _ = cli("upload", "status", "some-upload-id", "--root", tmp_path)
    assert result.exit_code == 1 and "upload.unsupported_backend" in result.output


def test_cli_put_uploads_a_file_and_resumes_by_sending_nothing_twice(world, clip):
    media, workspace = world
    result, done = cli("upload", "put", clip, "--root", workspace)
    assert result.exit_code == 0, result.output
    assert done["status"] == "complete" and done["media_id"] == "gig.mp4" and not done["deduplicated"]
    with media.open_read("gig.mp4") as f:
        assert f.read() == clip.read_bytes()
    result, again = cli("upload", "put", clip, "--root", workspace)
    assert result.exit_code == 0 and again["deduplicated"] is True and again["media_id"] == "gig.mp4"


class Full:
    def __init__(self, fraction):
        self.fraction = fraction

    def used_fraction(self):
        return self.fraction


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_a_full_service_is_503_with_retry_after_and_the_code_on_http_cli_and_mcp(world, clip, anyio_backend):
    from split_video.admission import UploadAdmission
    from split_video.upload_guard import UploadGuard

    media, workspace = world
    data = clip.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    media.upload_guard = UploadGuard(admission=UploadAdmission(Full(0.9)))
    api = TestClient(create_app(workspace, DEFAULTS, store=InMemoryProjectStore(), media=media))
    refused = api.post("/api/v1/uploads", json={"name": "gig.mp4", "size": len(data), "sha256": digest})
    assert refused.status_code == 503 and refused.headers["retry-after"] == "300"
    body = refused.json()
    assert body["code"] == "capacity.full" and body["fix"] and body["details"]["threshold_percent"] == 85.0
    async with Client(create_server(workspace, media=media)) as mcp:
        text = await call_error(mcp, "start_upload", name="gig.mp4", size=len(data), sha256=digest)
    assert error_of(text)["code"] == "capacity.full"
    assert not media.exists("gig.mp4")  # nothing was started

    # once there is room the same request goes through, and a deduplicated file never asked in the first place
    media.upload_guard = UploadGuard(admission=UploadAdmission(Full(0.5)))
    started = api.post("/api/v1/uploads", json={"name": "gig.mp4", "size": len(data), "sha256": digest})
    assert started.status_code == 201
    part = api.post(f"/api/v1/uploads/{started.json()['upload_id']}/parts", json={"part_numbers": [1]}).json()["parts"][
        0
    ]
    async with httpx.AsyncClient(timeout=60) as sender:
        assert (await sender.put(part["url"], content=data)).status_code == 200
    assert api.post(f"/api/v1/uploads/{started.json()['upload_id']}/complete").json()["status"] == "complete"
    media.upload_guard = UploadGuard(admission=UploadAdmission(Full(0.99)))
    again = api.post("/api/v1/uploads", json={"name": "x.mp4", "size": len(data), "sha256": digest})
    assert again.status_code == 201 and again.json()["deduplicated"] is True  # a file already stored takes no room
