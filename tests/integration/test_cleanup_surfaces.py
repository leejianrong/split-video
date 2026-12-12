"""Spoken-word cleanup through the HTTP API, the CLI and MCP: the same JSON from every surface (SPL-144, SPL-146), the
stale revision is a 409, and the op itself is reachable through `apply-ops` (SPL-145)."""

import json

import pytest
from fake_transcript import document_from_words
from fastapi.testclient import TestClient
from mcp import Client
from test_plan_surfaces import (
    DEFAULTS,
    mcp_call,
    media_dir,  # noqa: F401  (a fixture)
    workspace,
)
from typer.testing import CliRunner

from split_video import assets, speech_cleanup, timeline_service, transcribe
from split_video.cli import app
from split_video.editor.app import create_app
from split_video.local_media_store import LocalMediaStore
from split_video.local_store import LocalProjectStore
from split_video.mcp_server import create_server

runner = CliRunner()
NAME = "talk"
WORDS = [(0.0, 0.4, "so"), (0.5, 0.9, "um"), (1.0, 1.4, "yes"), (3.9, 4.0, "end")]


def seeded(media_dir, tmp_path, name):  # noqa: F811
    root, ids = workspace(media_dir, tmp_path, name)
    media, store = LocalMediaStore(root), LocalProjectStore(root)
    asset = assets.get_asset(media, ids["red"])
    transcribe.save(media, asset, document_from_words(asset.id, WORDS))
    media.save_cache(asset.path, "silence", {"-35.0": [[1.5, 3.8]]})
    timeline_service.create_project(store, NAME)
    timeline_service.add_clip(store, media, NAME, asset=asset.id, in_point=0, out_point=4)
    return root, asset.id


def plain(value):
    """The value without track ids (each workspace makes its own)."""
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items() if k != "track"}
    if isinstance(value, list):
        return [plain(v) for v in value]
    return value


def selection(found):
    return [c for c in found["candidates"] if c["kind"] == "filler"]


def test_http_cli_and_engine_agree(media_dir, tmp_path):  # noqa: F811
    root, asset = seeded(media_dir, tmp_path, "engine")
    media, store = LocalMediaStore(root), LocalProjectStore(root)
    found = speech_cleanup.find_candidates(media, asset)
    assert [c["text"] for c in found["candidates"]] == ["um"]
    silences = {"min_silence": 1.0, "keep": 0.25}
    expected = speech_cleanup.apply_cleanup(media, store, NAME, selection(found), silences, dry_run=True)
    assert expected["cleanup"]["output_seconds_saved"] == pytest.approx(0.46 + 1.8, abs=0.01)

    root, asset = seeded(media_dir, tmp_path, "http")
    client = TestClient(create_app(root, DEFAULTS))
    url = f"/api/v1/assets/{asset}/transcript/cleanup-candidates"
    assert client.get(url).json() == found
    assert client.get(url, params={"fillers": ["so"]}).json()["candidates"][0]["text"] == "so"
    assert client.get(url, params={"min_probability": 3}).status_code == 422
    assert client.get("/api/v1/assets/a_0123456789abcdef/transcript/cleanup-candidates").status_code == 404
    body = {"selection": selection(found), "silences": silences}
    posted = client.post(f"/api/v1/compose/projects/{NAME}/cleanup", params={"dry_run": True}, json=body)
    assert posted.status_code == 200
    assert plain(posted.json()["cleanup"]) == plain(expected["cleanup"])
    assert LocalProjectStore(root).load_timeline(NAME).revision == 1  # dry run wrote nothing
    stale = client.post(f"/api/v1/compose/projects/{NAME}/cleanup", json=body, headers={"If-Match": "9"})
    assert stale.status_code == 409
    applied = client.post(f"/api/v1/compose/projects/{NAME}/cleanup", json=body, headers={"If-Match": "1"})
    assert applied.status_code == 200 and applied.json()["revision"] == 2
    assert applied.json()["cleanup"]["output_seconds_saved"] == expected["cleanup"]["output_seconds_saved"]
    assert client.post(f"/api/v1/compose/projects/{NAME}/cleanup", json={}).status_code == 422

    root, asset = seeded(media_dir, tmp_path, "cli")
    listed = runner.invoke(app, ["cleanup-candidates", asset, "--root", str(root), "--json"])
    assert json.loads(listed.stdout) == found
    path = tmp_path / "kept.json"
    path.write_text(json.dumps(selection(found)))
    args = ["apply-cleanup", NAME, "--root", str(root), "--selection", str(path), "--silences", "--json"]
    dry = runner.invoke(app, [*args, "--dry-run"])
    assert dry.exit_code == 0, dry.output
    assert plain(json.loads(dry.stdout)["cleanup"]) == plain(expected["cleanup"])
    stale = runner.invoke(app, [*args, "--base-revision", "9"])
    assert stale.exit_code == 3
    done = runner.invoke(app, args)
    assert done.exit_code == 0 and json.loads(done.stdout)["revision"] == 2


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_mcp_returns_the_same_json(media_dir, tmp_path, anyio_backend):  # noqa: F811
    root, asset = seeded(media_dir, tmp_path, "engine")
    media, store = LocalMediaStore(root), LocalProjectStore(root)
    found = speech_cleanup.find_candidates(media, asset)
    silences = {"min_silence": 1.0, "keep": 0.25}
    expected = speech_cleanup.apply_cleanup(media, store, NAME, selection(found), silences, dry_run=True)
    root, asset = seeded(media_dir, tmp_path, "mcp")
    async with Client(create_server(root)) as mcp:
        assert {"find_cleanup_candidates", "apply_cleanup"} <= {t.name for t in (await mcp.list_tools()).tools}
        assert await mcp_call(mcp, "find_cleanup_candidates", asset=asset) == found
        got = await mcp_call(
            mcp, "apply_cleanup", project=NAME, selection=selection(found), silences=silences, dry_run=True
        )
        assert plain(got["cleanup"]) == plain(expected["cleanup"])
        assert (got["revision"], got["duration"], got["applied"]) == (
            expected["revision"],
            expected["duration"],
            expected["applied"],
        )
        stale = await mcp.call_tool(
            "apply_cleanup", {"project": NAME, "selection": selection(found), "base_revision": 9}
        )
        assert stale.is_error and "revision_conflict" in stale.content[0].text
        await mcp_call(mcp, "apply_cleanup", project=NAME, selection=selection(found), silences=silences)
    assert LocalProjectStore(root).load_timeline(NAME).revision == 2
