"""Chapter title cards render at the chapter's time, only when asked for, and the preview shows the same (SPL-157),
with real ffmpeg: a blue picture has no white pixels, so white text is easy to find."""

import json
import shutil
import subprocess

import numpy as np
import pytest
from fastapi.testclient import TestClient
from mcp import Client
from typer.testing import CliRunner

from split_video import assets, chapter_cards, preview, timeline_service
from split_video.cli import app
from split_video.editor.app import create_app
from split_video.editor.schemas import StateParams
from split_video.local_media_store import LocalMediaStore
from split_video.local_store import LocalProjectStore
from split_video.mcp_server import create_server

pytestmark = [
    pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg"),
    pytest.mark.filterwarnings("ignore"),
]
DEFAULTS = StateParams(silence_threshold=-35.0, min_silence_duration=2.0, min_song_length=2.0, padding=0.15)
runner = CliRunner()
W, H = 320, 180
CHAPTER_AT = 3.0


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def workspace(tmp_path):
    subprocess.run(
        ["ffmpeg", "-nostdin", "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c=blue:size={W}x{H}:rate=25:duration=6",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", str(tmp_path / "blue.mp4")],
        check=True, timeout=120,
    )  # fmt: skip
    store, media = LocalProjectStore(tmp_path), LocalMediaStore(tmp_path)
    timeline_service.create_project(store, "show")
    timeline_service.add_clip(store, media, "show", asset=assets.register_path(media, "blue.mp4").id)
    return tmp_path


def _add_chapter(root, at=CHAPTER_AT, title="Part Two"):
    from split_video import edit_ops

    result = edit_ops.apply_ops(
        LocalMediaStore(root), LocalProjectStore(root),
        {"schema_version": 1, "project": "show", "ops": [{"op": "add_chapter", "title": title, "at": at}]},
    )  # fmt: skip
    assert result["revision"] >= 1


def _white(data: bytes, *, still: bool = False) -> np.ndarray:
    """The luma of the picture (a jpeg/png when `still`, else a decoded frame) as a flat array."""
    out = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", "-", "-vf", f"scale={W}:{H},format=gray", "-f", "rawvideo", "-"],
        input=data, capture_output=True, check=True, timeout=60,
    )  # fmt: skip
    return np.frombuffer(out.stdout, dtype=np.uint8).reshape(H, W)


def _frame_of(path, at) -> np.ndarray:
    out = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{at}", "-i", str(path), "-frames:v", "1", "-vf", "format=gray",
         "-f", "rawvideo", "-"],
        capture_output=True, check=True, timeout=60,
    )  # fmt: skip
    return np.frombuffer(out.stdout, dtype=np.uint8).reshape(H, W)


def _text_pixels(gray: np.ndarray) -> int:
    return int((gray > 180).sum())  # blue is about 29


def _render(root, out, cards):
    store, media = LocalProjectStore(root), LocalMediaStore(root)
    project, filename, out_id = timeline_service.plan_render(
        store, media, "show", out, True, W, H, None, None, None, chapter_cards.request(cards)
    )
    timeline_service.run_render(project, media, out_id, width=W, height=H)
    return root / filename


def test_the_card_appears_at_the_chapter_time_only_when_the_option_is_on(workspace):
    _add_chapter(workspace)
    off = _render(workspace, "off.mp4", None)
    on = _render(workspace, "on.mp4", "lower_third")
    before, after, late = 2.0, CHAPTER_AT + 0.5, 5.5  # the card shows from the chapter to the end here
    assert all(_text_pixels(_frame_of(off, t)) == 0 for t in (before, after, late)), "off by default: no text"
    assert _text_pixels(_frame_of(on, before)) == 0  # the chapter has not started yet
    assert _text_pixels(_frame_of(on, after)) > 40  # the title is drawn
    assert _text_pixels(_frame_of(on, late)) > 40


