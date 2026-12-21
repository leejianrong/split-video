"""Batch export mode `clips` of a screen recording with a camera tile: stacked layout, or a warning (SPL-189).
Real ffmpeg on the local stores; HTTP, CLI and MCP return the same decisions (`layout`, `camera`, `warnings`)."""

import json
import shutil
import subprocess
import time

import anyio
import numpy as np
import pytest
from fastapi.testclient import TestClient
from mcp import Client
from typer.testing import CliRunner

from split_video import assets
from split_video.cli import app
from split_video.editor.app import create_app
from split_video.editor.schemas import StateParams
from split_video.ffmpeg import probe_media
from split_video.jobs import InProcessJobQueue
from split_video.local_media_store import LocalMediaStore
from split_video.mcp_server import create_server

pytestmark = [pytest.mark.anyio, pytest.mark.filterwarnings("ignore"), pytest.mark.timeout(240)]
DEFAULTS = StateParams(silence_threshold=-35.0, min_silence_duration=2.0, min_song_length=2.0, padding=0.15)
RUNNER = CliRunner()
CLIPS = [{"start": 1.0, "end": 3.0, "title": "Stacked"}]
BOX = {"x": 0.75, "y": 0.6667, "w": 0.25, "h": 0.3333}


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _ffmpeg(*args):
    result = subprocess.run(
        ["ffmpeg", "-nostdin", "-y", "-loglevel", "error", *args], capture_output=True, check=False, timeout=90
    )
    assert result.returncode == 0, result.stderr.decode()


def _make(path, graph):
    _ffmpeg("-f", "lavfi", "-i", graph, "-f", "lavfi", "-i", "sine=duration=5", "-shortest",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path))  # fmt: skip


@pytest.fixture(scope="module")
def sources(tmp_path_factory):
    folder = tmp_path_factory.mktemp("clips-src")
    _make(
        folder / "screen.mp4",
        "color=c=red:size=640x360:rate=10:duration=5,drawbox=x='mod(t*90,560)':y=100:w=40:h=40:color=white:t=fill,"
        "drawbox=x=476:y=236:w=164:h=124:color=white:t=fill,drawbox=x=480:y=240:w=160:h=120:color=blue:t=fill",
    )
    _make(
        folder / "plain.mp4",
        "color=c=red:size=640x360:rate=10:duration=5,drawbox=x='mod(t*90,560)':y=100:w=40:h=40:color=white:t=fill",
    )
    return folder


@pytest.fixture
def ws(sources, tmp_path):
    for name in ("screen.mp4", "plain.mp4"):
        shutil.copy(sources / name, tmp_path / name)
    media = LocalMediaStore(tmp_path)
    for name in ("screen.mp4", "plain.mp4"):
        assets.register_path(media, name)
    return tmp_path


def _poll(client, batch_id):
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        status = client.get(f"/api/v1/compose/render-queue/{batch_id}").json()
        if status["finished"]:
            return status
        time.sleep(0.1)
    raise AssertionError("export did not finish")


def _decisions(status):
    return {k: status[k] for k in ("mode", "layout", "camera", "warnings")}


def _pixels(path, t=1.0):
    info = probe_media(path)
    out = subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-ss", f"{t}", "-i", str(path), "-frames:v", "1",
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True, check=True, timeout=60,
    ).stdout  # fmt: skip
    return np.frombuffer(out, dtype=np.uint8).reshape(info.height, info.width, 3)


def _check_stacked(ws, folder="screen_shorts"):
    out = ws / folder / "stacked.mp4"
    info = probe_media(out)
    assert (info.width, info.height) == (1080, 1920) and info.has_audio
    frame = _pixels(out)
    top, bottom = frame[100:700], frame[1500:1900]  # the screen is red, the camera blue
    assert (top[..., 0] > 150).mean() > 0.8 and (top[..., 2] < 100).mean() > 0.8
    assert (bottom[..., 2] > 150).mean() > 0.8 and (bottom[..., 0] < 100).mean() > 0.8


def _check_stacked_decisions(status):
    assert status["layout"] == "stacked" and status["warnings"] == []
    for key, want in BOX.items():
        assert abs(status["camera"][key] - want) < 0.03, status["camera"]


def test_http_clips_are_stacked_when_a_camera_is_found_and_warn_when_not(ws):
    with TestClient(create_app(ws, DEFAULTS, render_concurrency=2)) as client:
        body = {"mode": "clips", "video": "screen.mp4", "clips": CLIPS}
        stacked = client.post("/api/v1/compose/export", json=body)
        assert stacked.status_code == 200, stacked.text
        _check_stacked_decisions(stacked.json())
        assert _poll(client, stacked.json()["batch_id"])["counts"]["done"] == 1
        _check_stacked(ws)

        hinted = client.post(
            "/api/v1/compose/export",
            json={**body, "output_dir": "hinted", "camera": {"corner": "bottom-right", "width": 0.25}},
        )
        _check_stacked_decisions(hinted.json())
        explicit = client.post("/api/v1/compose/export", json={**body, "output_dir": "given", "camera": BOX}).json()
        assert explicit["layout"] == "stacked" and explicit["camera"] == pytest.approx(BOX, abs=1e-3)
        for batch in (hinted.json(), explicit):
            assert _poll(client, batch["batch_id"])["counts"]["done"] == 1
        _check_stacked(ws, "hinted")

        plain = client.post("/api/v1/compose/export", json={**body, "video": "plain.mp4"}).json()
        assert (plain["layout"], plain["camera"]) == ("crop", None)
        assert [w["code"] for w in plain["warnings"]] == ["export.camera_not_found"]
        assert "unreadable" in plain["warnings"][0]["message"] and plain["warnings"][0]["fix"]
        assert _poll(client, plain["batch_id"])["counts"]["done"] == 1

        for bad in ({"x": 0.5}, {"corner": "middle"}):
            assert client.post("/api/v1/compose/export", json={**body, "camera": bad}).status_code == 422


