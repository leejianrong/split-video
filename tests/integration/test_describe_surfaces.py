"""Frame descriptions through the HTTP API (as a job), the CLI and MCP, on the synthetic screen clip with three known
scenes (tests/screen_clip.py: a dark editor, a grey terminal, a light slide, cuts at 12 s and 24 s). The captioner is a
fake that decides the scene from the real decoded frame's colour, so the frames, their times and the files are real
(SPL-97)."""

import json
import shutil
import subprocess
import time

import pytest
from fastapi.testclient import TestClient
from mcp import Client
from screen_clip import mono_font, screen_clip
from typer.testing import CliRunner

from split_video import assets, describe
from split_video.cli import app
from split_video.editor.app import create_app
from split_video.editor.schemas import StateParams
from split_video.local_media_store import LocalMediaStore
from split_video.mcp_server import create_server

pytestmark = pytest.mark.skipif(mono_font() is None or shutil.which("ffmpeg") is None, reason="needs ffmpeg and a font")
DEFAULTS = StateParams(silence_threshold=-35.0, min_silence_duration=2.0, min_song_length=2.0, padding=0.15)
runner = CliRunner()
CAPTIONS = ["a dark code editor", "a grey terminal with a failing test", "a light title slide"]


class FakeCaptioner:
    """The scene of a frame from its mean grey (editor about 30, terminal about 90, slide about 240)."""

    name = "fake-vlm"

    def __init__(self, delay=0.0, on_caption=None):
        self.delay, self.on_caption = delay, on_caption

    def caption(self, frame):
        raw = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", frame, "-vf", "scale=1:1,format=gray", "-f", "rawvideo", "-"],
            capture_output=True,
            check=True,
        ).stdout
        if self.on_caption:
            self.on_caption()
        time.sleep(self.delay)
        return CAPTIONS[0 if raw[0] < 60 else 1 if raw[0] < 160 else 2]


@pytest.fixture(scope="module")
def clip_bytes(tmp_path_factory):
    path = tmp_path_factory.mktemp("screen") / "screen.mp4"
    screen_clip(path)
    return path.read_bytes()


@pytest.fixture
def workspace(tmp_path, clip_bytes):
    root = tmp_path / "ws"
    (root / "streams").mkdir(parents=True)
    (root / "streams" / "coding.mp4").write_bytes(clip_bytes)
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", "sine=duration=2", str(root / "song.mp3")],
        capture_output=True,
        check=True,
    )
    return root


@pytest.fixture(autouse=True)
def fake(monkeypatch):
    monkeypatch.setattr(describe, "default_captioner", lambda model=None: FakeCaptioner())


@pytest.fixture
def no_packages(monkeypatch, fake):
    monkeypatch.undo()
    real = describe.importlib.util.find_spec
    monkeypatch.setattr(describe.importlib.util, "find_spec", lambda n: None if n == "torch" else real(n))


