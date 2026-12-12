"""Redacting the confirmed secret findings of a recording in a project, through the engine, HTTP, CLI and MCP: the
same JSON (SPL-173, SPL-175, SPL-177). The fake secret is built from fragments so this file holds no token literal."""

import json

from fake_ocr import store_ocr
from fastapi.testclient import TestClient
from mcp import Client
from test_plan_surfaces import (
    DEFAULTS,
    media_dir,  # noqa: F401  (a fixture)
    workspace,
)
from typer.testing import CliRunner

from split_video import assets, redact_secrets, secret_scan, timeline_service
from split_video.cli import app
from split_video.editor.app import create_app
from split_video.local_media_store import LocalMediaStore
from split_video.local_store import LocalProjectStore
from split_video.mcp_server import create_server

runner = CliRunner()
NAME = "talk"
VALUE = "q8Zx3Lm9" + "Kp2Wv7Rt"


def seeded(media_dir, tmp_path, name, confirm=True):  # noqa: F811
    root, ids = workspace(media_dir, tmp_path, name)
    media, store = LocalMediaStore(root), LocalProjectStore(root)
    asset = assets.get_asset(media, ids["red"])
    store_ocr(media, asset, [(0.0, "$ ls"), (1.0, f"API_KEY={VALUE}")], duration=asset.duration)
    doc = secret_scan.scan(media, asset.id)
    if confirm:
        secret_scan.review(media, asset.id, [f["id"] for f in doc["findings"]], "confirmed")
    timeline_service.create_project(store, NAME)
    timeline_service.add_clip(store, media, NAME, asset=asset.id, in_point=0, out_point=3)
    return root, asset


def test_engine_http_cli_and_mcp_agree(media_dir, tmp_path):  # noqa: F811
    root, asset = seeded(media_dir, tmp_path, "engine")
    media, store = LocalMediaStore(root), LocalProjectStore(root)
    expected = redact_secrets.apply_confirmed(media, store, NAME, asset.id, dry_run=True)
    assert expected["redacted"]["count"] == 1 and expected["redacted"]["by_kind"] == {"blur": 1}
    assert store.load_timeline(NAME).redactions == ()

    client = TestClient(create_app(root, DEFAULTS))
    http = client.post(
        f"/api/v1/compose/projects/{NAME}/redact-secrets", params={"dry_run": True}, json={"asset": asset.id}
    )
    assert http.status_code == 200, http.text
    assert http.json() == expected
    out = runner.invoke(app, ["redact-secrets", NAME, "--asset", asset.id, "--dry-run", "--root", str(root), "--json"])
    assert out.exit_code == 0, out.output
    assert json.loads(out.stdout) == expected

    import anyio

    async def call():
        async with Client(create_server(root)) as mcp:
            result = await mcp.call_tool(
                "redact_secrets_in_project", {"project": NAME, "asset": asset.id, "dry_run": True}
            )
            assert not result.is_error, result.content
            return result.structured_content

    assert anyio.run(call) == expected

    applied = client.post(
        f"/api/v1/compose/projects/{NAME}/redact-secrets",
        json={"asset": asset.id, "screen_kind": "box", "region": {"x": 0.1, "y": 0.1, "w": 0.5, "h": 0.2}},
        headers={"If-Match": "1"},
    )
    assert applied.status_code == 200, applied.text
    (red,) = store.load_timeline(NAME).redactions
    assert red.kind == "box" and red.asset == asset.id and red.region == (0.1, 0.1, 0.5, 0.2)
    stale = client.post(
        f"/api/v1/compose/projects/{NAME}/redact-secrets", json={"asset": asset.id}, headers={"If-Match": "0"}
    )
    assert stale.status_code == 409


def test_nothing_confirmed_is_a_clear_error(media_dir, tmp_path):  # noqa: F811
    root, asset = seeded(media_dir, tmp_path, "none", confirm=False)
    client = TestClient(create_app(root, DEFAULTS))
    response = client.post(f"/api/v1/compose/projects/{NAME}/redact-secrets", json={"asset": asset.id})
    assert response.status_code == 422
    assert "no confirmed findings" in response.text
    out = runner.invoke(app, ["redact-secrets", NAME, "--asset", asset.id, "--root", str(root), "--json"])
    assert out.exit_code != 0
