"""Not-the-speaker spans through the HTTP API, the CLI and MCP: the same JSON, revisions on every write (SPL-152)."""

import json

import anyio
import pytest
from fake_signals import make_store
from fake_transcript import document_from_words
from fastapi.testclient import TestClient
from mcp import Client
from typer.testing import CliRunner

from split_video import assets, transcribe
from split_video.cli import app
from split_video.editor.app import create_app
from split_video.editor.schemas import StateParams
from split_video.mcp_server import create_server

DEFAULTS = StateParams(silence_threshold=-35.0, min_silence_duration=2.0, min_song_length=2.0, padding=0.15)
runner = CliRunner()


@pytest.fixture
def planted(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    media = make_store("local", root, duration=60.0, path="talk.mp4")
    return root, assets.register_path(media, "talk.mp4")


def _cli(root, *args, code=0):
    out = runner.invoke(app, ["not-speaker", *args, "--root", str(root), "--json"])
    assert out.exit_code == code, out.output
    return out


def _mcp(root, tool, args, error=False):
    async def run():
        async with Client(create_server(root)) as mcp:
            result = await mcp.call_tool(tool, args)
            assert result.is_error is error, result.content
            return result.structured_content

    return anyio.run(run)


def test_every_surface_reads_and_writes_the_same_document(planted):
    root, asset = planted
    client = TestClient(create_app(root, DEFAULTS))
    url = f"/api/v1/assets/{asset.id}/not-speaker-spans"
    empty = client.get(url).json()
    assert empty == {"version": 1, "revision": 0, "asset": asset.id, "spans": []}
    assert json.loads(_cli(root, asset.id).stdout) == empty
    assert _mcp(root, "get_not_speaker_spans", {"asset": asset.id}) == empty

    put = client.put(url, json={"spans": [{"start": 5, "end": 10, "label": "AI"}]}, headers={"If-Match": "0"})
    assert put.status_code == 200 and put.json()["revision"] == 1
    added = json.loads(_cli(root, "talk.mp4", "--add", "0:20-0:30", "--label", "playback").stdout)
    assert added["revision"] == 2
    assert [(s["start"], s["end"], s["label"]) for s in added["spans"]] == [(5.0, 10.0, "AI"), (20.0, 30.0, "playback")]
    mcp = _mcp(
        root, "set_not_speaker_spans", {"asset": asset.id, "spans": [{"start": 1, "end": 2}], "base_revision": 2}
    )
    assert mcp["revision"] == 3 and mcp["spans"] == [{"start": 1.0, "end": 2.0, "label": ""}]
    assert client.get(url).json() == mcp
    replaced = json.loads(_cli(root, asset.id, "--span", "3-4", "--span", "8-9").stdout)
    assert [(s["start"], s["end"]) for s in replaced["spans"]] == [(3.0, 4.0), (8.0, 9.0)]
    cleared = json.loads(_cli(root, asset.id, "--clear").stdout)
    assert cleared["spans"] == [] and cleared["revision"] == 5


def test_the_tagged_range_is_skipped_by_cleanup_candidates_on_every_surface(planted):
    root, asset = planted
    media = make_store("local", root, duration=60.0, path="talk.mp4")
    words = [(5.0, 5.4, "yes"), (5.5, 5.9, "um"), (6.0, 6.4, "fine"), (20.0, 20.4, "well"), (20.5, 20.9, "um")]
    transcribe.save(media, assets.get_asset(media, asset.id), document_from_words(asset.id, words))
    client = TestClient(create_app(root, DEFAULTS))
    cleanup = f"/api/v1/assets/{asset.id}/transcript/cleanup-candidates"
    assert [c["start"] for c in client.get(cleanup).json()["candidates"]] == [5.5, 20.5]
    client.put(f"/api/v1/assets/{asset.id}/not-speaker-spans", json={"spans": [{"start": 19, "end": 25}]})
    assert [c["start"] for c in client.get(cleanup).json()["candidates"]] == [5.5]
    cli = runner.invoke(app, ["cleanup-candidates", asset.id, "--root", str(root), "--json"])
    assert [c["start"] for c in json.loads(cli.stdout)["candidates"]] == [5.5]
    found = _mcp(root, "find_cleanup_candidates", {"asset": asset.id})
    assert [c["start"] for c in found["candidates"]] == [5.5]


def test_a_stale_revision_is_rejected_everywhere(planted):
    root, asset = planted
    client = TestClient(create_app(root, DEFAULTS))
    url = f"/api/v1/assets/{asset.id}/not-speaker-spans"
    client.put(url, json={"spans": [{"start": 1, "end": 2}]})
    stale = client.put(url, json={"spans": []}, headers={"If-Match": "0"})
    assert stale.status_code == 409 and stale.json()["error"] == "revision_conflict"
    assert _cli(root, asset.id, "--clear", "--base-revision", "0", code=3)
    _mcp(root, "set_not_speaker_spans", {"asset": asset.id, "spans": [], "base_revision": 0}, error=True)
    assert client.get(url).json()["spans"] == [{"start": 1.0, "end": 2.0, "label": ""}]


def test_errors(planted):
    root, asset = planted
    client = TestClient(create_app(root, DEFAULTS))
    assert client.get("/api/v1/assets/a_0000000000000000/not-speaker-spans").status_code == 404
    assert client.put("/api/v1/assets/a_0000000000000000/not-speaker-spans", json={"spans": []}).status_code == 404
    url = f"/api/v1/assets/{asset.id}/not-speaker-spans"
    assert client.put(url, json={"spans": [{"start": 5, "end": 5}]}).status_code == 422
    assert client.put(url, json={"spans": [{"start": 1, "end": 999}]}).status_code == 422
    assert client.put(url, json={"spans": "x"}).status_code == 422
    assert runner.invoke(app, ["not-speaker", asset.id, "--root", str(root), "--span", "nonsense"]).exit_code != 0
    assert runner.invoke(app, ["not-speaker", asset.id, "--root", str(root), "--span", "1-2", "--clear"]).exit_code != 0
    _mcp(root, "set_not_speaker_spans", {"asset": asset.id, "spans": [{"start": 9, "end": 1}]}, error=True)
    assert client.get(url).json()["revision"] == 0
