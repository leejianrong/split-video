"""Clips (SPL-158) and the clips export (SPL-161) through the HTTP API, the CLI and MCP: the same JSON must come out of
every surface. Finding reads a planted punctuated transcript; exporting renders real shorts with ffmpeg."""

import json
import subprocess
import time

import anyio
import fake_clips as fc
import pytest
from fake_signals import make_store
from fake_transcript import document_from_words
from fastapi.testclient import TestClient
from mcp import Client
from typer.testing import CliRunner

from split_video import assets, clips, transcribe
from split_video.cli import app
from split_video.editor.app import create_app
from split_video.editor.schemas import StateParams
from split_video.ffmpeg import probe_media
from split_video.jobs import InProcessJobQueue
from split_video.local_media_store import LocalMediaStore
from split_video.mcp_server import create_server

DEFAULTS = StateParams(silence_threshold=-35.0, min_silence_duration=2.0, min_song_length=2.0, padding=0.15)
runner = CliRunner()


@pytest.fixture
def planted(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    media = make_store("local", root, duration=fc.DURATION, path="talk.mp4")
    return root, fc.talk(media, "talk.mp4")[0]


def _cli(root, *args):
    out = runner.invoke(app, ["clips", *args, "--root", str(root), "--json"])
    assert out.exit_code == 0, out.output
    return out.stdout


def test_http_cli_mcp_and_engine_agree(planted):
    root, asset = planted
    client = TestClient(create_app(root, DEFAULTS))
    expected = clips.find_clips(LocalMediaStore(root), asset.id)
    got = client.get(f"/api/v1/assets/{asset.id}/clips")
    assert got.status_code == 200 and got.json() == expected
    assert _cli(root, asset.id).strip() == got.text
    assert json.loads(_cli(root, "talk.mp4")) == expected

    async def over_mcp(args):
        async with Client(create_server(root)) as mcp:
            result = await mcp.call_tool("find_clips", args)
            assert not result.is_error, result.content
            return result.structured_content

    assert anyio.run(over_mcp, {"asset": asset.id}) == expected
    params = {"count": 3, "min_seconds": 20, "max_seconds": 40, "start": 60}
    one = client.get(f"/api/v1/assets/{asset.id}/clips", params=params)
    assert one.status_code == 200 and len(one.json()["clips"]) == 3
    flags = ["--count", "3", "--min-seconds", "20", "--max-seconds", "40", "--start", "60"]
    assert json.loads(_cli(root, asset.id, *flags)) == one.json()
    assert anyio.run(over_mcp, {"asset": asset.id, **params}) == one.json()


def test_http_errors(planted):
    root, asset = planted
    client = TestClient(create_app(root, DEFAULTS))
    base = f"/api/v1/assets/{asset.id}/clips"
    assert client.get("/api/v1/assets/a_0000000000000000/clips").status_code == 404
    for params in ({"count": 0}, {"min_seconds": 0}, {"max_seconds": 3}, {"target_seconds": 5}, {"end": 99999}):
        found = client.get(base, params=params)
        assert found.status_code == 422 and found.json()["detail"], params


def test_no_transcript_is_a_409_and_a_cli_error(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    media = make_store("local", root, duration=fc.DURATION, path="talk.mp4")
    asset = assets.register_path(media, "talk.mp4")
    got = TestClient(create_app(root, DEFAULTS)).get(f"/api/v1/assets/{asset.id}/clips")
    assert got.status_code == 409 and "transcribe" in got.json()["detail"]
    assert runner.invoke(app, ["clips", asset.id, "--root", str(root)]).exit_code != 0


# --- export clips -----------------------------------------------------------------------------------------------

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(scope="module")
def source(tmp_path_factory):
    path = tmp_path_factory.mktemp("clips-source") / "gig.mp4"
    result = subprocess.run(
        [
            "ffmpeg", "-nostdin", "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc=size=640x360:rate=25:duration=12",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=12",
            "-c:v", "libx264", "-g", "25", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path),
        ],
        capture_output=True,
        check=False,
        timeout=120,
    )  # fmt: skip
    assert result.returncode == 0, result.stderr.decode()
    return path


@pytest.fixture
def ws(source, tmp_path):
    (tmp_path / "gig.mp4").write_bytes(source.read_bytes())
    media = LocalMediaStore(tmp_path)
    asset = assets.register_path(media, "gig.mp4")
    words = [
        (0.5 + 0.4 * i, 0.5 + 0.4 * i + 0.3, w) for i, w in enumerate(["one", "two", "three", "four", "five.", "six"])
    ]
    transcribe.save(media, asset, document_from_words(asset.id, words))
    return tmp_path


CLIPS = [
    {"start": 1.0, "end": 4.0, "title": "Why the pipeline broke", "rank": 1, "excerpt": "ignored when titled"},
    {"start": 5.0, "end": 9.5, "title": "Why the pipeline broke"},
    {"start": 6.0, "end": 8.0, "excerpt": "Second thoughts about caching, a lot"},
    {"start": 8.0, "end": 99.0, "title": "Runs past the end"},
]
NAMES = ["why-the-pipeline-broke.mp4", "why-the-pipeline-broke-2.mp4", "second-thoughts-about-caching-a-lot.mp4"]


def _check_files(ws):
    shorts = ws / "gig_shorts"
    assert sorted(p.name for p in shorts.glob("*.mp4")) == sorted(NAMES)
    for name, seconds in zip(NAMES, (3.0, 4.5, 2.0), strict=True):
        info = probe_media(shorts / name)
        assert (info.width, info.height) == (1080, 1920) and info.has_audio
        assert info.duration == pytest.approx(seconds, abs=0.4)


def _check_status(status):
    assert status["mode"] == "clips" and status["total"] == 4 and status["finished"]
    assert [j["state"] for j in status["jobs"]] == ["done", "done", "done", "failed"]
    assert [j["output"] for j in status["jobs"][:3]] == NAMES
    assert all(j["progress"] == 1.0 for j in status["jobs"][:3])  # progress per clip
    assert status["jobs"][0]["result"]["captions"]["style"] == "shorts"
    assert "duration" in status["jobs"][3]["error"]["message"]


def test_http_export_clips(ws):
    with TestClient(create_app(ws, DEFAULTS, render_concurrency=2)) as client:
        started = client.post("/api/v1/compose/export", json={"mode": "clips", "video": "gig.mp4", "clips": CLIPS})
        assert started.status_code == 200, started.text
        batch = started.json()
        assert batch["mode"] == "clips" and batch["total"] == 4
        deadline = time.monotonic() + 120
        status = batch
        while not status["finished"] and time.monotonic() < deadline:
            time.sleep(0.1)
            status = client.get(f"/api/v1/compose/render-queue/{batch['batch_id']}").json()
        _check_status({**status, "mode": "clips"})
        _check_files(ws)
        no_video = client.post("/api/v1/compose/export", json={"mode": "clips", "clips": CLIPS})
        assert no_video.status_code == 422 and no_video.json()["code"] == "export.invalid"
        no_clips = client.post("/api/v1/compose/export", json={"mode": "clips", "video": "gig.mp4"})
        assert no_clips.status_code == 422


def test_cli_export_clips_from_a_file_or_find_clips_output(ws, tmp_path_factory):
    listing = tmp_path_factory.mktemp("lists") / "clips.json"
    listing.write_text(json.dumps({"clips": CLIPS}))
    out = runner.invoke(
        app, ["compose", "export", "--root", str(ws), "--json", "clips", "--video", "gig.mp4", "--clips", str(listing)]
    )
    assert out.exit_code == 1, out.output  # the clip past the end failed
    _check_status(json.loads(out.output))
    _check_files(ws)
    missing = runner.invoke(app, ["compose", "export", "--root", str(ws), "clips", "--video", "gig.mp4"])
    assert missing.exit_code == 1 and "clips" in missing.output


async def test_mcp_export_clips(ws):
    jobs = InProcessJobQueue(max_workers=3, kind_limits={"render": 2})
    async with Client(create_server(ws, jobs=jobs)) as mcp:
        started = await mcp.call_tool("export_project", {"mode": "clips", "video": "gig.mp4", "clips": CLIPS})
        assert not started.is_error, started.content
        status = started.structured_content
        deadline = time.monotonic() + 120
        while not status["finished"] and time.monotonic() < deadline:
            await anyio.sleep(0.1)
            status = (await mcp.call_tool("render_queue_status", {"batch_id": status["batch_id"]})).structured_content
        _check_status({**status, "mode": "clips"})
        _check_files(ws)
