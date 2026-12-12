"""Sections through the HTTP API, the CLI and MCP: the same JSON must come out of every surface (SPL-178). Signals are
planted with a talk that has hand-marked topic changes (tests/fake_sections.py)."""

import json

import anyio
import fake_sections as fs
import pytest
from fake_signals import make_store
from fastapi.testclient import TestClient
from mcp import Client
from typer.testing import CliRunner

from split_video import sections
from split_video.cli import app
from split_video.editor.app import create_app
from split_video.editor.schemas import StateParams
from split_video.local_media_store import LocalMediaStore
from split_video.mcp_server import create_server

DEFAULTS = StateParams(silence_threshold=-35.0, min_silence_duration=2.0, min_song_length=2.0, padding=0.15)
runner = CliRunner()


@pytest.fixture
def planted(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    media = make_store("local", root, duration=fs.DURATION, path="talk.mp4")
    return root, fs.talk(media, "talk.mp4")


def _cli(root, *args):
    out = runner.invoke(app, ["sections", *args, "--root", str(root), "--json"])
    assert out.exit_code == 0, out.output
    return out.stdout


def test_http_cli_mcp_and_engine_agree(planted):
    root, asset = planted
    client = TestClient(create_app(root, DEFAULTS))
    expected = sections.find_sections(LocalMediaStore(root), asset.id)
    got = client.get(f"/api/v1/assets/{asset.id}/sections")
    assert got.status_code == 200 and got.json() == expected
    assert _cli(root, asset.id).strip() == got.text
    assert json.loads(_cli(root, "talk.mp4")) == expected

    async def over_mcp():
        async with Client(create_server(root)) as mcp:
            result = await mcp.call_tool("find_sections", {"asset": asset.id})
            assert not result.is_error, result.content
            return result.structured_content

    assert anyio.run(over_mcp) == expected
    params = {"target_seconds": 200, "min_seconds": 60, "dead_stretches": "false"}
    flags = ["--target-seconds", "200", "--min-seconds", "60", "--no-dead-stretches"]
    one = client.get(f"/api/v1/assets/{asset.id}/sections", params=params)
    assert one.status_code == 200 and one.json()["params"]["target_seconds"] == 200.0
    assert json.loads(_cli(root, asset.id, *flags)) == one.json()


def test_http_errors(planted):
    root, asset = planted
    client = TestClient(create_app(root, DEFAULTS))
    base = f"/api/v1/assets/{asset.id}/sections"
    assert client.get("/api/v1/assets/a_0000000000000000/sections").status_code == 404
    for params in ({"min_seconds": 1}, {"min_strength": 5}, {"dead_preset": "karaoke"}, {"target_seconds": 30}):
        found = client.get(base, params=params)
        assert found.status_code == 422 and found.json()["detail"], params


def test_no_stored_signals_is_a_409_and_a_cli_error(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    media = make_store("local", root, duration=fs.DURATION, path="talk.mp4")
    asset = fs.talk(media, "talk.mp4", skip=("speech", "ocr", "scenes"))
    got = TestClient(create_app(root, DEFAULTS)).get(f"/api/v1/assets/{asset.id}/sections")
    assert got.status_code == 409 and "transcribe" in got.json()["detail"]
    cli = runner.invoke(app, ["sections", asset.id, "--root", str(root)])
    assert cli.exit_code != 0
