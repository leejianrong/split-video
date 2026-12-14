"""Chapters stored in a recording become markers on import and scan (SPL-171), with real ffmpeg: an mp4 and an mkv
with three chapters, and a file without any."""

import json
import subprocess
import time

import pytest
from fastapi.testclient import TestClient
from mcp import Client
from typer.testing import CliRunner

from split_video import assets, container_chapters, library, markers, project
from split_video.cli import app
from split_video.editor.app import create_app
from split_video.editor.schemas import StateParams
from split_video.ffmpeg import probe_chapters
from split_video.local_media_store import LocalMediaStore
from split_video.local_store import LocalProjectStore
from split_video.mcp_server import create_server

DEFAULTS = StateParams(silence_threshold=-35.0, min_silence_duration=2.0, min_song_length=2.0, padding=0.15)
runner = CliRunner()
pytestmark = pytest.mark.filterwarnings("ignore")
META = """;FFMETADATA1
[CHAPTER]
TIMEBASE=1/1000
START=0
END=2000
title=Intro
[CHAPTER]
TIMEBASE=1/1000
START=2000
END=4000
title=  The   demo
[CHAPTER]
TIMEBASE=1/1000
START=4000
END=6000
"""
EXPECTED = [("Intro", 0.0), ("The demo", 2.0), ("Chapter 3", 4.0)]


def _clip(path, chapters=True):
    inputs = ["-f", "lavfi", "-i", "color=c=blue:size=160x90:rate=10:duration=6"]
    meta = path.with_suffix(".txt")
    meta.write_text(META)
    extra = ["-i", str(meta), "-map_metadata", "1", "-map_chapters", "1"] if chapters else ["-map_chapters", "-1"]
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-y",
        "-v",
        "error",
        *inputs,
        *extra,
        "-pix_fmt",
        "yuv420p",
        "-c:v",
        "libx264",
        str(path),
    ]
    subprocess.run(cmd, check=True, timeout=120)


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    _clip(root / "chaptered.mp4")
    _clip(root / "chaptered.mkv")
    _clip(root / "plain.mp4", chapters=False)
    return root


def _markers(root, video):
    store, media = LocalProjectStore(root), LocalMediaStore(root)
    found = project.video_timeline(store, media, video).markers
    return [(m.name, m.at) for m in sorted(found, key=lambda m: m.at)]


def test_probe_reads_the_chapters_of_mp4_and_mkv_and_none_from_a_plain_file(workspace):
    assert [t for _, t in probe_chapters(workspace / "chaptered.mp4")] == ["Intro", "The   demo", ""]
    assert [at for at, _ in probe_chapters(workspace / "chaptered.mp4")] == [0.0, 2.0, 4.0]
    assert [at for at, _ in probe_chapters(workspace / "chaptered.mkv")] == [0.0, 2.0, 4.0]
    assert probe_chapters(workspace / "plain.mp4") == []


def test_import_makes_named_markers_at_the_source_times(workspace):
    store, media = LocalProjectStore(workspace), LocalMediaStore(workspace)
    asset = assets.register_path(media, "chaptered.mp4")
    assert container_chapters.read(media, asset) == [{"name": n, "at": at} for n, at in EXPECTED]
    result = container_chapters.import_markers(store, media, asset)
    assert result == {"asset": asset.id, "path": "chaptered.mp4", "imported": 3}
    assert _markers(workspace, "chaptered.mp4") == EXPECTED
    timeline = project.video_timeline(store, media, "chaptered.mp4")
    assert [m.status for m in markers.resolve(timeline)] == ["ok"] * 3  # shown at their place in the finished video
    assert container_chapters.import_markers(store, media, asset) is None  # nothing is added twice


def test_a_file_without_chapters_is_left_alone(workspace):
    store, media = LocalProjectStore(workspace), LocalMediaStore(workspace)
    asset = assets.register_path(media, "plain.mp4")
    assert container_chapters.import_markers(store, media, asset) is None
    assert store.load_video_timeline("plain.mp4").value is None  # no timeline was written
    assert not list(workspace.glob("*.split-video-timeline.json")) and not list(workspace.glob("plain*.json"))


