"""Static regions of a composite recording, and the stacked 9:16 layout built from them (SPL-169, SPL-159).

A screen recording often has a webcam box baked into one corner. Both features here reuse the per-clip `crop`
(fractions of the source frame, see `timeline_ops.check_crop`), so previews and exports honour them with no render
change.

`find_overlay_region` PROPOSES the box of a baked-in overlay: it samples a few frames, keeps the edges that are
strong in nearly all of them, and looks in each corner for the inner vertical and horizontal edge of a box that is
flush with the frame corner. It returns the box, the rectangle of the recording WITHOUT it (`screen_region`, a
ready-made crop) and the evidence (a score per corner). When no flush bordered box is there (a camera tile with a
margin or no border) it falls back to the tile's own motion: the corner pixels that keep changing between samples while
the screen around them stands still. An optional hint (`hint_corner`, `hint_width`: the tile's width as a share of the
frame) limits the search to that corner and size and lowers the bar. It is a heuristic: a static window edge can look
like a box, so the caller looks at a frame (`get_frame`) before trusting it. Not finding one is a normal answer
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
ACTIVITY_LEVEL = 1.5  # mean grey-level change between samples that counts as "this pixel moves" (a still screen is 0)
MIN_FILL = 0.7  # share of the tile's box that must move; 0.55 when a hint narrows the search
MAX_OUTSIDE = 0.1  # share of the rest of the corner window allowed to move (otherwise it is not a tile)
MAX_MARGIN = 0.15  # the tile's far edges may stand this far (frame fraction) from the frame edge
HINT_WIDTH_RANGE = (0.05, 0.6)
HINT_WIDTH_TOLERANCE = 0.35  # a hinted width matches within this relative error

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


def corner_of(box: dict[str, float]) -> str:
    """The corner of the frame nearest the centre of `box`."""
    right, below = box["x"] + box["w"] / 2 > 0.5, box["y"] + box["h"] / 2 > 0.5
    return f"{'bottom' if below else 'top'}-{'right' if right else 'left'}"


def screen_region_for(box: dict[str, float]) -> dict[str, float]:
    """The larger rectangle of the frame clear of a camera `box` (a crop in fractions, flush with a corner or not)."""
    corner = corner_of(box)
    return _r6(_screen_region(_flush(box, corner), corner))


def _r6(box: dict[str, float]) -> dict[str, float]:
    return {k: round(v, 6) + 0.0 for k, v in box.items()}


def check_hint(hint_corner: str | None, hint_width: float | None) -> None:
    if hint_corner is not None and hint_corner not in CORNERS:
        raise RegionError(f"hint_corner must be one of {', '.join(CORNERS)}")
    if hint_width is not None and not HINT_WIDTH_RANGE[0] <= hint_width <= HINT_WIDTH_RANGE[1]:
        raise RegionError(f"hint_width must be between {HINT_WIDTH_RANGE[0]:g} and {HINT_WIDTH_RANGE[1]:g}")


def _width_ok(width: float, hint_width: float | None) -> bool:
    return hint_width is None or abs(width - hint_width) <= HINT_WIDTH_TOLERANCE * hint_width


def _trim_to_dense(mask: np.ndarray) -> tuple[int, int, int, int] | None:
    """The bounding box (x0, y0, x1, y1; x1 and y1 exclusive) of the dense part of `mask`: rows and columns that are
    mostly empty inside the box (a cursor, a stray line) are trimmed away, a few rounds. The first round only keeps
    rows and columns with a few moving pixels, because the tile is a small part of the corner window."""
    h, w = mask.shape
    x0, y0, x1, y1 = 0, 0, w, h
    for round_ in range(5):
        sub = mask[y0:y1, x0:x1]
        if sub.size == 0:
            return None
        if round_ == 0:  # the box is small in the window: first keep what has a few moving pixels at all
            cols = np.flatnonzero(sub.sum(axis=0) >= 3)
            rows = np.flatnonzero(sub.sum(axis=1) >= 3)
        else:
            cols = np.flatnonzero(sub.mean(axis=0) >= 0.5)
            rows = np.flatnonzero(sub.mean(axis=1) >= 0.5)
        if len(cols) == 0 or len(rows) == 0:
            return None
        nx0, nx1, ny0, ny1 = x0 + cols[0], x0 + cols[-1] + 1, y0 + rows[0], y0 + rows[-1] + 1
        if round_ and (nx0, ny0, nx1, ny1) == (x0, y0, x1, y1):
            break
        x0, y0, x1, y1 = nx0, ny0, nx1, ny1
    return x0, y0, x1, y1


def _activity_box(activity: np.ndarray, corner: str, hint_width: float | None, hinted: bool) -> dict[str, Any] | None:
    """The moving tile in `corner` of `activity` (h, w; True where the picture changes between samples): the dense
    box inside the corner window, kept only if it is mostly filled, the window around it is still, it is a plausible
    size and it stands no more than `MAX_MARGIN` from the frame edge. Returns {x, y, w, h, score} (fractions)."""
    h, w = activity.shape
    flip_x, flip_y = "right" in corner, "bottom" in corner
    win = activity[:, ::-1] if flip_x else activity
    win = win[::-1, :] if flip_y else win
    win = win[: int(h * MAX_BOX), : int(w * MAX_BOX)]
    box = _trim_to_dense(win)
    if box is None:
        return None
    x0, y0, x1, y1 = box
    bw, bh = (x1 - x0) / w, (y1 - y0) / h
    if not (MIN_BOX <= bw <= MAX_BOX and MIN_BOX <= bh <= MAX_BOX) or not _width_ok(bw, hint_width):
        return None
    if x0 / w > MAX_MARGIN or y0 / h > MAX_MARGIN:
        return None
    fill = float(win[y0:y1, x0:x1].mean())
    rest = win.size - (y1 - y0) * (x1 - x0)
    outside = float(win.sum() - win[y0:y1, x0:x1].sum()) / rest if rest else 0.0
    if fill < (0.55 if hinted else MIN_FILL) or outside > MAX_OUTSIDE:
        return None
    fx0, fy0 = (w - x1) if flip_x else x0, (h - y1) if flip_y else y0
    return {"x": fx0 / w, "y": fy0 / h, "w": bw, "h": bh, "score": fill * (1.0 - outside)}


def _flush(box: dict[str, float], corner: str) -> dict[str, float]:
    """`box` grown to the frame corner (a tile with a margin): what `_screen_region` must keep clear."""
    right, below = "right" in corner, "bottom" in corner
    return {"x": 0.0, "y": 0.0, "w": 1.0 - box["x"] if right else box["x"] + box["w"],
            "h": 1.0 - box["y"] if below else box["y"] + box["h"]}  # fmt: skip


def detect(frames: np.ndarray, hint_corner: str | None = None, hint_width: float | None = None) -> dict[str, Any]:
    """The pure half of `find_overlay_region`: `frames` is (n, h, w) grey. Returns the answer without asset fields."""
    check_hint(hint_corner, hint_width)
    n, h, w = frames.shape
    hinted = hint_corner is not None or hint_width is not None
    vert = (np.abs(np.diff(frames, axis=2)) > EDGE_STRENGTH).sum(axis=0) >= PERSISTENCE * n  # (h, w-1)
    horiz = (np.abs(np.diff(frames, axis=1)) > EDGE_STRENGTH).sum(axis=0) >= PERSISTENCE * n  # (h-1, w)
    corners = (hint_corner,) if hint_corner else CORNERS
    evidence = []
    for corner in CORNERS:
        flip_y, flip_x = "bottom" in corner, "right" in corner
        v, hz = vert, horiz
        if flip_x:
            v, hz = v[:, ::-1], hz[:, ::-1]
        if flip_y:
            v, hz = v[::-1, :], hz[::-1, :]
        # Flipping x shifts which pixel pair a step belongs to by one; the border is still within the rounding.
        found = _corner_box(v, hz) if corner in corners else None
        row: dict[str, Any] = {"corner": corner, "score": 0.0, "box": None}
        if found is not None and _width_ok(found["w"] / w, hint_width):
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
    method = "edges"
    box = best["box"]
    corner, score = best["corner"], best["score"]
    if box is None or score < MIN_SCORE:
        box = None
        # No flush bordered box: look for a tile that moves (a camera with a margin, or no border at all).
        activity = np.abs(np.diff(frames, axis=0)).mean(axis=0) > ACTIVITY_LEVEL if n > 1 else None
        if activity is not None:
            tiles = [(c, _activity_box(activity, c, hint_width, hinted)) for c in corners]
            tiles = [(c, t) for c, t in tiles if t is not None]
            if tiles:
                corner, tile = max(tiles, key=lambda ct: ct[1]["score"])
                score = round(float(tile.pop("score")), 3)
                box, method = _r6(tile), "activity"
                for row in evidence:
                    if row["corner"] == corner and score > row["score"]:
                        row.update(score=score, box=box)
    info = {"corners": evidence, "frames": n, "analysis_size": [w, h]}
    hint = {"corner": hint_corner, "width": hint_width} if hinted else None
    if box is None:
        return {"found": False, "corner": None, "confidence": best["score"], "method": None, "hint": hint,
                "overlay": None, "screen_region": None, "evidence": info}  # fmt: skip
    return {
        "found": True,
        "corner": corner,
        "confidence": score,
        "method": method,
        "hint": hint,
        "overlay": box,
        "screen_region": _r6(_screen_region(_flush(box, corner), corner)),
        "evidence": info,
    }


def find_overlay_region(
    media: MediaStore,
    asset_id: str,
    *,
    start: float | None = None,
    end: float | None = None,
    samples: int = SAMPLES,
    hint_corner: str | None = None,
    hint_width: float | None = None,
    cancel: CancelToken | None = None,
) -> dict[str, Any]:
    """Propose the box of a baked-in overlay (a webcam) in the recording `asset_id`, from `samples` frames spread over
    `start`..`end` (default: the middle 90 % of the asset). `hint_corner` (one of CORNERS) and `hint_width` (the
    tile's width as a fraction of the frame, 0.05..0.6) narrow the search. The one JSON every surface returns:

    `{asset, found, corner, confidence, method, hint, overlay, screen_region, evidence, times, next}`; `overlay` and
    `screen_region` are `{x,y,w,h}` crops (fractions of the source frame) for `set_clip_crop` / `set_clip_properties`:
    crop to `overlay` for the camera layer, to `screen_region` for the recording without it. It only proposes; look at
    the frame (`get_frame`) before applying it."""
    asset = assets.get_asset(media, asset_id)
    if not asset.has_video:
        raise FrameAudioOnlyError(f"asset {asset.id} is audio-only: it has no picture to look at")
    check_hint(hint_corner, hint_width)
    times = _times(asset.duration, start, end, samples)
    result = detect(_gray_frames(media, asset, times, cancel), hint_corner, hint_width)
    result = {"asset": asset.id, **result, "times": times}
    result["next"] = (
        "check it with get_frame (the asset, original source), then apply: set_clip_properties crop = screen_region "
        "(or overlay for the camera layer), or the stack_layout op for a 9:16 short"
        if result["found"]
        else "no stable box or moving tile in a corner; look at a frame (get_frame) and give the region yourself, or "
        "retry with hint_corner and hint_width"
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
