"""Clip speed (SPL-121) is the same on every surface: the HTTP properties route, `compose set --speed`, the MCP tool and
the `set_clip_properties` op all set it, and each reports the clip with the same `speed` and sped-up `duration`."""

import json
import subprocess

import pytest
from fastapi.testclient import TestClient
from mcp import Client
from typer.testing import CliRunner

from split_video.cli import app as cli_app
from split_video.editor.app import create_app
from split_video.editor.schemas import StateParams
from split_video.mcp_server import create_server

pytestmark = pytest.mark.anyio

DEFAULTS = StateParams(silence_threshold=-35.0, min_silence_duration=2.0, min_song_length=2.0, padding=0.15)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def root(tmp_path):
    cmd = [
        "ffmpeg", "-nostdin", "-y", "-f", "lavfi", "-i", "color=c=red:size=320x240:rate=25:duration=6",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=6", "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-c:a", "aac", str(tmp_path / "a.mp4"),
    ]  # fmt: skip
    assert subprocess.run(cmd, capture_output=True, check=False, timeout=120).returncode == 0
    return tmp_path


def _clip(body):
    return body["tracks"][0]["clips"][0]


def test_http_sets_speed_and_validates_it(root):
    client = TestClient(create_app(root, DEFAULTS))
    base = "/api/v1/compose/projects/show"
    assert client.post("/api/v1/compose/projects", json={"name": "show"}).status_code == 200
    clip = _clip(client.post(f"{base}/clips", json={"path": "a.mp4"}).json())
    body = client.patch(f"{base}/clips/{clip['id']}/properties", json={"speed": 2}).json()
    assert (_clip(body)["speed"], _clip(body)["duration"]) == (2, pytest.approx(clip["duration"] / 2))
    assert body["duration"] == pytest.approx(clip["duration"] / 2)
    assert client.patch(f"{base}/clips/{clip['id']}/properties", json={"speed": 5}).status_code == 422


def test_cli_sets_speed(root):
    runner, r = CliRunner(), ["--root", str(root), "--json"]

    def run(*args):
        result = runner.invoke(cli_app, ["compose", *[str(a) for a in args], *r])
        assert result.exit_code == 0, result.output
        return json.loads(result.output)

    run("new", "show")
    before = _clip(run("add-clip", "show", "a.mp4", "--out", 6))
    after = _clip(run("set", "show", 1, "--speed", 3))
    assert (after["speed"], after["duration"], after["out_point"]) == (3, 2, before["out_point"])
    bad = runner.invoke(cli_app, ["compose", "set", "show", "1", "--speed", "9", *r])
    assert bad.exit_code != 0


async def test_mcp_sets_speed(root):
    async with Client(create_server(root)) as client:
        await client.call_tool("create_timeline", {"name": "show"})
        await client.call_tool("add_clip_to_timeline", {"name": "show", "video": "a.mp4", "out_point": 6})
        result = await client.call_tool("set_timeline_clip", {"name": "show", "clip": 1, "speed": 0.5})
        assert not result.is_error, result.content
        clip = _clip(result.structured_content)
        assert (clip["speed"], clip["duration"]) == (0.5, 12)
