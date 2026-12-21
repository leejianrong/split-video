"""Stacked 9:16 layout geometry, overlay detection on synthetic frames, the `stack_layout` op on both stores, and the
Shorts and Reels presets (SPL-159, SPL-160, SPL-169). No ffmpeg: see tests/integration/test_reframe.py for real renders."""

import re

import numpy as np
import pytest
from test_captions import CLASSIC, _request
from test_edit_plan import World

from split_video import captions, edit_ops, presets, reframe, timeline_service

FULL = {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}


@pytest.fixture(params=["memory", "local"])
def world(request, tmp_path):
    return World(request.param, tmp_path)


# --- geometry ---------------------------------------------------------------------------------------------------------


def test_fit_region_trims_around_the_centre_to_the_boxes_aspect():
    got = reframe.fit_region(FULL, 1.0, 640, 360)  # a square out of 16:9: full height, 56% wide, centred
    assert got["h"] == 1.0 and got["y"] == 0.0 and got["w"] == pytest.approx(0.5625, abs=1e-6)
    assert got["x"] == pytest.approx((1 - 0.5625) / 2, abs=1e-6)
    tall = reframe.fit_region({"x": 0.1, "y": 0.1, "w": 0.2, "h": 0.8}, 4.0, 1000, 1000)  # too tall: shorter
    assert tall["w"] == 0.2 and tall["h"] == pytest.approx(0.05) and 0.1 <= tall["y"] <= 0.9


def test_stack_layout_fills_the_canvas_with_two_boxes_and_matching_aspects():
    layout = reframe.stack_layout(640, 360, FULL, {"x": 0.75, "y": 0.667, "w": 0.25, "h": 0.333}, top_share=0.5)
    top, bottom = layout["top"], layout["bottom"]
    assert layout["canvas"] == {"width": 1080, "height": 1920, "ratio": "9:16"} and layout["top_share"] == 0.5
    assert (top["y"], bottom["y"]) == (0.25, 0.75) and top["x"] == bottom["x"] == 0.5
    for part, box_h in ((top, 960), (bottom, 960)):  # each crop has its box's 1080:960 shape in source pixels
        c = part["crop"]
        assert (c["w"] * 640) / (c["h"] * 360) == pytest.approx(1080 / box_h, rel=1e-3)
        assert 0 <= c["x"] and c["x"] + c["w"] <= 1 + 1e-9 and c["y"] + c["h"] <= 1 + 1e-9


def test_the_default_share_follows_the_top_region_and_stays_in_bounds():
    assert reframe.stack_layout(1920, 1080, FULL, FULL)["top_share"] == pytest.approx(
        0.3167, abs=1e-3
    )  # 16:9 at full width
    squat = {"x": 0.0, "y": 0.0, "w": 1.0, "h": 0.1}
    assert reframe.stack_layout(1920, 1080, squat, FULL)["top_share"] == pytest.approx(0.3, abs=1e-3)  # lower bound
    assert reframe.stack_layout(1000, 1000, FULL, FULL)["top_share"] == pytest.approx(0.5625, abs=1e-3)
    assert reframe.stack_layout(500, 1000, FULL, FULL)["top_share"] == pytest.approx(0.6, abs=1e-3)  # upper bound
    with pytest.raises(reframe.RegionError, match="top_share"):
        reframe.stack_layout(640, 360, FULL, FULL, top_share=0.95)


# --- detection on synthetic frames ---------------------------------------------------------------------------------


def _frames(corner="bottom-right", n=6, size=(90, 160), box=(0.25, 0.3), border=True):
    h, w = size
    rng = np.random.default_rng(1)
    bw, bh = int(w * box[0]), int(h * box[1])
    out = []
    for _ in range(n):
        f = np.full((h, w), 90, np.int16)
        x0, y0 = rng.integers(0, w - 10), rng.integers(0, h - 10)
        f[y0 : y0 + 8, x0 : x0 + 8] = 250  # a moving mark
        xs = slice(w - bw, w) if "right" in corner else slice(0, bw)
        ys = slice(h - bh, h) if "bottom" in corner else slice(0, bh)
        f[ys, xs] = rng.integers(0, 40, (bh, bw))  # the camera: dark, changing
        if border:
            f[ys, xs][:2, :] = 255
            f[ys, xs][-2:, :] = 255
            f[ys, xs][:, :2] = 255
            f[ys, xs][:, -2:] = 255
        out.append(f)
    return np.stack(out)