def test_scan_with_a_store_imports_for_new_videos_only_and_reports_them(workspace):
    store, media = LocalProjectStore(workspace), LocalMediaStore(workspace)
    report = library.scan(media, store=store)
    body = report.to_dict()
    assert sorted(m["path"] for m in body["markers"]) == ["chaptered.mkv", "chaptered.mp4"]
    assert all(m["imported"] == 3 for m in body["markers"])
    assert _markers(workspace, "chaptered.mkv") == EXPECTED and _markers(workspace, "plain.mp4") == []
    # a marker the user removed stays removed: the file is not new on the second scan
    target = project.video_ops_target(store, media, "chaptered.mp4")
    timeline = target.load()
    target.update(lambda p: p.__class__(**{**p.__dict__, "markers": ()}), timeline.revision, "remove markers")
    again = library.scan(media, store=store).to_dict()
    assert "markers" not in again and _markers(workspace, "chaptered.mp4") == []


def test_scan_without_a_store_and_files_without_chapters_report_as_before(workspace):
    media = LocalMediaStore(workspace)
    body = library.scan(media).to_dict()
    assert "markers" not in body and len(body["added"]) == 3
    plain = workspace / "only"
    plain.mkdir()
    _clip(plain / "plain.mp4", chapters=False)
    assert "markers" not in library.scan(media, "only", store=LocalProjectStore(workspace)).to_dict()


def test_cli_scan_imports_and_says_so(workspace):
    out = runner.invoke(app, ["library", "scan", str(workspace), "--json"])
    assert out.exit_code == 0, out.output
    assert {m["path"] for m in json.loads(out.stdout)["markers"]} == {"chaptered.mkv", "chaptered.mp4"}
    assert _markers(workspace, "chaptered.mp4") == EXPECTED
    human = runner.invoke(app, ["library", "scan", str(workspace), "--folder", "."])
    assert human.exit_code == 0 and "markers" not in human.stdout  # nothing new: nothing to say


def test_cli_human_output_mentions_the_import(workspace):
    out = runner.invoke(app, ["library", "scan", str(workspace)])
    assert out.exit_code == 0 and "3 chapter(s) imported as markers" in out.stdout


def _wait(client, job_id, timeout=60.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = client.get(f"/api/v1/jobs/{job_id}").json()
        if job["state"] in ("done", "error", "cancelled"):
            return job
        time.sleep(0.05)
    raise AssertionError("scan job did not finish")


def test_the_editor_scan_job_and_an_upload_import_markers(workspace, tmp_path):
    client = TestClient(create_app(workspace, DEFAULTS))
    job = _wait(client, client.post("/api/v1/library/scan", json={}).json()["job_id"])
    assert job["state"] == "done" and {m["path"] for m in job["result"]["markers"]} == {
        "chaptered.mkv",
        "chaptered.mp4",
    }
    assert _markers(workspace, "chaptered.mkv") == EXPECTED

    fresh = tmp_path / "fresh"
    fresh.mkdir()
    client = TestClient(create_app(fresh, DEFAULTS))
    up = client.post(
        "/api/v1/assets/upload", params={"name": "upload.mp4"}, content=(workspace / "chaptered.mp4").read_bytes()
    )
    assert up.status_code == 201, up.text
    assert _markers(fresh, "upload.mp4") == EXPECTED
    plain = client.post(
        "/api/v1/assets/upload", params={"name": "p.mp4"}, content=(workspace / "plain.mp4").read_bytes()
    )
    assert plain.status_code == 201 and _markers(fresh, "p.mp4") == []
    assert not (fresh / "p.mp4.split-video-timeline.json").exists()
    dup = client.post(
        "/api/v1/assets/upload", params={"name": "upload2.mp4"}, content=(workspace / "chaptered.mp4").read_bytes()
    )
    assert dup.status_code == 201 and _markers(fresh, "upload.mp4") == EXPECTED  # still three, not six


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_mcp_scan_library_imports_markers(workspace, anyio_backend):
    async with Client(create_server(workspace)) as client:
        scan = (await client.call_tool("scan_library", {})).structured_content
        assert {m["path"] for m in scan["markers"]} == {"chaptered.mkv", "chaptered.mp4"}
    assert _markers(workspace, "chaptered.mp4") == EXPECTED
