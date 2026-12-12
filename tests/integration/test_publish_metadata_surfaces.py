"""Publish metadata through the HTTP API, the CLI and MCP: the same JSON, revisions on every write (SPL-155)."""

import json

import anyio
import pytest
from fake_signals import make_store
from fastapi.testclient import TestClient
from mcp import Client
from typer.testing import CliRunner

from split_video import assets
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
    out = runner.invoke(app, ["publish-metadata", *args, "--root", str(root), "--json"])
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
    url = f"/api/v1/assets/{asset.id}/publish-metadata"
    empty = client.get(url).json()
    assert empty["revision"] == 0 and empty["metadata"]["tags"] == []
    assert json.loads(_cli(root, asset.id).stdout) == empty
    assert _mcp(root, "get_publish_metadata", {"asset": asset.id}) == empty

    put = client.put(url, json={"title": "From the API", "tags": ["a", "b"]}, headers={"If-Match": "0"})
    assert put.status_code == 200 and put.json()["revision"] == 1
    cli = json.loads(_cli(root, "talk.mp4", "--description", "From the CLI", "--chapters-timeline", "cut").stdout)
    assert cli["revision"] == 2 and cli["metadata"]["title"] == "From the API"
    mcp = _mcp(root, "set_publish_metadata", {"asset": asset.id, "tags": ["c"], "base_revision": 2})
    assert mcp["revision"] == 3 and mcp["metadata"]["description"] == "From the CLI"
    final = client.get(url).json()
    assert final == mcp
    assert final["metadata"] == {
        "title": "From the API",
        "description": "From the CLI",
        "tags": ["c"],
        "chapters": {"timeline": "cut"},
    }
    cleared = client.put(url, json={"chapters": None}).json()
    assert cleared["metadata"]["chapters"] is None and cleared["revision"] == 4
    assert json.loads(_cli(root, asset.id, "--tags", "").stdout)["metadata"]["tags"] == []


def test_a_stale_revision_is_rejected_everywhere(planted):
    root, asset = planted
    client = TestClient(create_app(root, DEFAULTS))
    url = f"/api/v1/assets/{asset.id}/publish-metadata"
    client.put(url, json={"title": "one"})
    stale = client.put(url, json={"title": "two"}, headers={"If-Match": "0"})
    assert stale.status_code == 409 and stale.json()["error"] == "revision_conflict"
    assert stale.json()["current_revision"] == 1
    assert _cli(root, asset.id, "--title", "two", "--base-revision", "0", code=3)
    _mcp(root, "set_publish_metadata", {"asset": asset.id, "title": "two", "base_revision": 0}, error=True)
    assert client.get(url).json()["metadata"]["title"] == "one"


def test_errors(planted):
    root, asset = planted
    client = TestClient(create_app(root, DEFAULTS))
    assert client.get("/api/v1/assets/a_0000000000000000/publish-metadata").status_code == 404
    assert client.put("/api/v1/assets/a_0000000000000000/publish-metadata", json={"title": "x"}).status_code == 404
    url = f"/api/v1/assets/{asset.id}/publish-metadata"
    assert client.put(url, json={"title": "x" * 101}).status_code == 422
    assert client.put(url, json={"tags": "a"}).status_code == 422
    assert runner.invoke(app, ["publish-metadata", asset.id, "--root", str(root), "--title", "x" * 101]).exit_code != 0
    _mcp(root, "set_publish_metadata", {"asset": asset.id, "title": "x" * 101}, error=True)
    assert client.get(url).json()["revision"] == 0
