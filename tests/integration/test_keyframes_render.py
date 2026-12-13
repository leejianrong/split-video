"""Keyframes (SPL-84) rendered with real ffmpeg: a white overlay that moves and grows over a blue main track is found
at the keyframed place at three times; opacity and volume ramps are measured the same way. Every ffmpeg call has a
hard timeout."""

import shutil
import subprocess

import numpy as np
import pytest

from split_video import assets, edit_ops, timeline_service
from split_video.local_media_store import LocalMediaStore
from split_video.local_store import LocalProjectStore

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")

RATE = 16000
LENGTH = 6
W, H = 320, 180


def _ffmpeg(*args):
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", *args], check=True, timeout=120)


def _source(path, colour):
    _ffmpeg(
        "-f", "lavfi", "-i", f"color=c={colour}:size={W}x{H}:rate=25:duration={LENGTH}",
        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate={RATE}:duration={LENGTH}",
        "-af", "volume=4", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac",
        "-shortest", str(path),
    )  # fmt: skip


def _frame(path, at):
    out = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{at}", "-i", str(path), "-frames:v", "1",
         "-vf", "format=gray", "-f", "rawvideo", "-"],
        capture_output=True, check=True, timeout=60,
    )  # fmt: skip
    return np.frombuffer(out.stdout, dtype=np.uint8).reshape(H, W)


def _marker_box(path, at):
    """(centre x, centre y, width) in pixels of the bright marker (the white overlay) in the frame at `at`."""
    ys, xs = np.nonzero(_frame(path, at) > 150)
    assert len(xs), f"no marker at {at}s"
    return (xs.min() + xs.max() + 1) / 2, (ys.min() + ys.max() + 1) / 2, xs.max() - xs.min() + 1


def _loudness(path, at, width=0.3):
    out = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{at}", "-t", f"{width}", "-i", str(path),
         "-f", "s16le", "-ac", "1", "-ar", str(RATE), "-"],
        capture_output=True, check=True, timeout=60,
    )  # fmt: skip
    samples = np.frombuffer(out.stdout, dtype="<i2").astype(float) / 32768
    return float(np.sqrt((samples**2).mean()))


@pytest.fixture
def stores(tmp_path):
    _source(tmp_path / "white.mp4", "white")
    _source(tmp_path / "blue.mp4", "blue")
    media, store = LocalMediaStore(tmp_path), LocalProjectStore(tmp_path)
    ids = {n: assets.register_path(media, f"{n}.mp4").id for n in ("white", "blue")}
    return tmp_path, media, store, ids


def _apply(media, store, name, *ops):
    edit_ops.apply_ops(media, store, {"schema_version": 1, "project": name, "ops": list(ops)})


def _overlay_project(stores, name, **static):
    tmp_path, media, store, ids = stores
    timeline_service.create_project(store, name)
    _apply(
        media,
        store,
        name,
        {"op": "add_clip", "id": "base", "asset": ids["blue"], "in": 0, "out": 5},
        {"op": "add_track", "id": "ov", "kind": "video"},
        {"op": "add_clip", "id": "mark", "track": "ov", "asset": ids["white"], "in": 0, "out": 5, "start": 0},
        {"op": "set_clip_properties", "clip": "mark", "scale": 0.2, "x": 0.2, "y": 0.5, **static},
    )
    return tmp_path, media, store


def _render(media, store, name, tmp_path):
    project = timeline_service.load_existing(store, name, media)
    timeline_service.run_render(project, media, f"{name}.mp4", width=W, height=H)
    return tmp_path / f"{name}.mp4"


def test_a_moving_and_growing_overlay_is_where_the_keyframes_say(stores):
    tmp_path, media, store = _overlay_project(stores, "move")
    _apply(
        media,
        store,
        "move",
        {"op": "set_keyframes", "clip": "mark", "property": "x", "keyframes": [{"at": 0, "value": 0.2}, {"at": 4, "value": 0.8}]},
        {"op": "set_keyframes", "clip": "mark", "property": "scale", "keyframes": [{"at": 0, "value": 0.2}, {"at": 4, "value": 0.4}]},
    )  # fmt: skip
    out = _render(media, store, "move", tmp_path)
    for at, x, scale in ((0.2, 0.2 + 0.6 * 0.05, 0.21), (2.0, 0.5, 0.3), (3.8, 0.8 - 0.6 * 0.05, 0.39)):
        cx, cy, width = _marker_box(out, at)
        assert abs(cx - W * x) <= 6, (at, cx, W * x)
        assert abs(cy - H * 0.5) <= 4, (at, cy)
        assert abs(width - W * scale) <= 8, (at, width, W * scale)


def test_the_value_is_held_after_the_last_keyframe(stores):
    tmp_path, media, store = _overlay_project(stores, "held")
    _apply(
        media,
        store,
        "held",
        {"op": "set_keyframes", "clip": "mark", "property": "y", "keyframes": [{"at": 1, "value": 0.3}, {"at": 2, "value": 0.7}]},
    )  # fmt: skip
    out = _render(media, store, "held", tmp_path)
    ys = [_marker_box(out, at)[1] for at in (0.2, 1.5, 3.5)]
    assert abs(ys[0] - H * 0.3) <= 4 and abs(ys[1] - H * 0.5) <= 5 and abs(ys[2] - H * 0.7) <= 4, ys


def test_opacity_keyframes_fade_the_overlay_over_the_picture(stores):
    tmp_path, media, store = _overlay_project(stores, "fadeout", x=0.5)
    _apply(
        media,
        store,
        "fadeout",
        {"op": "set_keyframes", "clip": "mark", "property": "opacity", "keyframes": [{"at": 0, "value": 1}, {"at": 4, "value": 0}]},
        {"op": "set_clip_properties", "clip": "mark", "scale": 0.5},
    )  # fmt: skip
    out = _render(media, store, "fadeout", tmp_path)
    centre = [float(_frame(out, at)[H // 2 - 4 : H // 2 + 4, W // 2 - 4 : W // 2 + 4].mean()) for at in (0.1, 2.0, 3.9)]
    assert centre[0] > 200 and centre[2] < 100 and 90 < centre[1] < 180, (
        centre
    )  # white, half-way, nearly blue (luma 29)


def test_volume_keyframes_ramp_the_sound(stores):
    tmp_path, media, store, ids = stores
    timeline_service.create_project(store, "vol")
    _apply(
        media,
        store,
        "vol",
        {"op": "add_clip", "id": "c", "asset": ids["blue"], "in": 0, "out": 5},
        {"op": "set_keyframes", "clip": "c", "property": "volume", "keyframes": [{"at": 0, "value": 1}, {"at": 4, "value": 0}]},
    )  # fmt: skip
    out = _render(media, store, "vol", tmp_path)
    early, middle, late = (_loudness(out, at) for at in (0.2, 2.0, 3.7))
    assert early > 0.05 and 0.3 < middle / early < 0.7 and late / early < 0.2, (early, middle, late)