def test_cli_returns_the_same_decisions(ws):
    base = ["compose", "export", "--root", str(ws), "--json", "clips", "--clips", "-"]
    stacked = RUNNER.invoke(app, [*base, "--video", "screen.mp4"], input=json.dumps(CLIPS))
    assert stacked.exit_code == 0, stacked.output
    status = json.loads(stacked.output)
    assert status["mode"] == "clips" and status["counts"]["done"] == 1
    _check_stacked_decisions(status)
    _check_stacked(ws)
    plain = RUNNER.invoke(
        app,
        [*base, "--video", "plain.mp4", "--camera-corner", "top-left", "--camera-width", "0.2"],
        input=json.dumps(CLIPS),
    )
    assert plain.exit_code == 0, plain.output
    got = json.loads(plain.output)
    assert (got["layout"], got["camera"]) == ("crop", None) and got["warnings"][0]["code"] == "export.camera_not_found"
    text = RUNNER.invoke(
        app, [*base.copy()[:3], str(ws), "clips", "--clips", "-", "--video", "plain.mp4", "--overwrite"],
        input=json.dumps(CLIPS),
    )  # fmt: skip
    assert text.exit_code == 0 and "export.camera_not_found" in text.output
    both = RUNNER.invoke(
        app, [*base, "--video", "screen.mp4", "--camera-region", "0.7,0.6,0.3,0.4", "--camera-corner", "top-left"],
        input=json.dumps(CLIPS),
    )  # fmt: skip
    assert both.exit_code == 1


async def test_mcp_returns_the_same_decisions(ws):
    jobs = InProcessJobQueue(max_workers=3, kind_limits={"render": 2})
    async with Client(create_server(ws, jobs=jobs)) as mcp:
        started = await mcp.call_tool("export_project", {"mode": "clips", "video": "screen.mp4", "clips": CLIPS})
        assert not started.is_error, started.content
        status = started.structured_content
        _check_stacked_decisions(status)
        deadline = time.monotonic() + 120
        while not status["finished"] and time.monotonic() < deadline:
            await anyio.sleep(0.1)
            status = (await mcp.call_tool("render_queue_status", {"batch_id": status["batch_id"]})).structured_content
        assert status["counts"]["done"] == 1
        _check_stacked(ws)
        plain = await mcp.call_tool("export_project", {"mode": "clips", "video": "plain.mp4", "clips": CLIPS})
        assert plain.structured_content["warnings"][0]["code"] == "export.camera_not_found"
        bad = await mcp.call_tool(
            "export_project", {"mode": "clips", "video": "screen.mp4", "clips": CLIPS, "camera": {"x": 0.5}}
        )
        assert bad.is_error and "export.invalid" in bad.content[0].text


def _check_none(status):
    assert (status["layout"], status["camera"], status["warnings"]) == ("crop", None, [])


async def test_camera_none_centre_crops_without_detection_or_warning_on_every_surface(ws):
    with TestClient(create_app(ws, DEFAULTS, render_concurrency=2)) as client:
        body = {"mode": "clips", "video": "screen.mp4", "clips": CLIPS, "camera": "none"}
        http = client.post("/api/v1/compose/export", json=body)
        assert http.status_code == 200, http.text
        _check_none(http.json())
        assert _poll(client, http.json()["batch_id"])["counts"]["done"] == 1
        assert client.post("/api/v1/compose/export", json={**body, "camera": "off"}).status_code == 422
    base = ["compose", "export", "--root", str(ws), "--json", "clips", "--clips", "-", "--video", "screen.mp4"]
    cli = RUNNER.invoke(app, [*base, "--no-camera", "--overwrite"], input=json.dumps(CLIPS))
    assert cli.exit_code == 0, cli.output
    cli_status = json.loads(cli.output)
    _check_none(cli_status)
    clash = RUNNER.invoke(app, [*base, "--no-camera", "--camera-corner", "top-left"], input=json.dumps(CLIPS))
    assert clash.exit_code == 1
    jobs = InProcessJobQueue(max_workers=3, kind_limits={"render": 2})
    async with Client(create_server(ws, jobs=jobs)) as mcp:
        out = await mcp.call_tool(
            "export_project",
            {"mode": "clips", "video": "screen.mp4", "clips": CLIPS, "camera": "none", "overwrite": True},
        )
        assert not out.is_error, out.content
        _check_none(out.structured_content)
        assert {k: out.structured_content[k] for k in ("mode", "layout", "camera", "warnings")} == {
            k: cli_status[k] for k in ("mode", "layout", "camera", "warnings")
        }
