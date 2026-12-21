"""Condensed plans through the HTTP API, the CLI and MCP: the same JSON out of every surface, a dry run that writes
nothing, and an applied timeline that renders with real ffmpeg (SPL-150)."""

import json
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient
from mcp import Client
from typer.testing import CliRunner

from split_video import assets, timeline_service
from split_video.cli import app
from split_video.editor.app import create_app
from split_video.editor.schemas import StateParams
from split_video.ffmpeg import probe_duration
from split_video.local_media_store import LocalMediaStore
from split_video.local_store import LocalProjectStore
from split_video.mcp_server import create_server

DEFAULTS = StateParams(silence_threshold=-35.0, min_silence_duration=2.0, min_song_length=2.0, padding=0.15)
runner = CliRunner()
KEEP = [{"start": 2, "end": 9}, {"start": 8, "end": 12}, {"start": 16, "end": 19}, {"start": 30, "end": 40}]
DEAD = [{"start": 4, "end": 6}]
BODY = {"project": "reel", "keep": KEEP, "target_seconds": 12, "dead_stretches": DEAD}


@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    path = tmp_path_factory.mktemp("condense_media") / "talk.mp4"
    cmd = [
        "ffmpeg", "-nostdin", "-y",
        "-f", "lavfi", "-i", "testsrc=size=160x120:rate=10:duration=20",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=20",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path),
    ]  # fmt: skip
    assert subprocess.run(cmd, capture_output=True, check=False, timeout=120).returncode == 0
    return path


def workspace(clip, tmp_path, name):
    root = tmp_path / name
    root.mkdir()
    shutil.copy(clip, root / "talk.mp4")
    return root, assets.register_path(LocalMediaStore(root), "talk.mp4").id


def cli(root, asset, *args):
    flags = ["--keep", "2-9", "--keep", "8-12", "--keep", "0:16-0:19", "--keep", "30-40", "--target-length", "12"]
    out = runner.invoke(app, ["condense", asset, "--root", str(root), "--project", "reel", *flags, "--json", *args])
    return out


def dead_file(tmp_path):
    path = tmp_path / "dead.json"
    path.write_text(json.dumps(DEAD))
    return path


async def mcp_call(root, asset, **extra):
    async with Client(create_server(root)) as mcp:
        assert "condensed_plan" in {t.name for t in (await mcp.list_tools()).tools}
        result = await mcp.call_tool(
            "condensed_plan",
            {"asset": asset, "keep": KEEP, "target_seconds": 12, "project": "reel", "dead_stretches": DEAD, **extra},
        )
        return result


def test_a_dry_run_reports_and_writes_nothing(clip, tmp_path):
    root, asset = workspace(clip, tmp_path, "ws")
    http = TestClient(create_app(root, DEFAULTS))
    got = http.post(f"/api/v1/assets/{asset}/condensed-plan", json=BODY)
    assert got.status_code == 200, got.text
    doc = got.json()
    # 2-9 + 8-12 merge into 2-12, minus the dead 4-6 -> 2-4, 6-12; 16-19; 30-40 is past the 20 s asset
    assert [(s["source_start"], s["source_end"]) for s in doc["spans"]] == [(2, 4), (6, 12), (16, 19)]
    assert [(s["output_start"], s["output_end"]) for s in doc["spans"]] == [(0, 2), (2, 8), (8, 11)]
    assert doc["totals"] == {
        "asset": 20,
        "kept": 11,
        "cut": 9,
        "cut_dead": 2,
        "cut_silence": 0,
        "sped_up": 0,
        "output": 11,
    }
    assert doc["target"]["difference"] == -1 and doc["target"]["status"] == "under_target"
    assert doc["dry_run"] is True and doc["applied"] is None and doc["dropped"][0]["reason"] == "outside_asset"
    assert not LocalProjectStore(root).timeline_exists("reel")


def test_http_cli_and_mcp_agree(clip, tmp_path):
    root, asset = workspace(clip, tmp_path, "ws")
    http = TestClient(create_app(root, DEFAULTS)).post(f"/api/v1/assets/{asset}/condensed-plan", json=BODY).json()
    out = cli(root, asset, "--dead-file", str(dead_file(tmp_path)))
    assert out.exit_code == 0, out.output
    assert json.loads(out.stdout) == http
    assert out.stdout.strip() == json.dumps(http, separators=(",", ":"), ensure_ascii=False)

    import anyio

    async def go():
        return await mcp_call(root, asset)

    result = anyio.run(go)
    assert not result.is_error, result.content
    assert result.structured_content == http