def test_the_preview_frame_matches_the_export(workspace):
    _add_chapter(workspace)
    on = _render(workspace, "on.mp4", "title_card")
    store, media = LocalProjectStore(workspace), LocalMediaStore(workspace)
    project = timeline_service.load_existing(store, "show", media)
    t = CHAPTER_AT + 1.0
    shown = preview.preview_frame(
        project, media, t, width=W, source="original", chapter_cards="title_card", format="png"
    )
    plain = preview.preview_frame(project, media, t, width=W, source="original", format="png")
    exported, mine = _frame_of(on, t), _white(shown.data)
    assert _text_pixels(_white(plain.data)) == 0
    assert _text_pixels(mine) > 40 and abs(_text_pixels(mine) - _text_pixels(exported)) <= 0.2 * _text_pixels(exported)
    rows, _ = np.nonzero(mine > 180)  # a title card is in the middle of the frame, a lower third low in it
    assert H * 0.3 < rows.mean() < H * 0.7
    low = _white(preview.preview_frame(project, media, t, width=W, chapter_cards="lower_third", format="png").data)
    assert np.nonzero(low > 180)[0].mean() > H * 0.7


def test_an_unknown_mode_is_refused_before_anything_renders(workspace):
    with pytest.raises(chapter_cards.ChapterCardError):
        _render(workspace, "x.mp4", "fancy")
    assert not (workspace / "x.mp4").exists()


def test_api_cli_and_mcp_take_the_option(workspace):
    _add_chapter(workspace)
    client = TestClient(create_app(workspace, DEFAULTS))
    url = "/api/v1/compose/projects/show/preview-frame"
    t = CHAPTER_AT + 1.0
    on = client.get(url, params={"time": t, "chapter_cards": "lower_third", "format": "png", "width": W})
    off = client.get(url, params={"time": t, "format": "png", "width": W})
    assert on.status_code == 200 and off.status_code == 200 and on.headers["etag"] != off.headers["etag"]
    assert _text_pixels(_white(on.content)) > 40 and _text_pixels(_white(off.content)) == 0
    assert client.get(url, params={"time": t, "chapter_cards": "fancy"}).status_code == 422

    out = workspace / "cli.png"
    cli = runner.invoke(
        app,
        ["compose", "preview-frame", "show", str(t), "--root", str(workspace), "--chapter-cards", "title_card",
         "--out", str(out), "--width", str(W)],
    )  # fmt: skip
    assert cli.exit_code == 0, cli.output
    assert _text_pixels(_white(out.read_bytes())) > 40

    queued = client.post(
        "/api/v1/compose/render-queue",
        json={"renders": [{"project": "show", "output": "q-on.mp4", "chapter_cards": "nonsense"}]},
    )
    assert queued.status_code == 200 and queued.json()["jobs"][0]["state"] == "failed"
    render = client.post(
        "/api/v1/compose/projects/show/render", json={"output": "bad.mp4", "chapter_cards": "nonsense"}
    )
    assert render.status_code == 422

    rendered = runner.invoke(
        app,
        ["compose", "render", "show", "--root", str(workspace), "--output", "cli.mp4", "--size", f"{W}x{H}",
         "--chapter-cards", "lower_third", "--json"],
    )  # fmt: skip
    assert rendered.exit_code == 0, rendered.output
    assert json.loads(rendered.stdout)["output"] == "cli.mp4"
    assert _text_pixels(_frame_of(workspace / "cli.mp4", t)) > 40
    bad = runner.invoke(app, ["compose", "render", "show", "--root", str(workspace), "--chapter-cards", "fancy"])
    assert bad.exit_code != 0


@pytest.mark.anyio
async def test_mcp_takes_the_option(workspace):
    _add_chapter(workspace)
    t = CHAPTER_AT + 1.0
    async with Client(create_server(workspace)) as mcp:
        result = await mcp.call_tool(
            "preview_frame", {"name": "show", "time": t, "width": W, "chapter_cards": "title_card"}
        )
        assert not result.is_error, result.content
        import base64

        image = next(c for c in result.content if c.type == "image")
        assert _text_pixels(_white(base64.b64decode(image.data))) > 40
        rendered = await mcp.call_tool(
            "render_timeline",
            {"name": "show", "output": "mcp.mp4", "width": W, "height": H, "chapter_cards": "lower_third"},
        )
        assert not rendered.is_error, rendered.content
        bad = await mcp.call_tool("render_timeline", {"name": "show", "output": "bad.mp4", "chapter_cards": "fancy"})
        assert bad.is_error
    assert _text_pixels(_frame_of(workspace / "mcp.mp4", t)) > 40
