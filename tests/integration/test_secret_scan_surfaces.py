"""Secret findings through the HTTP API, the CLI and MCP: the same JSON, revisions on every write (SPL-173/174/177).

The fake secret is built from fragments so this file holds no token-shaped literal.
"""

import json

import anyio
import pytest
from fake_ocr import store_ocr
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
VALUE = "q8Zx3Lm9" + "Kp2Wv7Rt"


@pytest.fixture
def planted(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    media = make_store("local", root, duration=60.0, path="talk.mp4")
    asset = assets.register_path(media, "talk.mp4")
    store_ocr(media, asset, [(0.0, "$ ls"), (10.0, f"API_KEY={VALUE}")], duration=60.0)
    return root, asset


def _cli(root, cmd, *args, code=0):
    out = runner.invoke(app, [cmd, *args, "--root", str(root), "--json"])
    assert out.exit_code == code, out.output
    return out


def _mcp(root, tool, args, error=False):
    async def run():
        async with Client(create_server(root)) as mcp:
            result = await mcp.call_tool(tool, args)
            assert result.is_error is error, result.content
            return result.structured_content

    return anyio.run(run)


def test_every_surface_sees_the_same_findings(planted):
    root, asset = planted
    client = TestClient(create_app(root, DEFAULTS))
    url = f"/api/v1/assets/{asset.id}/secrets"
    assert client.get(url).json()["revision"] == 0
    scanned = client.post(f"{url}/scan", headers={"If-Match": "0"})
    assert scanned.status_code == 200, scanned.text
    doc = scanned.json()
    (finding,) = doc["findings"]
    assert doc["revision"] == 1 and finding["status"] == "flagged" and finding["frame_time"] == 10.0
    assert json.loads(_cli(root, "secrets", asset.id).stdout) == doc
    assert _mcp(root, "get_secret_findings", {"asset": asset.id}) == doc

    reviewed = json.loads(
        _cli(root, "secrets-review", "talk.mp4", finding["id"], "--status", "confirmed", "--base-revision", "1").stdout
    )
    assert reviewed["revision"] == 2 and reviewed["findings"][0]["status"] == "confirmed"
    dismissed = _mcp(
        root, "review_secrets", {"asset": asset.id, "ids": [finding["id"]], "status": "dismissed", "base_revision": 2}
    )
    assert dismissed["revision"] == 3
    assert client.get(url, params={"status": "dismissed"}).json() == dismissed
    assert client.get(url, params={"status": "confirmed"}).json()["findings"] == []
    again = json.loads(_cli(root, "secrets-scan", asset.id, "--source", "screen").stdout)
    assert again["revision"] == 4 and again["findings"][0]["status"] == "dismissed"
    assert _mcp(root, "scan_secrets", {"asset": asset.id, "sources": ["speech"]})["sources"] == {
        "screen": "scanned",
        "speech": "no_transcript",
    }


def test_no_surface_prints_the_secret(planted):
    root, asset = planted
    client = TestClient(create_app(root, DEFAULTS))
    outputs = [
        client.post(f"/api/v1/assets/{asset.id}/secrets/scan").text,
        _cli(root, "secrets-scan", asset.id).stdout,
        runner.invoke(app, ["secrets", asset.id, "--root", str(root)]).output,
        json.dumps(_mcp(root, "get_secret_findings", {"asset": asset.id})),
    ]
    for text in outputs:
        assert VALUE not in text and VALUE[2:] not in text and "API_KEY=q8" in text


def test_a_stale_revision_is_rejected_everywhere(planted):
    root, asset = planted
    client = TestClient(create_app(root, DEFAULTS))
    url = f"/api/v1/assets/{asset.id}/secrets"
    fid = client.post(f"{url}/scan").json()["findings"][0]["id"]
    stale = client.post(f"{url}/review", json={"ids": [fid], "status": "confirmed"}, headers={"If-Match": "0"})
    assert stale.status_code == 409 and stale.json()["error"] == "revision_conflict"
    assert stale.json()["current_revision"] == 1
    assert client.post(f"{url}/scan", headers={"If-Match": "0"}).status_code == 409
    _cli(root, "secrets-review", asset.id, fid, "--status", "confirmed", "--base-revision", "0", code=3)
    _mcp(
        root, "review_secrets", {"asset": asset.id, "ids": [fid], "status": "confirmed", "base_revision": 0}, error=True
    )
    assert client.get(url).json()["findings"][0]["status"] == "flagged"


def test_errors(planted):
    root, asset = planted
    client = TestClient(create_app(root, DEFAULTS))
    assert client.get("/api/v1/assets/a_0000000000000000/secrets").status_code == 404
    assert client.post("/api/v1/assets/a_0000000000000000/secrets/scan").status_code == 404
    url = f"/api/v1/assets/{asset.id}/secrets"
    assert client.get(url, params={"status": "maybe"}).status_code == 422
    assert client.post(f"{url}/scan", json={"sources": ["video"]}).status_code == 422
    assert client.post(f"{url}/review", json={"ids": ["f_nope"], "status": "confirmed"}).status_code == 422
    assert (
        runner.invoke(
            app, ["secrets-review", asset.id, "f_nope", "--status", "confirmed", "--root", str(root)]
        ).exit_code
        != 0
    )
    _mcp(root, "scan_secrets", {"asset": asset.id, "sources": ["video"]}, error=True)
    assert client.get(url).json()["revision"] == 0
