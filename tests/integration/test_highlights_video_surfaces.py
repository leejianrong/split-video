"""highlights_video on the HTTP API, the CLI and MCP: the same JSON, a dry run that writes nothing, errors with codes (SPL-194).

The chapters stop is exercised on the generated 24 minute recording in test_long_form_workflow.py; here a 20 s clip
is enough for the shape and the three surfaces."""

import json
import shutil
import subprocess

import anyio
import pytest
from fastapi.testclient import TestClient
from mcp import Client
from typer.testing import CliRunner

from split_video import assets
from split_video.cli import app
from split_video.editor.app import create_app
from split_video.editor.schemas import StateParams
from split_video.local_media_store import LocalMediaStore
from split_video.local_store import LocalProjectStore
from split_video.mcp_server import create_server

DEFAULTS = StateParams(silence_threshold=-35.0, min_silence_duration=2.0, min_song_length=2.0, padding=0.15)
runner = CliRunner()
BODY = {
    "project": "hv",
    "keep": [{"start": 2, "end": 9}, {"start": 12, "end": 19}],
    "target_seconds": 12,
    "chapters": [{"source_at": 2, "title": "One"}, {"source_at": 12, "title": "Two"}],
    "clips": [{"start": 1, "end": 8, "title": "First"}],
    "camera": "none",
}


@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    path = tmp_path_factory.mktemp("hv_media") / "talk.mp4"
    cmd = [
        "ffmpeg", "-nostdin", "-y",
        "-f", "lavfi", "-i", "testsrc=size=160x120:rate=10:duration=20",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=20",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path),
    ]  # fmt: skip
    assert subprocess.run(cmd, capture_output=True, check=False, timeout=120).returncode == 0
    return path


def workspace(clip, tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    shutil.copy(clip, root / "talk.mp4")
    return root, assets.register_path(LocalMediaStore(root), "talk.mp4").id


def cli(root, asset):
    args = ["highlights-video", asset, "--root", str(root), "--project", "hv", "--target-length", "12"]
    args += ["--keep", "2-9", "--keep", "12-19", "--chapter", "2=One", "--chapter", "12=Two", "--no-camera"]
    args += ["--clips", json.dumps(BODY["clips"]), "--json"]
    return runner.invoke(app, args)


def test_http_cli_and_mcp_agree_and_a_dry_run_writes_nothing(clip, tmp_path):
    root, asset = workspace(clip, tmp_path)
    http = TestClient(create_app(root, DEFAULTS))
    got = http.post(f"/api/v1/assets/{asset}/highlights-video", json=BODY)
    assert got.status_code == 200, got.text
    doc = got.json()
    assert doc["dry_run"] is True and doc["applied"] is False and doc["render"] is None
    assert doc["duration"]["planned"] == 14 and doc["shorts"]["layout"] == "crop"
    assert [c["output"] for c in doc["shorts"]["clips"]] == ["first.mp4"]
    # two chapters: YouTube needs three, so the dry run reports that applying would stop
    assert doc["stopped"]["code"] == "chapters.invalid" and not doc["chapters"]["ok"]
    assert not LocalProjectStore(root).timeline_exists("hv")

    out = cli(root, asset)
    assert out.exit_code == 0, out.output
    assert json.loads(out.stdout) == doc

    async def over_mcp():
        async with Client(create_server(root)) as mcp:
            names = {t.name for t in (await mcp.list_tools()).tools}
            assert "highlights_video" in names
            return await mcp.call_tool("highlights_video", {"asset": asset, **BODY})

    result = anyio.run(over_mcp)
    assert not result.is_error, result.content
    assert result.structured_content == doc


def test_apply_with_bad_chapters_stops_and_errors_carry_codes(clip, tmp_path):
    root, asset = workspace(clip, tmp_path)
    http = TestClient(create_app(root, DEFAULTS))
    url = f"/api/v1/assets/{asset}/highlights-video"
    stopped = http.post(url, json={**BODY, "dry_run": False})
    assert stopped.status_code == 200
    assert stopped.json()["stopped"]["code"] == "chapters.invalid" and stopped.json()["applied"] is False
    assert not LocalProjectStore(root).timeline_exists("hv")
    assert not (root / "talk_shorts").exists()
    out = runner.invoke(
        app,
        ["highlights-video", asset, "--root", str(root), "--project", "hv", "--target-length", "12", "--keep", "2-9"]
        + ["--chapter", "2=One", "--apply", "--json"],
    )
    assert out.exit_code == 1 and json.loads(out.stdout)["stopped"]["code"] == "chapters.invalid"

    assert http.post(url, json={**BODY, "keep": [{"start": 6, "end": 2}]}).status_code == 422
    assert http.post(url, json={**BODY, "chapters": [{"title": "x"}]}).status_code == 422
    assert http.post(url, json={**BODY, "bogus": 1}).status_code == 422
    assert http.post("/api/v1/assets/a_0000000000000000/highlights-video", json=BODY).status_code == 404
