"""Overlay-region proposal (SPL-169) and the stacked 9:16 layout (SPL-159), with real ffmpeg.

The source is a 640x360 "screen recording": a red screen with a small moving white square, and a webcam box baked
into the bottom-right corner (160x120, blue with a white border). Every ffmpeg call has a hard timeout via pytest's
per-test limit and `-nostdin`.
"""

import json
import subprocess
from dataclasses import replace

import numpy as np
import pytest
from fastapi.testclient import TestClient
from mcp import Client
from typer.testing import CliRunner

from split_video import assets, edit_ops, presets, reframe, timeline_service
from split_video.cli import app
from split_video.editor.app import create_app
from split_video.editor.schemas import StateParams
from split_video.ffmpeg import probe_media
from split_video.local_media_store import LocalMediaStore
from split_video.local_store import LocalProjectStore
from split_video.mcp_server import create_server

DEFAULTS = StateParams(silence_threshold=-35.0, min_silence_duration=2.0, min_song_length=2.0, padding=0.15)
runner = CliRunner()
pytestmark = [pytest.mark.filterwarnings("ignore"), pytest.mark.timeout(120)]
BOX = {"x": 0.75, "y": 0.6667, "w": 0.25, "h": 0.3333}


def _ffmpeg(*args):
    result = subprocess.run(
        ["ffmpeg", "-nostdin", "-y", "-loglevel", "error", *args], capture_output=True, check=False, timeout=90
    )
    assert result.returncode == 0, result.stderr.decode()


@pytest.fixture(scope="module")
def source(tmp_path_factory):
    path = tmp_path_factory.mktemp("composite") / "composite.mp4"
    graph = (
        "color=c=red:size=640x360:rate=10:duration=6,"
        "drawbox=x='mod(t*90,560)':y=100:w=40:h=40:color=white:t=fill,"
        "drawbox=x=476:y=236:w=164:h=124:color=white:t=fill,"  # the webcam's white border
        "drawbox=x=480:y=240:w=160:h=120:color=blue:t=fill"  # the camera picture
    )
    _ffmpeg("-f", "lavfi", "-i", graph, "-f", "lavfi", "-i", "sine=duration=6", "-shortest",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path))  # fmt: skip
    return path


@pytest.fixture
def workspace(tmp_path, source):
    root = tmp_path / "ws"
    root.mkdir()
    (root / "composite.mp4").write_bytes(source.read_bytes())
    _ffmpeg("-f", "lavfi", "-i", "sine=duration=2", str(root / "song.mp3"))
    return root


def _asset(root):
    media = LocalMediaStore(root.resolve())
    return media, assets.register_path(media, "composite.mp4")


def _check_found(result, asset_id):
    assert result["asset"] == asset_id and result["found"] is True and result["corner"] == "bottom-right"
    assert result["confidence"] >= 0.8 and len(result["times"]) == reframe.SAMPLES
    box = result["overlay"]
    for key, want in (("x", 0.75), ("y", 0.667), ("w", 0.25), ("h", 0.333)):
        assert abs(box[key] - want) < 0.03, (key, box)
    screen = result["screen_region"]  # the part beside the box: full height, left 75% (the larger of the two options)
    assert screen["x"] == 0.0 and screen["y"] == 0.0 and abs(screen["w"] - 0.75) < 0.03 and screen["h"] == 1.0
    assert {c["corner"] for c in result["evidence"]["corners"]} == set(reframe.CORNERS)
    assert "get_frame" in result["next"]


def test_engine_finds_the_webcam_corner(workspace):
    media, asset = _asset(workspace)
    _check_found(reframe.find_overlay_region(media, asset.id), asset.id)


def test_a_recording_without_an_overlay_is_found_false(tmp_path):
    root = tmp_path / "plain"
    root.mkdir()
    _ffmpeg("-f", "lavfi", "-i", "color=c=red:size=640x360:rate=10:duration=4,drawbox=x='mod(t*90,560)':y=100:w=40:h=40:color=white:t=fill",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(root / "plain.mp4"))  # fmt: skip
    media = LocalMediaStore(root.resolve())
    asset = assets.register_path(media, "plain.mp4")
    result = reframe.find_overlay_region(media, asset.id)
    assert result["found"] is False and result["overlay"] is None and result["screen_region"] is None
    assert "give the region yourself" in result["next"]


def test_bad_arguments_and_audio_only(workspace):
    media, asset = _asset(workspace)
    song = assets.register_path(media, "song.mp3")
    with pytest.raises(reframe.RegionError):
        reframe.find_overlay_region(media, asset.id, start=5, end=2)
    with pytest.raises(reframe.RegionError):
        reframe.find_overlay_region(media, asset.id, samples=1)
    with pytest.raises(Exception, match="audio-only"):
        reframe.find_overlay_region(media, song.id)


