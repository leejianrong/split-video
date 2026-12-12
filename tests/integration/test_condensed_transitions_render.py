"""Transitions at the joins of a condensed plan (SPL-151): the HTTP API, the CLI and MCP return the same report, and the
render shows the chosen style, with real ffmpeg. The source is black for 10 s and then white, so a crossfade at the join
is a grey frame and a cut is black then white with nothing between."""

import json
import shutil
import subprocess

import anyio
import numpy as np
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

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")

DEFAULTS = StateParams(silence_threshold=-35.0, min_silence_duration=2.0, min_song_length=2.0, padding=0.15)
runner = CliRunner()
# black 2-8 s, white 12-18 s of the source: the join is at 6 s of the output (a crossfade of 2 s: 5 to 7 s)
KEEP = [{"start": 2, "end": 8}, {"start": 12, "end": 18}]
BODY = {"project": "reel", "keep": KEEP, "target_seconds": 12, "dead_stretches": []}


@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    path = tmp_path_factory.mktemp("transition_media") / "talk.mp4"
    cmd = [
        "ffmpeg", "-nostdin", "-y", "-v", "error",
        "-f", "lavfi", "-i", "color=c=black:size=160x90:rate=25:duration=20",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=20",
        "-vf", "geq=lum='if(lt(T,10),16,235)':cb=128:cr=128",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path),
    ]  # fmt: skip
    assert subprocess.run(cmd, capture_output=True, check=False, timeout=120).returncode == 0
    return path


def workspace(clip, tmp_path, name):
    root = tmp_path / name
    root.mkdir()
    shutil.copy(clip, root / "talk.mp4")
    return root, assets.register_path(LocalMediaStore(root), "talk.mp4").id


def luma(path, at):
    out = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{at}", "-i", str(path), "-frames:v", "1",
         "-vf", "format=gray", "-f", "rawvideo", "-"],
        capture_output=True, check=True, timeout=60,
    )  # fmt: skip
    return float(np.frombuffer(out.stdout, dtype=np.uint8).mean())


def test_http_cli_and_mcp_agree_on_the_join_styles(clip, tmp_path):
    root, asset = workspace(clip, tmp_path, "ws")
    body = {**BODY, "transition": "crossfade", "transition_duration": 2.0}
    http = TestClient(create_app(root, DEFAULTS)).post(f"/api/v1/assets/{asset}/condensed-plan", json=body)
    assert http.status_code == 200, http.text
    doc = http.json()
    assert [(s["transition"], s["transition_duration"]) for s in doc["spans"]] == [("cut", 0.0), ("crossfade", 2.0)]
    assert doc["totals"]["kept"] == 12 and doc["totals"]["output"] == 10

    flags = ["--keep", "2-8", "--keep", "12-18", "--target-length", "12", "--transition", "crossfade"]
    flags += ["--transition-duration", "2", "--dead-file", str(tmp_path / "dead.json")]
    (tmp_path / "dead.json").write_text("[]")
    out = runner.invoke(app, ["condense", asset, "--root", str(root), "--project", "reel", *flags, "--json"])
    assert out.exit_code == 0, out.output
    assert json.loads(out.stdout) == doc

    async def over_mcp(**extra):
        async with Client(create_server(root)) as mcp:
            args = {
                "asset": asset,
                "keep": KEEP,
                "target_seconds": 12,
                "project": "reel",
                "dead_stretches": [],
                **extra,
            }
            result = await mcp.call_tool("condensed_plan", args)
            assert not result.is_error, result.content
            return result.structured_content

    assert anyio.run(lambda: over_mcp(transition="crossfade", transition_duration=2.0)) == doc

    one = {"at": 1, "transition": "cut"}
    overridden = (
        TestClient(create_app(root, DEFAULTS))
        .post(f"/api/v1/assets/{asset}/condensed-plan", json={**body, "joins": [one]})
        .json()
    )
    assert [s["transition"] for s in overridden["spans"]] == ["cut", "cut"] and overridden["totals"]["output"] == 12
    cli = runner.invoke(
        app, ["condense", asset, "--root", str(root), "--project", "reel", *flags, "--join", "1:cut", "--json"]
    )
    assert json.loads(cli.stdout) == overridden
    assert anyio.run(lambda: over_mcp(transition="crossfade", transition_duration=2.0, joins=[one])) == overridden


def test_bad_join_arguments_are_422_and_a_cli_error(clip, tmp_path):
    root, asset = workspace(clip, tmp_path, "ws")
    http = TestClient(create_app(root, DEFAULTS))
    for bad in ({"transition": "wipe"}, {"joins": [{"at": 5, "transition": "cut"}]}, {"joins": [{"at": 1}]}):
        got = http.post(f"/api/v1/assets/{asset}/condensed-plan", json={**BODY, **bad})
        assert got.status_code == 422, (bad, got.text)
    cli = runner.invoke(
        app,
        [
            "condense",
            asset,
            "--root",
            str(root),
            "--project",
            "r",
            "--keep",
            "2-8",
            "--target-length",
            "6",
            "--join",
            "x",
        ],
    )
    assert cli.exit_code != 0


def render(root, asset, name, **extra):
    body = {**BODY, "project": name, "apply": True, **extra}
    got = TestClient(create_app(root, DEFAULTS)).post(f"/api/v1/assets/{asset}/condensed-plan", json=body)
    assert got.status_code == 200, got.text
    media, store = LocalMediaStore(root), LocalProjectStore(root)
    project = timeline_service.load_existing(store, name, media)
    timeline_service.run_render(project, media, f"{name}.mp4", width=160, height=90)
    return root / f"{name}.mp4", got.json()


def test_the_render_shows_a_crossfade_or_a_cut_as_chosen(clip, tmp_path):
    root, asset = workspace(clip, tmp_path, "ws")
    faded, doc = render(root, asset, "faded", transition="crossfade", transition_duration=2.0)
    cut, _ = render(root, asset, "cut")

    from split_video.ffmpeg import probe_media

    assert probe_media(faded).duration == pytest.approx(10, abs=0.3) == pytest.approx(doc["totals"]["output"], abs=0.3)
    assert probe_media(cut).duration == pytest.approx(12, abs=0.3)

    # the crossfade runs from 4 to 6 s of the output (the join at 6 s pulled back by 2 s)
    assert luma(faded, 3.5) < 30 and luma(faded, 6.5) > 220
    assert 60 < luma(faded, 5.0) < 190, "half way through the crossfade the frame is grey"
    # the cut jumps at 6 s with nothing between
    assert luma(cut, 5.9) < 30 and luma(cut, 6.1) > 220
    assert luma(cut, 5.0) < 30 and luma(cut, 7.0) > 220


def test_a_per_join_override_renders_as_a_cut_inside_a_crossfaded_plan(clip, tmp_path):
    root, asset = workspace(clip, tmp_path, "ws")
    out, doc = render(
        root, asset, "mixed", transition="crossfade", transition_duration=2.0, joins=[{"at": 1, "transition": "cut"}]
    )
    assert doc["totals"]["output"] == 12 and luma(out, 5.0) < 30 and luma(out, 7.0) > 220
