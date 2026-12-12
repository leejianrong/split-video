"""Static regions of a composite recording, and the stacked 9:16 layout built from them (SPL-169, SPL-159).

A screen recording often has a webcam box baked into one corner. Both features here reuse the per-clip `crop`
(fractions of the source frame, see `timeline_ops.check_crop`), so previews and exports honour them with no render
change.

`find_overlay_region` PROPOSES the box of a baked-in overlay: it samples a few frames, keeps the edges that are
strong in nearly all of them, and looks in each corner for the inner vertical and horizontal edge of a box that is
flush with the frame corner. It returns the box, the rectangle of the recording WITHOUT it (`screen_region`, a
ready-made crop) and the evidence (a score per corner). It is a heuristic: a static window edge can look like a
box, so the caller looks at a frame (`get_frame`) before trusting it. Not finding one is a normal answer
(`found: false`), never an error.

`stack_layout` is the pure geometry of the vertical layout: one source region fills the upper part of a 9:16
canvas and another the lower part, each cropped to its box's aspect ratio. The `stack_layout` edit op
(`edit_ops.py`) applies it to a clip. Nothing here builds paths; the media store opens the file.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np

from split_video import assets
from split_video.ffmpeg import ExtractError, _require_binary, run_cancellable
from split_video.frames import FrameAudioOnlyError
from split_video.jobs import CancelToken
from split_video.media_store import MediaStore
from split_video.timeline import TimelineError

SAMPLES = 6
MAX_SAMPLES = 12
ANALYSIS_WIDTH = 320  # frames are looked at this wide: the box edges are long straight lines, no detail needed
EDGE_STRENGTH = 24  # grey-level step that counts as an edge
PERSISTENCE = 0.8  # fraction of the sampled frames an edge must be in
MIN_BOX, MAX_BOX = 0.08, 0.5  # box width and height, as fractions of the frame
MIN_SCORE = 0.8  # how much of the box's two inner edges must be drawn
CORNERS = ("top-left", "top-right", "bottom-left", "bottom-right")

CANVAS_W, CANVAS_H = 1080, 1920  # the 9:16 canvas the stacked layout is computed for (fractions are size-free)
MIN_SHARE, MAX_SHARE = 0.2, 0.8


class RegionError(TimelineError):
    """A bad request for a region (a bad time range or sample count, an invalid layout)."""

    error_code = "region.invalid"


def _times(duration: float, start: float | None, end: float | None, samples: int) -> list[float]:
    if not 2 <= samples <= MAX_SAMPLES:
        raise RegionError(f"samples must be between 2 and {MAX_SAMPLES}")
    lo = 0.05 * duration if start is None else start
    hi = 0.95 * duration if end is None else end
    if not (0 <= lo < hi <= duration + 0.001):
        raise RegionError(f"the range must satisfy 0 <= start < end <= {duration:g} s")
    return [round(lo + (hi - lo) * (k + 0.5) / samples, 3) for k in range(samples)]


def _gray_frames(media: MediaStore, asset: assets.Asset, times: list[float], cancel: CancelToken | None) -> np.ndarray:
    assert asset.width and asset.height
    w = ANALYSIS_WIDTH
    h = max(8, round(w * asset.height / asset.width))
    ffmpeg = _require_binary("ffmpeg")
    out = []
    with media.local_path(asset.path) as path:
        for t in times:
            cmd = [
                ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-ss", f"{t:.3f}", "-i", str(path),
                "-an", "-sn", "-frames:v", "1", "-vf", f"scale={w}:{h},format=gray", "-f", "rawvideo", "-",
            ]  # fmt: skip
            result = run_cancellable(cmd, cancel, text=False)
            if result.returncode != 0 or len(result.stdout) != w * h:
                raise ExtractError(f"could not read a frame at {t:g} s of {asset.path}")
            out.append(np.frombuffer(result.stdout, np.uint8).reshape(h, w))
    return np.stack(out).astype(np.int16)


def _run_from_edge(line: np.ndarray, gap: int = 2, start_slack: int = 3) -> int:
    """Length of the run of True values that begins within `start_slack` of index 0, tolerating gaps of at most `gap`."""
    n = len(line)
    i = 0
    while i < n and not line[i] and i <= start_slack:
        i += 1
    if i >= n or not line[i]:
        return 0
    end, misses = i, 0
    while i < n:
        if line[i]:
            end, misses = i, 0
        else:
            misses += 1
            if misses > gap:
                break
        i += 1
    return end + 1


def _corner_box(vert: np.ndarray, horiz: np.ndarray) -> dict[str, Any] | None:
    """The box in the top-left corner of persistent edge masks (`vert[y, x]`: a step between x and x+1; `horiz[y, x]`:
    a step between y and y+1). Returns {w, h, score} in analysis pixels, or None."""
    h, w = vert.shape[0], horiz.shape[1]
    max_w, max_h = int(w * MAX_BOX), int(h * MAX_BOX)
    min_w, min_h = max(6, int(w * MIN_BOX)), max(6, int(h * MIN_BOX))
    cols = [(x, _run_from_edge(vert[:max_h, x])) for x in range(min_w - 1, max_w)]
    rows = [(y, _run_from_edge(horiz[y, :max_w])) for y in range(min_h - 1, max_h)]
    best_col = max((n for _, n in cols), default=0)
    best_row = max((n for _, n in rows), default=0)
    if best_col < min_h or best_row < min_w:
        return None
    # The box border is the outermost of the near-longest lines (a pattern inside the box is nearer the corner).
    x = max(x for x, n in cols if n >= 0.9 * best_col)
    y = max(y for y, n in rows if n >= 0.9 * best_row)
    box_w, box_h = x + 1, y + 1
    run_v = dict(cols)[x]
    run_h = dict(rows)[y]
    score = min(run_v / box_h, run_h / box_w, 1.0)
    # The two inner edges must meet: each one ends where the other one stands.
    if abs(run_v - box_h) > 3 or abs(run_h - box_w) > 3:
        score *= 0.5
    return {"w": box_w, "h": box_h, "score": score}


def _screen_region(box: dict[str, float], corner: str) -> dict[str, float]:
    """The largest rectangle of the frame that does not touch the overlay `box` (fractions), as a crop."""
    right = "right" in corner
    below = "bottom" in corner
    beside = {"x": box["w"] if not right else 0.0, "y": 0.0, "w": 1.0 - box["w"], "h": 1.0}  # beside the box
    above = {"x": 0.0, "y": box["h"] if not below else 0.0, "w": 1.0, "h": 1.0 - box["h"]}  # above or below it
    return max((beside, above), key=lambda r: r["w"] * r["h"])


def _r6(box: dict[str, float]) -> dict[str, float]:
    return {k: round(v, 6) + 0.0 for k, v in box.items()}


def detect(frames: np.ndarray) -> dict[str, Any]:
    """The pure half of `find_overlay_region`: `frames` is (n, h, w) grey. Returns the answer without asset fields."""
    n, h, w = frames.shape
    vert = (np.abs(np.diff(frames, axis=2)) > EDGE_STRENGTH).sum(axis=0) >= PERSISTENCE * n  # (h, w-1)
    horiz = (np.abs(np.diff(frames, axis=1)) > EDGE_STRENGTH).sum(axis=0) >= PERSISTENCE * n  # (h-1, w)
    evidence = []
    for corner in CORNERS:
        flip_y, flip_x = "bottom" in corner, "right" in corner
        v, hz = vert, horiz
        if flip_x:
            v, hz = v[:, ::-1], hz[:, ::-1]
        if flip_y:
            v, hz = v[::-1, :], hz[::-1, :]
        # Flipping x shifts which pixel pair a step belongs to by one; the border is still within the rounding.
        found = _corner_box(v, hz)
        row: dict[str, Any] = {"corner": corner, "score": 0.0, "box": None}
        if found is not None:
            box = _r6(
                {
                    "x": (w - found["w"]) / w if flip_x else 0.0,
                    "y": (h - found["h"]) / h if flip_y else 0.0,
                    "w": found["w"] / w,
                    "h": found["h"] / h,
                }
            )
            row = {"corner": corner, "score": round(float(found["score"]), 3), "box": box}
        evidence.append(row)
    best = max(evidence, key=lambda r: r["score"])
    if best["box"] is None or best["score"] < MIN_SCORE:
        return {"found": False, "corner": None, "confidence": best["score"], "overlay": None, "screen_region": None,
                "evidence": {"corners": evidence, "frames": n, "analysis_size": [w, h]}}  # fmt: skip
    box = best["box"]
    return {
        "found": True,
        "corner": best["corner"],
        "confidence": best["score"],
        "overlay": box,
        "screen_region": _r6(_screen_region(box, best["corner"])),
        "evidence": {"corners": evidence, "frames": n, "analysis_size": [w, h]},
    }


def find_overlay_region(
    media: MediaStore,
    asset_id: str,
    *,
    start: float | None = None,
    end: float | None = None,
    samples: int = SAMPLES,
    cancel: CancelToken | None = None,
) -> dict[str, Any]:
    """Propose the box of a baked-in overlay (a webcam) in the recording `asset_id`, from `samples` frames spread over
    `start`..`end` (default: the middle 90 % of the asset). The one JSON every surface returns:

    `{asset, found, corner, confidence, overlay, screen_region, evidence, times, next}`; `overlay` and
    `screen_region` are `{x,y,w,h}` crops (fractions of the source frame) for `set_clip_crop` / `set_clip_properties`:
    crop to `overlay` for the camera layer, to `screen_region` for the recording without it. It only proposes; look at
    the frame (`get_frame`) before applying it."""
    asset = assets.get_asset(media, asset_id)
    if not asset.has_video:
        raise FrameAudioOnlyError(f"asset {asset.id} is audio-only: it has no picture to look at")
    times = _times(asset.duration, start, end, samples)
    result = detect(_gray_frames(media, asset, times, cancel))
    result = {"asset": asset.id, **result, "times": times}
    result["next"] = (
        "check it with get_frame (the asset, original source), then apply: set_clip_properties crop = screen_region "
        "(or overlay for the camera layer), or the stack_layout op for a 9:16 short"
        if result["found"]
        else "no stable bordered box in a corner; look at a frame (get_frame) and give the region yourself"
    )
    return result


# --- the stacked 9:16 layout -----------------------------------------------------------------------------------------


def fit_region(region: dict[str, float], box_aspect: float, source_w: float, source_h: float) -> dict[str, float]:
    """`region` (a crop, fractions of the source) trimmed around its centre to the aspect ratio `box_aspect`
    (width / height in pixels), so it fills a box of that shape with no bars and no stretch. Never grows."""
    px_w, px_h = region["w"] * source_w, region["h"] * source_h
    if px_w / px_h > box_aspect:  # too wide: narrower
        px_w = px_h * box_aspect
    else:
        px_h = px_w / box_aspect
    w, h = px_w / source_w, px_h / source_h
    cx, cy = region["x"] + region["w"] / 2, region["y"] + region["h"] / 2
    x = min(max(cx - w / 2, region["x"]), region["x"] + region["w"] - w)
    y = min(max(cy - h / 2, region["y"]), region["y"] + region["h"] - h)
    return {"x": round(x, 6), "y": round(y, 6), "w": round(w, 6), "h": round(h, 6)}


def stack_layout(
    source_w: float,
    source_h: float,
    top: dict[str, float],
    bottom: dict[str, float],
    top_share: float | None = None,
) -> dict[str, Any]:
    """Two regions of a `source_w` x `source_h` frame mapped onto the 9:16 canvas, `top` above `bottom`.

    `top_share` is the fraction of the canvas height the top region gets (0.2..0.8); by default the height of the top
    region at full canvas width, kept between 0.3 and 0.6. Each region is trimmed around its centre to its box's
    aspect, and the result is the clip properties that draw it: `crop`, `x`, `y`, `scale` (the top region goes on the
    main track, the bottom one on an overlay track). `y` is the box centre, as a fraction of the canvas height."""
    for name, v in (("source_w", source_w), ("source_h", source_h)):
        if not math.isfinite(v) or v <= 0:
            raise RegionError(f"{name} must be above zero")
    if top_share is None:
        natural = CANVAS_W * (top["h"] * source_h) / (top["w"] * source_w) / CANVAS_H
        top_share = min(max(natural, 0.3), 0.6)
    elif isinstance(top_share, bool) or not MIN_SHARE <= top_share <= MAX_SHARE:
        raise RegionError(f"top_share must be between {MIN_SHARE:g} and {MAX_SHARE:g}")
    top_h = round(CANVAS_H * top_share / 2) * 2
    bottom_h = CANVAS_H - top_h
    return {
        "canvas": {"width": CANVAS_W, "height": CANVAS_H, "ratio": "9:16"},
        "top_share": round(top_h / CANVAS_H, 6),
        "top": {
            "crop": fit_region(top, CANVAS_W / top_h, source_w, source_h),
            "x": 0.5,
            "y": round(top_h / 2 / CANVAS_H, 6),
            "scale": 1.0,
        },
        "bottom": {
            "crop": fit_region(bottom, CANVAS_W / bottom_h, source_w, source_h),
            "x": 0.5,
            "y": round((top_h + bottom_h / 2) / CANVAS_H, 6),
            "scale": 1.0,
        },
    }