def test_over_target_is_a_warning_on_every_surface_and_empty_is_an_error(clip, tmp_path):
    root, asset = workspace(clip, tmp_path, "ws")
    http = TestClient(create_app(root, DEFAULTS))
    url = f"/api/v1/assets/{asset}/condensed-plan"
    over = http.post(url, json={**BODY, "target_seconds": 5})
    assert over.status_code == 200 and over.json()["target"]["status"] == "over_target"
    assert "condensed.over_target" in [w["code"] for w in over.json()["warnings"]]

    empty = http.post(url, json={**BODY, "keep": [{"start": 4, "end": 6}]})
    assert empty.status_code == 422 and empty.json()["code"] == "plan.empty"
    assert http.post(url, json={**BODY, "keep": [{"start": 6, "end": 2}]}).status_code == 422
    assert http.post(url, json={**BODY, "keep": []}).status_code == 422
    assert http.post(url, json={**BODY, "bogus": 1}).status_code == 422
    assert http.post("/api/v1/assets/a_0000000000000000/condensed-plan", json=BODY).status_code == 404
    assert "/api/v1/assets/{asset_id}/condensed-plan" in http.get("/openapi.json").json()["paths"]

    bad = runner.invoke(
        app,
        ["condense", asset, "--root", str(root), "--project", "reel", "--keep", "4-6", "--target-length", "5", "--json"]
        + ["--dead-file", str(dead_file(tmp_path))],
    )
    assert bad.exit_code == 1 and json.loads(bad.stdout)["code"] == "plan.empty"
    assert runner.invoke(
        app, ["condense", asset, "--root", str(root), "--project", "r", "--target-length", "5"]
    ).exit_code


def test_apply_creates_a_timeline_that_renders(clip, tmp_path):
    root, asset = workspace(clip, tmp_path, "ws")
    http = TestClient(create_app(root, DEFAULTS))
    done = http.post(f"/api/v1/assets/{asset}/condensed-plan", json={**BODY, "apply": True})
    assert done.status_code == 200, done.text
    assert done.json()["dry_run"] is False and done.json()["applied"]["action"] == "created"
    again = http.post(f"/api/v1/assets/{asset}/condensed-plan", json={**BODY, "apply": True})
    assert again.status_code == 422 and again.json()["code"] == "plan.invalid"  # already exists: nothing changed

    media, store = LocalMediaStore(root), LocalProjectStore(root)
    assert store.load_timeline("reel").revision == 1
    project, filename, out_id = timeline_service.plan_render(store, media, "reel", "out.mp4", False)
    timeline_service.run_render(project, media, out_id)
    assert probe_duration(root / filename) == pytest.approx(11, abs=0.5)


def test_cli_apply_and_mcp_apply_give_the_same_json(clip, tmp_path):
    import anyio

    root_a, asset_a = workspace(clip, tmp_path, "a")
    root_b, asset_b = workspace(clip, tmp_path, "b")
    assert asset_a == asset_b
    out = cli(root_a, asset_a, "--dead-file", str(dead_file(tmp_path)), "--apply")
    assert out.exit_code == 0, out.output
    result = anyio.run(lambda: mcp_call(root_b, asset_b, apply=True))
    assert not result.is_error and result.structured_content == json.loads(out.stdout)
    assert result.structured_content["applied"]["revision"] == 1
    assert LocalProjectStore(root_a).timeline_exists("reel") and LocalProjectStore(root_b).timeline_exists("reel")


VIDEO_BODY = {"video": "talk.mp4", "keep": KEEP, "target_seconds": 12, "dead_stretches": DEAD}


def test_a_plan_applies_to_the_videos_own_timeline_with_a_base_revision(clip, tmp_path):
    root, asset = workspace(clip, tmp_path, "ws")
    http = TestClient(create_app(root, DEFAULTS))
    url = f"/api/v1/assets/{asset}/condensed-plan"
    dry = http.post(url, json=VIDEO_BODY)
    assert dry.status_code == 200, dry.text
    doc = dry.json()
    assert doc["dry_run"] is True and doc["plan_check"]["action"] == "replaced" and doc["plan_check"]["clips"] == 3
    assert http.get("/api/v1/project/timeline", params={"path": "talk.mp4"}).json()["revision"] == 0

    stale = http.post(url, json={**VIDEO_BODY, "apply": True}, headers={"If-Match": '"5"'})
    assert stale.status_code == 409, stale.text
    done = http.post(url, json={**VIDEO_BODY, "apply": True}, headers={"If-Match": '"0"'})
    assert done.status_code == 200, done.text
    assert done.json()["applied"]["revision"] == 1
    shown = http.get("/api/v1/project/timeline", params={"path": "talk.mp4"}).json()
    assert shown["revision"] == 1
    assert [(c["in_point"], c["out_point"]) for c in shown["tracks"][0]["clips"]] == [(2, 4), (6, 12), (16, 19)]
    assert LocalProjectStore(root).list_timelines() == []  # a plan for a video makes no named project

    undone = http.post("/api/v1/project/undo", params={"path": "talk.mp4"}, headers={"If-Match": '"1"'})
    assert undone.status_code == 200, undone.text  # one apply is one undo step
    assert len(undone.json()["tracks"][0]["clips"]) == 1