def _wait(client, job_id, timeout=90.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = client.get(f"/api/v1/jobs/{job_id}").json()
        if job["state"] in ("done", "error", "cancelled"):
            return job
        time.sleep(0.05)
    raise AssertionError("job did not finish")


def _coding(root):
    media = LocalMediaStore(root.resolve())
    return media, assets.register_path(media, "streams/coding.mp4")


def test_api_job_stores_known_scene_descriptions_next_to_the_video(workspace):
    media, asset = _coding(workspace)
    client = TestClient(create_app(workspace, DEFAULTS))
    base = f"/api/v1/assets/{asset.id}/describe"
    assert client.get(base).status_code == 404

    job = _wait(client, client.post(base, json={"interval": 6}).json()["job_id"])
    assert job["kind"] == "describe" and job["state"] == "done"
    assert job["completed"] == job["total"] == job["result"]["descriptions"] == 6
    assert job["result"]["made"] is True and job["result"]["model"] == "fake-vlm"

    page = client.get(base).json()
    assert [(i["time"], i["text"]) for i in page["items"]] == [
        (0.0, CAPTIONS[0]),
        (6.0, CAPTIONS[0]),
        (12.0, CAPTIONS[1]),
        (18.0, CAPTIONS[1]),
        (24.0, CAPTIONS[2]),
        (30.0, CAPTIONS[2]),
    ]
    assert page["next_start"] is None
    first = client.get(base, params={"limit": 4}).json()
    assert first["next_start"] == 24.0
    assert [i["time"] for i in client.get(base, params={"start": first["next_start"]}).json()["items"]] == [24.0, 30.0]
    assert [i["time"] for i in client.get(base, params={"start": 13, "end": 19}).json()["items"]] == [18.0]
    # a sidecar next to the video holds it (nothing under ~/.cache), and it is versioned
    sidecars = list((workspace / "streams").rglob("*describe*"))
    assert sidecars and json.loads(sidecars[0].read_text())["payload"]["version"] == 1
    assert _wait(client, client.post(base, json={"interval": 6}).json()["job_id"])["result"]["made"] is False


def test_api_errors(workspace, no_packages):
    media, asset = _coding(workspace)
    song = assets.register_path(media, "song.mp3")
    client = TestClient(create_app(workspace, DEFAULTS))
    got = client.post(f"/api/v1/assets/{asset.id}/describe")
    assert got.status_code == 501 and "split-video[describe]" in got.json()["detail"]
    assert client.get("/api/v1/jobs").json()["jobs"] == []  # nothing queued
    assert client.post(f"/api/v1/assets/{song.id}/describe").status_code == 422
    assert client.get(f"/api/v1/assets/{song.id}/describe").status_code == 404
    assert client.post("/api/v1/assets/a_0000000000000000/describe").status_code == 404
    for body in ({"interval": 0}, {"max_frames": 0}, {"max_frames": 10**6}):
        assert client.post(f"/api/v1/assets/{asset.id}/describe", json=body).status_code == 422
    for params in ({"limit": 0}, {"limit": 101}, {"start": 5, "end": 5}):
        assert client.get(f"/api/v1/assets/{asset.id}/describe", params=params).status_code in (404, 422)


def test_api_cancel_stops_a_running_job_and_stores_nothing(workspace, monkeypatch):
    media, asset = _coding(workspace)
    started = []
    monkeypatch.setattr(
        describe, "default_captioner", lambda model=None: FakeCaptioner(delay=0.5, on_caption=lambda: started.append(1))
    )
    client = TestClient(create_app(workspace, DEFAULTS))
    job_id = client.post(f"/api/v1/assets/{asset.id}/describe", json={"interval": 1}).json()["job_id"]
    deadline = time.time() + 30
    while not started and time.time() < deadline:
        time.sleep(0.02)
    asked = time.time()
    client.post(f"/api/v1/jobs/{job_id}/cancel")
    job = _wait(client, job_id)
    assert job["state"] == "cancelled" and time.time() - asked < 10
    assert (
        client.get(f"/api/v1/assets/{asset.id}/describe").status_code == 404 and describe.load(media, asset.id) is None
    )


def test_cli_describe_and_describe_text(workspace):
    root = str(workspace)
    out = runner.invoke(app, ["describe", "streams/coding.mp4", "--root", root, "--interval", "12", "--json"])
    assert out.exit_code == 0, out.output
    result = json.loads(out.stdout)
    assert result["made"] is True and result["descriptions"] == 3 and result["asset"].startswith("a_")
    again = json.loads(
        runner.invoke(app, ["describe", result["asset"], "--root", root, "--interval", "12", "--json"]).stdout
    )
    assert again["made"] is False and {**again, "made": True} == result
    plain = runner.invoke(app, ["describe", result["asset"], "--root", root, "--interval", "12"])
    assert plain.exit_code == 0 and "Already described" in plain.output and "describe-text" in plain.output
    text = runner.invoke(app, ["describe-text", result["asset"], "--root", root])
    assert text.exit_code == 0 and CAPTIONS[1] in text.output
    missing = runner.invoke(app, ["describe-text", "streams/coding.mp4", "--root", str(workspace / "streams")])
    assert missing.exit_code != 0
    song = json.loads(runner.invoke(app, ["describe", "song.mp3", "--root", root, "--json"]).stdout)
    assert song["skipped"] == "audio-only asset"
    assert runner.invoke(app, ["describe", "streams/coding.mp4", "--root", root, "--interval", "0"]).exit_code == 2


def test_cli_without_the_packages_exits_4_with_the_hint_and_a_structured_error(workspace, no_packages):
    out = runner.invoke(app, ["describe", "streams/coding.mp4", "--root", str(workspace)])
    assert out.exit_code == 4 and "split-video[describe]" in out.output
    assert describe.load(*[_coding(workspace)[0], _coding(workspace)[1].id]) is None


async def _call(client, tool, /, **arguments):
    result = await client.call_tool(tool, arguments)
    assert not result.is_error, result.content
    return result.structured_content


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_mcp_tools_and_the_same_json_on_every_surface(workspace, anyio_backend):
    _, asset = _coding(workspace)
    client = TestClient(create_app(workspace, DEFAULTS))
    base = f"/api/v1/assets/{asset.id}/describe"
    async with Client(create_server(workspace)) as mcp:
        assert (await mcp.call_tool("get_descriptions", {"asset": asset.id})).is_error
        done = await _call(mcp, "describe_asset", asset=asset.id, interval=6)
        assert done["made"] is True and done["descriptions"] == 6 and done["model"] == "fake-vlm"
        assert (await _call(mcp, "describe_asset", asset=asset.id, interval=6))["made"] is False
        http_page = client.get(base, params={"limit": 4}).json()
        assert await _call(mcp, "get_descriptions", asset=asset.id, limit=4) == http_page
        cli = runner.invoke(app, ["describe-text", asset.id, "--root", str(workspace), "--limit", "4", "--json"])
        assert json.loads(cli.stdout) == http_page
        for args in ({"asset": asset.id, "interval": 0.1}, {"asset": asset.id, "max_frames": 0}):
            assert (await mcp.call_tool("describe_asset", args)).is_error
        assert (await mcp.call_tool("get_descriptions", {"asset": asset.id, "limit": 0})).is_error


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_mcp_without_the_packages_is_a_tool_error_with_the_hint(workspace, no_packages, anyio_backend):
    _, asset = _coding(workspace)
    async with Client(create_server(workspace)) as mcp:
        result = await mcp.call_tool("describe_asset", {"asset": asset.id})
        assert result.is_error and "split-video[describe]" in result.content[0].text
