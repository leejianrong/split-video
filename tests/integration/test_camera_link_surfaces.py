"""Camera links through the HTTP API, the CLI and MCP: the same JSON, revisions on every write (SPL-170)."""

import json
import wave

import anyio
import numpy as np
import pytest
from fastapi.testclient import TestClient
from mcp import Client
from typer.testing import CliRunner

from split_video import assets
from split_video.cli import app
from split_video.editor.app import create_app
from split_video.editor.schemas import StateParams
from split_video.local_media_store import LocalMediaStore
from split_video.mcp_server import create_server

DEFAULTS = StateParams(silence_threshold=-35.0, min_silence_duration=2.0, min_song_length=2.0, padding=0.15)
runner = CliRunner()
RATE = 8000
OFFSET = 3.0


def write_wav(path, samples):
    pcm = (np.clip(samples, -1, 1) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(RATE)
        f.writeframes(pcm.tobytes())


@pytest.fixture
def planted(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    base = np.random.default_rng(11).standard_normal(20 * RATE) * 0.2
    write_wav(root / "talk.wav", base)
    write_wav(root / "cam.wav", base[int(OFFSET * RATE) :])
    return root, assets.register_path(LocalMediaStore(root), "cam.wav")


def cli(root, *args, code=0):
    out = runner.invoke(app, ["camera-link", *args, "--root", str(root), "--json"])
    assert out.exit_code == code, out.output
    return json.loads(out.stdout)


def mcp(root, tool, args, error=False):
    async def run():
        async with Client(create_server(root)) as client:
            result = await client.call_tool(tool, args)
            assert result.is_error is error, result.content
            return result.structured_content

    return anyio.run(run)


def test_every_surface_estimates_and_lists_the_same_documents(planted):
    root, cam = planted
    client = TestClient(create_app(root, DEFAULTS))
    http = client.post("/api/v1/project/camera-offset", params={"path": "talk.wav"}, json={"camera": cam.id})
    assert http.status_code == 200, http.text
    found = http.json()
    assert found["offset"] == pytest.approx(OFFSET, abs=0.01) and found["confidence"] > 0.9
    assert cli(root, "estimate", "talk.wav", cam.id) == found
    assert mcp(root, "estimate_camera_offset", {"video": "talk.wav", "camera": cam.id}) == found

    empty = client.get("/api/v1/project/camera-links", params={"path": "talk.wav"}).json()
    assert empty == {"video": "talk.wav", "revision": 0, "links": []}
    assert cli(root, "list", "talk.wav") == empty
    assert mcp(root, "get_camera_links", {"video": "talk.wav"}) == empty


def test_link_with_an_estimate_over_http_then_read_it_from_the_cli_and_mcp(planted):
    root, cam = planted
    client = TestClient(create_app(root, DEFAULTS))
    url = "/api/v1/project/camera-links"
    made = client.post(
        url, params={"path": "talk.wav"}, json={"camera": cam.id, "estimate": True}, headers={"If-Match": "0"}
    )
    assert made.status_code == 200, made.text
    doc = made.json()
    assert doc["revision"] == 1 and doc["estimate"]["confidence"] > 0.9
    assert doc["link"]["offset"] == pytest.approx(OFFSET, abs=0.01) and doc["link"]["camera"] == cam.id
    shown = {k: v for k, v in doc.items() if k not in ("link", "estimate")}
    assert client.get(url, params={"path": "talk.wav"}).json() == shown
    assert cli(root, "list", "talk.wav") == shown
    assert mcp(root, "get_camera_links", {"video": "talk.wav"}) == shown

    timeline = client.get("/api/v1/project/timeline", params={"path": "talk.wav"}).json()
    assert [t["id"] for t in timeline["tracks"]][-1] == doc["link"]["track"]
    stale = client.post(
        url, params={"path": "talk.wav"}, json={"camera": cam.id, "offset": 1}, headers={"If-Match": "0"}
    )
    assert stale.status_code == 409


def test_cli_and_mcp_link_change_and_remove_with_the_same_shape(planted):
    root, cam = planted
    first = cli(root, "add", "talk.wav", cam.id, "--offset", "1.5")
    assert first["link"]["offset"] == 1.5 and first["revision"] == 1
    link_id = first["link"]["id"]
    changed = mcp(root, "set_camera_offset", {"video": "talk.wav", "link": link_id, "offset": 2.0, "base_revision": 1})
    assert changed["links"][0]["offset"] == 2.0 and changed["revision"] == 2
    client = TestClient(create_app(root, DEFAULTS))
    patched = client.patch(
        f"/api/v1/project/camera-links/{link_id}",
        params={"path": "talk.wav"},
        json={"offset": OFFSET},
        headers={"If-Match": "2"},
    )
    assert patched.status_code == 200 and patched.json()["links"][0]["offset"] == OFFSET
    cli(root, "remove", "talk.wav", link_id, "--base-revision", "1", code=3)  # stale: exits 3
    removed = mcp(root, "unlink_camera", {"video": "talk.wav", "link": link_id})
    assert removed["links"] == [] and removed["revision"] == 4
    gone = client.delete(f"/api/v1/project/camera-links/{link_id}", params={"path": "talk.wav"})
    assert gone.status_code == 404


def test_refusals_are_errors_on_every_surface(planted):
    root, cam = planted
    client = TestClient(create_app(root, DEFAULTS))
    both = client.post(
        "/api/v1/project/camera-links",
        params={"path": "talk.wav"},
        json={"camera": cam.id, "offset": 1, "estimate": True},
    )
    assert both.status_code == 422
    assert (
        client.post(
            "/api/v1/project/camera-links", params={"path": "talk.wav"}, json={"camera": "a_" + "0" * 16}
        ).status_code
        == 404
    )
    cli(root, "add", "talk.wav", "a_" + "0" * 16, code=1)
    mcp(root, "link_camera", {"video": "talk.wav", "camera": cam.id, "offset": 1, "estimate": True}, error=True)
