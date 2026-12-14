"""Thumbnail candidates through the HTTP API, the CLI and MCP, with real ffmpeg (SPL-156)."""

import base64
import json
import subprocess

import pytest
from fastapi.testclient import TestClient
from mcp import Client
from typer.testing import CliRunner

from split_video import assets, timeline_service
from split_video.cli import app
from split_video.editor.app import create_app
from split_video.editor.schemas import StateParams
from split_video.local_media_store import LocalMediaStore
from split_video.local_store import LocalProjectStore
from split_video.mcp_server import create_server

DEFAULTS = StateParams(silence_threshold=-35.0, min_silence_duration=2.0, min_song_length=2.0, padding=0.15)
runner = CliRunner()
pytestmark = pytest.mark.filterwarnings("ignore")
CANDIDATE_KEYS = {"rank", "time", "score", "sharpness", "change", "width", "height", "bytes"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def workspace(tmp_path):
    for name, src in (("a", "testsrc2"), ("b", "rgbtestsrc")):
        cmd = ["ffmpeg", "-nostdin", "-y", "-v", "error", "-f", "lavfi", "-i", f"{src}=s=640x360:r=25:d=4"]
        assert subprocess.run([*cmd, "-pix_fmt", "yuv420p", str(tmp_path / f"{name}.mp4")], check=False).returncode == 0
    subprocess.run(
        ["ffmpeg", "-nostdin", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=duration=2", str(tmp_path / "s.mp3")],
        check=True,
    )
    store, media = LocalProjectStore(tmp_path.resolve()), LocalMediaStore(tmp_path.resolve())
    timeline_service.create_project(store, "show")
    timeline_service.add_clip(store, media, "show", "a.mp4")
    timeline_service.add_clip(store, media, "show", "b.mp4")
    return tmp_path


def _check(body, count):
    assert 1 <= len(body["candidates"]) <= count
    assert all(CANDIDATE_KEYS <= set(c) for c in body["candidates"])
    assert [c["rank"] for c in body["candidates"]] == list(range(1, len(body["candidates"]) + 1))
    assert {"samples", "rejected", "source", "duration", "start", "end", "format", "mime"} <= set(body)


def test_api_asset_project_and_video(workspace):
    client = TestClient(create_app(workspace, DEFAULTS))
    asset = assets.register_path(LocalMediaStore(workspace.resolve()), "a.mp4")
    r = client.get(f"/api/v1/assets/{asset.id}/thumbnail-candidates", params={"count": 3, "width": 320})
    assert r.status_code == 200, r.text
    body = r.json()
    _check(body, 3)
    image = client.get(body["candidates"][0]["frame_url"])  # the still is the existing frame route's
    assert image.status_code == 200 and image.content[:3] == b"\xff\xd8\xff"
    assert image.headers["x-frame-width"] == "320"

    r = client.get("/api/v1/compose/projects/show/thumbnail-candidates", params={"count": 2, "width": 320})
    assert r.status_code == 200, r.text
    body = r.json()
    _check(body, 2)
    assert body["project"] == "show" and body["duration"] == 8.0 and body["revision"] >= 1
    image = client.get(body["candidates"][0]["frame_url"])
    assert image.status_code == 200 and image.headers["x-preview-width"] == "320"

    r = client.get("/api/v1/project/thumbnail-candidates", params={"path": "a.mp4", "count": 2})
    assert r.status_code == 200, r.text
    assert client.get(r.json()["candidates"][0]["frame_url"]).status_code == 200


def test_api_errors(workspace):
    client = TestClient(create_app(workspace, DEFAULTS))
    media = LocalMediaStore(workspace.resolve())
    asset = assets.register_path(media, "a.mp4")
    song = assets.register_path(media, "s.mp3")
    base = f"/api/v1/assets/{asset.id}/thumbnail-candidates"
    assert client.get("/api/v1/assets/a_0000000000000000/thumbnail-candidates").status_code == 404
    assert client.get("/api/v1/compose/projects/nope/thumbnail-candidates").status_code == 404
    for bad in ({"count": 0}, {"format": "gif"}, {"source": "proxy"}, {"width": 1}):
        assert client.get(base, params=bad).status_code == 400, bad
    assert client.get(base, params={"end": 99}).status_code == 422
    assert client.get(f"/api/v1/assets/{song.id}/thumbnail-candidates").status_code == 422
    assert client.get("/api/v1/project/thumbnail-candidates", params={"path": "../x.mp4"}).status_code == 400


def test_cli_writes_the_stills_and_prints_the_same_shape(workspace, tmp_path):
    out = tmp_path / "stills"
    r = runner.invoke(
        app, ["thumbnails", "a.mp4", "--root", str(workspace), "--count", "2", "--width", "320", "--out", str(out)]
    )
    assert r.exit_code == 0, r.output
    body = json.loads(r.stdout)
    _check(body, 2)
    files = sorted(out.iterdir())
    assert len(files) == len(body["candidates"]) and all(f.read_bytes()[:3] == b"\xff\xd8\xff" for f in files)
    assert {c["path"] for c in body["candidates"]} == {str(f) for f in files}

    r = runner.invoke(
        app, ["thumbnails", "--project", "show", "--root", str(workspace), "--count", "2", "--out", str(tmp_path / "p")]
    )
    assert r.exit_code == 0, r.output
    assert json.loads(r.stdout)["project"] == "show"

    assert runner.invoke(app, ["thumbnails", "--root", str(workspace)]).exit_code != 0  # a target is needed
    bad = runner.invoke(app, ["thumbnails", "a.mp4", "--root", str(workspace), "--end", "99", "--out", str(out)])
    assert bad.exit_code == 1 and "past the end" in bad.output


@pytest.mark.anyio
async def test_mcp_returns_one_image_per_candidate_and_the_same_info(workspace):
    asset = assets.register_path(LocalMediaStore(workspace.resolve()), "a.mp4")
    async with Client(create_server(workspace)) as client:
        assert "suggest_thumbnails" in {t.name for t in (await client.list_tools()).tools}
        for args in ({"asset": asset.id}, {"name": "show"}, {"video": "a.mp4"}):
            result = await client.call_tool("suggest_thumbnails", {**args, "count": 3, "width": 320})
            assert not result.is_error, result.content
            images = [c for c in result.content if c.type == "image"]
            info = json.loads(next(c for c in result.content if c.type == "text").text)
            _check(info, 3)
            assert len(images) == len(info["candidates"])
            assert base64.b64decode(images[0].data)[:3] == b"\xff\xd8\xff"
        both = await client.call_tool("suggest_thumbnails", {"asset": asset.id, "name": "show"})
        assert both.is_error
        late = await client.call_tool("suggest_thumbnails", {"asset": asset.id, "end": 99})
        assert late.is_error and "past the end" in late.content[0].text
