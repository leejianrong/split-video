"""Candidate thumbnails (SPL-156): real ffmpeg on a clip that is sharp for 3 s, blurred for 3 s and black for 3 s,
and on a timeline of two sharp clips with a cross-fade; plus the scoring on synthetic grey pictures."""

import subprocess

import numpy as np
import pytest

from split_video import assets, frames, thumbnails
from split_video import timeline_ops as ops
from split_video.local_media_store import LocalMediaStore
from split_video.timeline import empty_project

SHARP, BLURRED, BLACK = (0.0, 3.0), (3.0, 6.0), (6.0, 9.0)


def _ffmpeg(args):
    cmd = ["ffmpeg", "-nostdin", "-y", "-v", "error", *args]
    assert subprocess.run(cmd, capture_output=True, check=False, timeout=120).returncode == 0


@pytest.fixture(scope="module")
def workspace(tmp_path_factory):
    root = tmp_path_factory.mktemp("thumbs")
    src = "s=640x360:r=25:d=3"
    _ffmpeg(
        [*("-f", "lavfi", "-i", f"testsrc2={src}"), *("-f", "lavfi", "-i", f"testsrc2={src},gblur=sigma=15"),
         *("-f", "lavfi", "-i", f"color=c=black:{src}"),
         *("-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0,format=yuv420p[o]", "-map", "[o]"),
         *("-c:v", "libx264", "-g", "25", str(root / "show.mp4"))]
    )  # fmt: skip
    _ffmpeg(["-f", "lavfi", "-i", f"testsrc2={src}", "-pix_fmt", "yuv420p", "-c:v", "libx264", str(root / "a.mp4")])
    _ffmpeg(["-f", "lavfi", "-i", f"rgbtestsrc={src}", "-pix_fmt", "yuv420p", "-c:v", "libx264", str(root / "b.mp4")])
    _ffmpeg(["-f", "lavfi", "-i", "sine=duration=2", str(root / "song.mp3")])
    return LocalMediaStore(root.resolve())


def test_asset_candidates_skip_blurred_and_black_stretches(workspace):
    asset = assets.register_path(workspace, "show.mp4")
    result = thumbnails.suggest_from_asset(workspace, asset.id, count=3, width=320)
    assert 1 <= len(result.candidates) <= 3
    for c in result.candidates:
        assert SHARP[0] <= c.time < SHARP[1], c.time
        assert c.data[:3] == b"\xff\xd8\xff" and c.width == 320
    times = [c.time for c in result.candidates]
    assert all(abs(a - b) >= 0.5 for i, a in enumerate(times) for b in times[i + 1 :])  # spread out
    scores = [c.score for c in result.candidates]
    assert scores == sorted(scores, reverse=True) and all(0 <= s <= 1 for s in scores)
    assert result.rejected["blurry"] > 0 and result.rejected["flat"] > 0
    info = result.info()
    assert info["asset"] == asset.id and info["candidates"][0]["rank"] == 1 and "data" not in info["candidates"][0]


def test_range_and_png(workspace):
    asset = assets.register_path(workspace, "show.mp4")
    r = thumbnails.suggest_from_asset(workspace, asset.id, start=1.0, end=3.0, count=2, format="png", width=200)
    assert r.format == "png" and r.start == 1.0 and r.end == 3.0
    assert all(1.0 <= c.time <= 3.0 and c.data[:4] == b"\x89PNG" for c in r.candidates)
    nothing = thumbnails.suggest_from_asset(workspace, asset.id, start=6.5, end=9.0, count=2)
    assert nothing.candidates == [] and nothing.rejected["flat"] > 0


def test_a_scene_cut_is_a_transition(workspace, monkeypatch):
    asset = assets.register_path(workspace, "show.mp4")
    cut = {"scenes": [{"time": 1.5, "kind": "cut"}, {"time": 2.0, "kind": "screen"}]}
    monkeypatch.setattr(thumbnails.scenes, "load", lambda media, asset_id: cut)
    r = thumbnails.suggest_from_asset(workspace, asset.id, start=0, end=3, count=6)
    assert r.rejected["transition"] > 0
    assert all(abs(c.time - 1.5) > thumbnails.CUT_MARGIN - 0.05 for c in r.candidates)


def test_argument_errors(workspace):
    asset = assets.register_path(workspace, "show.mp4")
    song = assets.register_path(workspace, "song.mp3")
    for kwargs, exc in (
        ({"count": 0}, frames.FrameArgumentError),
        ({"count": 99}, frames.FrameArgumentError),
        ({"width": 1}, frames.FrameArgumentError),
        ({"format": "gif"}, frames.FrameArgumentError),
        ({"source": "proxy"}, frames.FrameArgumentError),
        ({"start": -1}, frames.FrameTimeError),
        ({"start": 5, "end": 4}, frames.FrameTimeError),
        ({"end": 99}, frames.FrameTimeError),
    ):
        with pytest.raises(exc):
            thumbnails.suggest_from_asset(workspace, asset.id, **kwargs)
    with pytest.raises(frames.FrameAudioOnlyError):
        thumbnails.suggest_from_asset(workspace, song.id)


def _project(media):
    ids = {n: assets.register_path(media, f"{n}.mp4").id for n in ("a", "b")}
    p = empty_project()
    main = p.tracks[0].id
    p, _ = ops.add_clip(p, main, "a.mp4", 3.0, asset=ids["a"])
    p, second = ops.add_clip(p, main, "b.mp4", 3.0, asset=ids["b"])
    return ops.set_transition(p, second.id, "crossfade", 1.0)


def test_timeline_candidates_avoid_the_crossfade_and_the_edges(workspace):
    project = _project(workspace)
    zones = thumbnails.timeline_cuts(project)
    assert zones  # the ends of both clips and the cross-fade
    result = thumbnails.suggest_from_project(project, workspace, name="p", count=4, width=320)
    assert result.kind == "project" and result.revision == project.revision and result.candidates
    assert result.rejected["transition"] > 0
    for c in result.candidates:
        assert not any(a <= c.time <= b for a, b in zones), (c.time, zones)
        assert c.width == 320
    assert result.info()["project"] == "p"


def _grey(seed, blur=False):
    rng = np.random.default_rng(seed)
    g = rng.integers(0, 256, (90, 160)).astype(np.float32)
    if blur:
        for _ in range(40):
            g = (g + np.roll(g, 1, 0) + np.roll(g, -1, 0) + np.roll(g, 1, 1) + np.roll(g, -1, 1)) / 5
    return g


def test_sharpness_and_selection_on_synthetic_pictures():
    assert thumbnails.sharpness(_grey(1)) > thumbnails.MIN_SHARPNESS > thumbnails.sharpness(_grey(1, blur=True))
    samples = [thumbnails._Sample(float(i), _grey(i, blur=i in (2, 5))) for i in range(8)]
    chosen, rejected = thumbnails.select(samples, lambda t: t == 4, count=3, span=8.0)
    times = [row[0].time for row in chosen]
    assert 2.0 not in times and 5.0 not in times and 4.0 not in times
    assert rejected["transition"] == 1 and rejected["blurry"] + rejected["flat"] == 2 and len(times) == 3
    assert all(abs(a - b) >= 8 / 6 for i, a in enumerate(times) for b in times[i + 1 :])
    flat = [thumbnails._Sample(0.0, np.full((90, 160), 128, np.float32))]
    assert thumbnails.select(flat, lambda t: False, 1, 1.0) == ([], {"blurry": 0, "flat": 1, "transition": 0})