def test_api_cli_and_mcp_return_the_same_json(workspace):
    _, asset = _asset(workspace)
    api = TestClient(create_app(workspace, DEFAULTS))
    r = api.get(f"/api/v1/assets/{asset.id}/overlay-region")
    assert r.status_code == 200
    _check_found(r.json(), asset.id)
    cli = runner.invoke(app, ["overlay-region", asset.id, "--root", str(workspace), "--json"])
    assert cli.exit_code == 0, cli.output
    assert json.loads(cli.output) == r.json()
    assert api.get(f"/api/v1/assets/{asset.id}/overlay-region", params={"samples": 1}).status_code == 422
    assert api.get("/api/v1/assets/a_0000000000000000/overlay-region").status_code == 404
    text = runner.invoke(app, ["overlay-region", asset.id, "--root", str(workspace)])
    assert text.exit_code == 0 and "bottom-right" in text.output


@pytest.mark.anyio
async def test_mcp_tool_returns_the_same_json(workspace):
    _, asset = _asset(workspace)
    expected = reframe.find_overlay_region(LocalMediaStore(workspace.resolve()), asset.id)
    async with Client(create_server(workspace)) as client:
        result = await client.call_tool("find_overlay_region", {"asset": asset.id})
        assert not result.is_error
        assert result.structured_content == json.loads(json.dumps(expected))
        bad = await client.call_tool("find_overlay_region", {"asset": asset.id, "samples": 99})
        assert bad.is_error


@pytest.fixture
def anyio_backend():
    return "asyncio"


# --- the stacked layout renders ---------------------------------------------------------------------------------------


def _frame(path, t):
    info = probe_media(path)
    out = subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-ss", f"{t}", "-i", str(path), "-frames:v", "1",
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True, check=True, timeout=60,
    ).stdout  # fmt: skip
    return np.frombuffer(out, dtype=np.uint8).reshape(info.height, info.width, 3)


def _share(region, color, tol=60):
    return float((np.abs(region.astype(int) - np.array(color)) <= tol).all(axis=2).mean())


def test_stack_layout_op_renders_1080x1920_with_both_regions(workspace):
    media, store = LocalMediaStore(workspace.resolve()), LocalProjectStore(workspace.resolve())
    asset = assets.register_path(media, "composite.mp4")
    found = reframe.find_overlay_region(media, asset.id)
    timeline_service.create_project(store, "short")
    timeline_service.add_clip(store, media, "short", asset=asset.id, in_point=1, out_point=4)
    clip = store.load_timeline("short").tracks[0].clips[0].id
    ops = {
        "schema_version": 1,
        "project": "short",
        "ops": [{"op": "stack_layout", "clip": clip, "top": found["screen_region"], "bottom": found["overlay"]}],
    }
    dry = edit_ops.apply_ops(media, store, ops, dry_run=True)
    assert dry["applied"] == 1 and dry["results"][0]["ids"]["clip"] == clip
    assert edit_ops.apply_ops(media, store, ops)["applied"] == 1

    project = store.load_timeline("short")
    assert project.canvas == "9:16" and len(project.tracks) == 2
    top, bottom = project.tracks[0].clips[0], project.tracks[1].clips[0]
    assert top.cropped and bottom.cropped and bottom.muted and not top.muted
    assert (bottom.in_point, bottom.out_point, bottom.start) == (top.in_point, top.out_point, top.start)
    assert top.y < 0.5 < bottom.y and top.asset == bottom.asset

    p, filename, out_id = timeline_service.plan_render(store, media, "short", "short.mp4", True, None, None, "shorts")
    used = timeline_service.run_render(p, media, out_id, preset="shorts")
    assert used["width"] == 1080 and used["height"] == 1920 and "warnings" not in used
    out = workspace / filename
    info = probe_media(out)
    assert (info.width, info.height) == (1080, 1920)
    frame = _frame(out, 1.5)
    split = int(1920 * top.y * 2)  # where the top region ends
    upper, lower = frame[: split - 8], frame[split + 8 :]
    assert _share(upper, (255, 0, 0)) > 0.85  # the screen (red) fills the upper part, no webcam in it
    assert _share(upper, (0, 0, 255)) < 0.01
    assert _share(lower, (0, 0, 255)) > 0.5  # the camera (blue, with its white border trimmed or edged) below
    assert _share(lower, (255, 0, 0)) < 0.02


def test_over_length_renders_with_a_warning_not_a_crash(workspace, monkeypatch):
    media, store = LocalMediaStore(workspace.resolve()), LocalProjectStore(workspace.resolve())
    asset = assets.register_path(media, "composite.mp4")
    timeline_service.create_project(store, "long")
    timeline_service.add_clip(store, media, "long", asset=asset.id, in_point=0, out_point=3)
    monkeypatch.setitem(presets.PRESETS, "reels", replace(presets.PRESETS["reels"], max_seconds=1.0))
    p, filename, out_id = timeline_service.plan_render(store, media, "long", "long.mp4", True, None, None, "reels")
    used = timeline_service.run_render(p, media, out_id, preset="reels")
    assert (workspace / filename).exists()
    assert [w["code"] for w in used["warnings"]] == ["preset.over_length"]
    assert used["warnings"][0]["max_seconds"] == 1.0