@pytest.mark.parametrize("corner", reframe.CORNERS)
def test_detect_finds_a_bordered_box_in_each_corner(corner):
    got = reframe.detect(_frames(corner))
    assert got["found"] and got["corner"] == corner
    box = got["overlay"]
    assert box["w"] == pytest.approx(0.25, abs=0.04) and box["h"] == pytest.approx(0.3, abs=0.04)
    assert (box["x"] == 0.0) == ("left" in corner) and (box["y"] == 0.0) == ("top" in corner)
    shown = got["screen_region"]
    assert shown["w"] * shown["h"] >= 0.7  # the larger of "beside the box" and "above or below it"


def test_detect_says_not_found_for_a_plain_screen():
    got = reframe.detect(np.full((6, 90, 160), 90, np.int16))
    assert got["found"] is False and got["overlay"] is None and got["screen_region"] is None
    assert len(got["evidence"]["corners"]) == 4


def _tile_frames(n=6, size=(180, 320), tile=(0.2, 0.21), margin=(0.02, 0.03), noise=25, corner="bottom-right", pad=120):
    """A still screen with a mark, and a noisy camera tile in a corner inside a margin; with `pad` equal to the screen grey there is no edge to see, only the motion."""
    h, w = size
    rng = np.random.default_rng(3)
    tw, th = int(w * tile[0]), int(h * tile[1])
    mx, my = int(w * margin[0]), int(h * margin[1])
    out = []
    for _ in range(n):
        f = np.full((h, w), 120, np.int16)
        f[10:20, 10:60] = 220  # still text
        xs = slice(w - mx - tw, w - mx) if "right" in corner else slice(mx, mx + tw)
        ys = slice(h - my - th, h - my) if "bottom" in corner else slice(my, my + th)
        if "bottom-right" == corner:
            f[h - th - 2 * my :, w - tw - 2 * mx :] = pad  # the margin around the tile
        f[ys, xs] = 90 + rng.integers(-noise, noise, (th, tw))  # the camera: mid grey, changing, no hard border
        out.append(f)
    return np.stack(out)


def test_detect_finds_a_tile_with_a_margin_by_its_motion():
    got = reframe.detect(_tile_frames())
    assert got["found"] and got["corner"] == "bottom-right" and got["method"] == "activity" and got["hint"] is None
    box = got["overlay"]
    assert box["w"] == pytest.approx(0.2, abs=0.03) and box["h"] == pytest.approx(0.21, abs=0.03)
    assert box["x"] + box["w"] < 1.0 and box["y"] + box["h"] < 1.0  # the margin is outside the box
    shown = got["screen_region"]
    assert shown["x"] == 0.0 and shown["w"] <= 0.8 + 1e-6 and shown["h"] == 1.0  # clear of the tile and its margin


def test_detect_finds_a_tile_in_a_dark_margin_too():
    got = reframe.detect(_tile_frames(pad=15))
    assert got["found"] and got["corner"] == "bottom-right"
    assert got["overlay"]["w"] == pytest.approx(0.2, abs=0.06)


def test_hint_narrows_the_search_and_a_wrong_hint_finds_nothing():
    frames = _tile_frames()
    ok = reframe.detect(frames, hint_corner="bottom-right", hint_width=0.2)
    assert ok["found"] and ok["hint"] == {"corner": "bottom-right", "width": 0.2}
    assert reframe.detect(frames, hint_corner="top-left")["found"] is False
    assert reframe.detect(frames, hint_width=0.4)["found"] is False  # the tile is not that wide
    assert reframe.detect(frames, hint_corner="top-left")["hint"] == {"corner": "top-left", "width": None}


def test_a_still_screen_with_a_moving_cursor_is_not_a_tile():
    frames = np.full((6, 180, 320), 120, np.int16)
    for i in range(6):
        frames[20 + i * 20 : 26 + i * 20, 30 + i * 30 : 36 + i * 30] = 250
    assert reframe.detect(frames)["found"] is False


def test_bad_hints_are_region_errors():
    with pytest.raises(reframe.RegionError, match="hint_corner"):
        reframe.detect(_tile_frames(), hint_corner="middle")
    with pytest.raises(reframe.RegionError, match="hint_width"):
        reframe.detect(_tile_frames(), hint_width=0.9)


# --- the op, on both stores ------------------------------------------------------------------------------------------


def _seed(w):
    timeline_service.create_project(w.store, "reel")
    timeline_service.add_clip(w.store, w.media, "reel", asset=w.ids["a"], in_point=10, out_point=20)
    return w.store.load_timeline("reel").tracks[0].clips[0].id


def _doc(*ops):
    return {"schema_version": 1, "project": "reel", "ops": list(ops)}


BOTTOM = {"x": 0.75, "y": 0.667, "w": 0.25, "h": 0.333}


