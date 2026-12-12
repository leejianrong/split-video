"""Dead stretches through the HTTP API, the CLI and MCP (in memory and over a real stdio subprocess): the same JSON must
come out of every surface (SPL-149). Signals are planted with hand-marked waits (tests/fake_waits.py)."""

import json
import sys

import fake_waits as fw
import pytest
from fake_signals import make_store
from fastapi.testclient import TestClient
from mcp import Client, StdioServerParameters
from typer.testing import CliRunner

from split_video import assets, dead_stretches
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
    media = make_store("local", root, duration=fw.DURATION, path="waits.mp4")
    return root, fw.waits(media, "waits.mp4")


def _cli(root, *args):
    out = runner.invoke(app, ["dead-stretches", *args, "--root", str(root), "--json"])
    assert out.exit_code == 0, out.output
    return out.stdout


async def _call(client, /, **arguments):
    result = await client.call_tool("find_dead_stretches", arguments)
    assert not result.is_error, result.content
    return result.structured_content


def test_http_cli_and_engine_agree(planted):
    root, asset = planted
    client = TestClient(create_app(root, DEFAULTS))
    base = f"/api/v1/assets/{asset.id}/dead-stretches"
    expected = dead_stretches.find_dead_stretches(LocalMediaStore(root), asset.id)
    got = client.get(base)
    assert got.status_code == 200 and got.json() == expected
    assert _cli(root, asset.id).strip() == got.text  # byte for byte what the CLI prints
    assert json.loads(_cli(root, asset.id)) == expected and json.loads(_cli(root, "waits.mp4")) == expected
    assert len(expected["spans"]) == 2
    for span, mark in zip(expected["spans"], fw.WAITS, strict=True):
        assert abs(span["start"] - mark[0]) <= fw.TOLERANCE and abs(span["end"] - mark[1]) <= fw.TOLERANCE
        assert {"start", "end", "reason", "signals"} <= set(span)

    params = {"preset": "stream", "min_seconds": 15, "max_words_per_minute": 5, "max_activity": 0.2, "start": 50}
    flags = ["--preset", "stream", "--min-seconds", "15", "--max-wpm", "5", "--max-activity", "0.2", "--start", "50"]
    one = client.get(base, params=params)
    assert one.status_code == 200 and one.json()["params"]["min_seconds"] == 15.0
    assert one.json()["params"]["start"] == 50.0 and len(one.json()["spans"]) > 2
    assert json.loads(_cli(root, asset.id, *flags)) == one.json()


def test_http_errors(planted):
    root, asset = planted
    client = TestClient(create_app(root, DEFAULTS))
    base = f"/api/v1/assets/{asset.id}/dead-stretches"
    assert client.get("/api/v1/assets/a_0000000000000000/dead-stretches").status_code == 404
    for params in ({"preset": "karaoke"}, {"min_seconds": 0}, {"max_activity": 2}, {"max_words_per_minute": "x"}):
        found = client.get(base, params=params)
        assert found.status_code == 422 and found.json()["detail"], params
    assert client.get(base, params={"start": 900, "end": 100}).status_code == 422
    assert "/api/v1/assets/{asset_id}/dead-stretches" in client.get("/openapi.json").json()["paths"]


def test_missing_signals_degrade_and_none_is_a_conflict(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    media = make_store("local", root, duration=fw.DURATION, path="waits.mp4")
    asset = fw.waits(media, "waits.mp4", skip=("speech",))
    client = TestClient(create_app(root, DEFAULTS))
    found = client.get(f"/api/v1/assets/{asset.id}/dead-stretches")
    assert found.status_code == 200 and found.json()["signals"]["used"] == ["scenes"] and found.json()["notes"]
    assert json.loads(_cli(root, asset.id)) == found.json()

    other = tmp_path / "bare"
    other.mkdir()
    bare = make_store("local", other, duration=600.0, path="bare.mp4")
    empty = assets.register_path(bare, "bare.mp4")
    client = TestClient(create_app(other, DEFAULTS))
    none = client.get(f"/api/v1/assets/{empty.id}/dead-stretches")
    assert none.status_code == 409 and "transcribe" in none.json()["detail"] and "scenes" in none.json()["detail"]
    out = runner.invoke(app, ["dead-stretches", "bare.mp4", "--root", str(other)])
    assert out.exit_code == 1 and "transcribe" in out.output


def test_cli_table_and_errors(planted):
    root, asset = planted
    shown = runner.invoke(app, ["dead-stretches", asset.id, "--root", str(root)])
    assert shown.exit_code == 0, shown.output
    for word in ("preset default", "no speech", "still screen", "2 spans"):
        assert word in shown.output, word
    for args in (
        ["nope.mp4"],
        [asset.id, "--preset", "karaoke"],
        [asset.id, "--min-seconds", "0"],
        [asset.id, "--start", "soon"],
    ):
        assert runner.invoke(app, ["dead-stretches", *args, "--root", str(root)]).exit_code != 0, args


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_mcp_tool_returns_the_same_json(planted, anyio_backend):
    root, asset = planted
    client = TestClient(create_app(root, DEFAULTS))
    base = f"/api/v1/assets/{asset.id}/dead-stretches"
    async with Client(create_server(root)) as mcp:
        assert "find_dead_stretches" in {t.name for t in (await mcp.list_tools()).tools}
        assert await _call(mcp, asset=asset.id) == client.get(base).json()
        assert (
            await _call(mcp, asset=asset.id, preset="lecture", min_seconds=20, max_activity=0.2)
            == client.get(base, params={"preset": "lecture", "min_seconds": 20, "max_activity": 0.2}).json()
        )
        for args in ({"preset": "karaoke"}, {"min_seconds": 0}, {"max_activity": 2}):
            assert (await mcp.call_tool("find_dead_stretches", {"asset": asset.id, **args})).is_error
        assert (await mcp.call_tool("find_dead_stretches", {"asset": "a_0000000000000000"})).is_error


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_mcp_over_a_real_stdio_subprocess(planted, anyio_backend):
    root, asset = planted
    params = StdioServerParameters(
        command=sys.executable, args=["-c", "from split_video.cli import app; app()", "mcp", "--root", str(root)]
    )
    async with Client(params) as mcp:
        found = await _call(mcp, asset=asset.id, preset="stream")
        assert (await mcp.call_tool("find_dead_stretches", {"asset": asset.id, "preset": "nope"})).is_error
    client = TestClient(create_app(root, DEFAULTS))
    http = client.get(f"/api/v1/assets/{asset.id}/dead-stretches", params={"preset": "stream"}).json()
    assert http == found == json.loads(_cli(root, asset.id, "--preset", "stream"))