def test_video_target_cli_and_mcp_match_http(clip, tmp_path):
    import anyio

    root, asset = workspace(clip, tmp_path, "ws")
    http = TestClient(create_app(root, DEFAULTS)).post(f"/api/v1/assets/{asset}/condensed-plan", json=VIDEO_BODY).json()
    flags = ["--keep", "2-9", "--keep", "8-12", "--keep", "0:16-0:19", "--keep", "30-40", "--target-length", "12"]
    out = runner.invoke(
        app,
        [
            "condense",
            asset,
            "--root",
            str(root),
            "--video",
            "talk.mp4",
            *flags,
            "--dead-file",
            str(dead_file(tmp_path)),
            "--json",
        ],
    )
    assert out.exit_code == 0, out.output
    assert json.loads(out.stdout) == http

    async def go():
        async with Client(create_server(root)) as mcp:
            return await mcp.call_tool(
                "condensed_plan",
                {"asset": asset, "keep": KEEP, "target_seconds": 12, "video": "talk.mp4", "dead_stretches": DEAD},
            )

    result = anyio.run(go)
    assert not result.is_error, result.content
    assert result.structured_content == http


def test_apply_plan_takes_a_video_on_cli_and_mcp(clip, tmp_path):
    import anyio

    root, asset = workspace(clip, tmp_path, "ws")
    plan = {
        "schema_version": 1,
        "project": "x",
        "tracks": [{"kind": "video", "clips": [{"asset": asset, "in": 1, "out": 3}]}],
    }
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan))
    out = runner.invoke(
        app, ["apply-plan", str(path), "--root", str(root), "--video", "talk.mp4", "--base-revision", "0", "--json"]
    )
    assert out.exit_code == 0, out.output
    assert json.loads(out.stdout)["revision"] == 1
    stale = runner.invoke(
        app, ["apply-plan", str(path), "--root", str(root), "--video", "talk.mp4", "--base-revision", "0", "--json"]
    )
    assert stale.exit_code == 3

    async def go():
        async with Client(create_server(root)) as mcp:
            return await mcp.call_tool(
                "apply_plan", {"plan": plan, "video": "talk.mp4", "dry_run": True, "base_revision": 1}
            )

    result = anyio.run(go)
    assert not result.is_error, result.content
    assert result.structured_content["dry_run"] is True and result.structured_content["revision"] == 2


def test_silences_size_the_plan_identically_on_http_cli_and_mcp(clip, tmp_path):
    import anyio

    root, asset = workspace(clip, tmp_path, "ws")
    media = LocalMediaStore(root)
    media.save_cache(assets.get_asset(media, asset).path, "silence", {"-35.0": [[7.0, 11.0]]})
    http = TestClient(create_app(root, DEFAULTS))
    got = http.post(
        f"/api/v1/assets/{asset}/condensed-plan", json={**BODY, "silences": {"min_silence": 1.0, "keep": 0.25}}
    )
    assert got.status_code == 200, got.text
    doc = got.json()
    assert doc["silences"]["cut_seconds"] == pytest.approx(3.5) and doc["totals"]["cut_silence"] == pytest.approx(3.5)
    assert doc["totals"]["output"] == pytest.approx(7.5) and doc["target"]["difference"] == pytest.approx(-4.5)

    out = cli(
        root,
        asset,
        "--dead-file",
        str(dead_file(tmp_path)),
        "--trim-silences",
        "--min-silence",
        "1",
        "--silence-keep",
        "0.25",
    )
    assert out.exit_code == 0, out.output
    assert json.loads(out.stdout) == doc
    result = anyio.run(lambda: mcp_call(root, asset, silences={"min_silence": 1.0, "keep": 0.25}))
    assert not result.is_error and result.structured_content == doc

    missing = workspace(clip, tmp_path, "bare")[0]
    bare = TestClient(create_app(missing, DEFAULTS)).post(
        f"/api/v1/assets/{asset}/condensed-plan", json={**BODY, "silences": {}}
    )
    assert bare.status_code == 422 and "no stored silence scan" in bare.text
    assert cli(root, asset, "--min-silence", "1").exit_code != 0