def test_stack_layout_op_builds_both_layers(world):
    clip = _seed(world)
    done = edit_ops.apply_ops(
        world.media, world.store, _doc({"op": "stack_layout", "clip": clip, "bottom": BOTTOM, "id": "cam"})
    )
    p = world.store.load_timeline("reel")
    assert p.canvas == "9:16" and [len(t.clips) for t in p.tracks] == [1, 1]
    main, cam = p.tracks[0].clips[0], p.tracks[1].clips[0]
    assert cam.id == "cam" and cam.muted and not main.muted and (cam.in_point, cam.out_point) == (10, 20)
    assert main.y < 0.5 < cam.y and main.cropped and cam.cropped
    ids = done["results"][0]["ids"]
    assert ids == {"clip": clip, "bottom_clip": "cam", "track": p.tracks[1].id}


def test_stack_layout_op_on_an_existing_track_and_errors(world):
    clip = _seed(world)
    ops = _doc(
        {"op": "add_track", "id": "t2", "kind": "video"},
        {"op": "stack_layout", "clip": clip, "bottom": BOTTOM, "track": "t2"},
    )
    edit_ops.apply_ops(world.media, world.store, ops)
    assert [t.id for t in world.store.load_timeline("reel").tracks][1] == "t2"
    # a clip that is not on the main track is refused, and nothing is written
    bad = _doc({"op": "stack_layout", "clip": "cam2", "bottom": BOTTOM})
    with pytest.raises(edit_ops.OpsInvalidError) as caught:
        edit_ops.apply_ops(world.media, world.store, bad)
    assert caught.value.report.errors[0].code == "ops.clip.not_found"
    overlay = world.store.load_timeline("reel").tracks[1].clips[0].id
    with pytest.raises(edit_ops.OpsInvalidError) as caught:
        edit_ops.apply_ops(world.media, world.store, _doc({"op": "stack_layout", "clip": overlay, "bottom": BOTTOM}))
    assert caught.value.report.errors[0].code == "ops.stack.not_main_clip"
    with pytest.raises(edit_ops.OpsInvalidError) as caught:
        edit_ops.apply_ops(
            world.media, world.store, _doc({"op": "stack_layout", "clip": clip, "bottom": {**BOTTOM, "w": 2}})
        )
    assert caught.value.report.errors[0].code == "plan.clip.crop_invalid"


def test_stack_layout_dry_run_writes_nothing(world):
    clip = _seed(world)
    before = world.store.load_timeline("reel")
    out = edit_ops.apply_ops(
        world.media, world.store, _doc({"op": "stack_layout", "clip": clip, "bottom": BOTTOM}), dry_run=True
    )
    assert out["applied"] == 1 and world.store.load_timeline("reel") == before


# --- presets (SPL-160) ----------------------------------------------------------------------------------------------


def test_the_listing_shows_shorts_and_reels_with_limits_and_safe_areas():
    by_name = {p["name"]: p for p in presets.listing()["presets"]}
    for name, limit in (("shorts", 180.0), ("reels", 90.0)):
        p = by_name[name]
        assert (p["width"], p["height"], p["fps"]) == (1080, 1920, 30) and p["max_seconds"] == limit
        assert p["safe_area"]["bottom"] >= 0.2 and p["safe_area"]["right"] >= 0.1
    assert by_name["youtube-1080p"]["max_seconds"] is None and by_name["youtube-1080p"]["safe_area"] is None


def test_over_length_is_a_warning_with_a_code():
    reels = presets.get("reels")
    assert presets.length_warnings(reels, 90.0) == []
    (warning,) = presets.length_warnings(reels, 120.0)
    assert (
        warning["code"] == "preset.over_length"
        and warning["max_seconds"] == 90.0
        and "Instagram Reels" in warning["message"]
    )
    assert (
        presets.length_warnings(None, 9999) == [] and presets.length_warnings(presets.get("youtube-1080p"), 9999) == []
    )


def test_captions_stay_inside_the_safe_area():
    safe = presets.get("shorts").safe_area
    plain = captions.document([], CLASSIC, 1080, 1920, "DejaVu Sans")
    safe_doc = captions.document([], CLASSIC, 1080, 1920, "DejaVu Sans", safe)
    fields = lambda doc: re.search(r"Style: Caption,(.*)", doc).group(1).split(",")
    assert int(fields(plain)[20]) == round(0.10 * 1920)  # classic's own margin
    assert int(fields(safe_doc)[20]) >= round(safe["bottom"] * 1920)  # MarginV
    assert int(fields(safe_doc)[18]) >= round(safe["right"] * 1080)  # MarginL: the larger side
    top = captions.resolve_style(_request("shorts", position="top"))
    assert int(fields(captions.document([], top, 1080, 1920, "DejaVu Sans", safe))[20]) >= round(safe["top"] * 1920)
    # narrower side margins also shorten the rows
    assert captions.row_limit(CLASSIC, 1080, 1920, 0.14) <= captions.row_limit(CLASSIC, 1080, 1920)
