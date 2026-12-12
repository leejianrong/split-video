"""The YouTube chapter list through HTTP, the CLI and MCP: one JSON from all three (SPL-154)."""

import json

import anyio
import pytest
from fastapi.testclient import TestClient
from mcp import Client
from test_ops_surfaces import NAME, seeded
from test_plan_surfaces import DEFAULTS, mcp_call, media_dir  # noqa: F401  (a fixture)
from typer.testing import CliRunner

from split_video import edit_ops
from split_video.cli import app
from split_video.editor.app import create_app
from split_video.local_media_store import LocalMediaStore
from split_video.local_store import LocalProjectStore
from split_video.mcp_server import create_server

runner = CliRunner()


def add_chapters(root, *items):
    doc = {
        "schema_version": 1,
        "project": NAME,
        "ops": [{"op": "add_chapter", "title": t, "at": a} for t, a in items],
    }
    edit_ops.apply_ops(LocalMediaStore(root), LocalProjectStore(root), doc)


def test_http_cli_and_mcp_give_the_same_list(media_dir, tmp_path):  # noqa: F811
    root, _ = seeded(media_dir, tmp_path, "ws")
    add_chapters(root, ("Start", 0), ("Middle", 3), ("End", 6))
    http = TestClient(create_app(root, DEFAULTS)).get(f"/api/v1/compose/projects/{NAME}/chapters/export")
    assert http.status_code == 200
    cli = runner.invoke(app, ["compose", "chapters", NAME, "--root", str(root), "--json"])

    async def over_mcp():
        async with Client(create_server(root)) as mcp:
            return await mcp_call(mcp, "export_chapters", name=NAME)

    mcp = anyio.run(over_mcp)
    assert http.json() == json.loads(cli.output) == mcp
    # the test clips are a few seconds long, so the only complaint is the 10 s rule
    assert mcp["text"].splitlines()[0] == "0:00 Start" and {p["code"] for p in mcp["problems"]} == {
        "chapters.too_short"
    }


def test_the_cli_prints_the_list_and_exits_1_with_the_reasons_when_it_is_not_valid(media_dir, tmp_path):  # noqa: F811
    root, _ = seeded(media_dir, tmp_path, "ws")
    add_chapters(root, ("Start", 1), ("Next", 4))
    done = runner.invoke(app, ["compose", "chapters", NAME, "--root", str(root)])
    assert done.exit_code == 1
    assert "0:01 Start" in done.output and "chapters.first_not_zero" in done.output
    assert "chapters.too_few" in done.output
    fixed = runner.invoke(app, ["compose", "chapters", NAME, "--root", str(root), "--intro-title", "Intro", "--json"])
    assert json.loads(fixed.output)["text"].startswith("0:00 Intro")


@pytest.mark.parametrize("surface", ["http", "cli"])
def test_an_unknown_project_is_not_found(media_dir, tmp_path, surface):  # noqa: F811
    root, _ = seeded(media_dir, tmp_path, "ws")
    if surface == "http":
        got = TestClient(create_app(root, DEFAULTS)).get("/api/v1/compose/projects/nope/chapters/export")
        assert got.status_code == 404
    else:
        got = runner.invoke(app, ["compose", "chapters", "nope", "--root", str(root)])
        assert got.exit_code != 0
