"""Candidate thumbnail frames: a few times worth looking at, each with its still (SPL-156).

`suggest_from_asset(media, asset_id, ...)` looks at a library asset, `suggest_from_project(project, media, ...)` at the
final cut of a timeline project (the export's own composite, as `preview.py` draws it). Either returns up to `count`
`Candidate`s, best first: `time`, `score` and the still's bytes. The HTTP routes, the CLI (`split-video thumbnails`) and
the MCP tool (`suggest_thumbnails`) are thin adapters; the stills are the same pictures `get_frame` /
`preview_frame` give, so an agent can ask for a bigger one at a candidate's time.

How a frame is chosen
---------------------
No face model and no learned scorer: a handful of cheap measurements on small grey pictures.

1. `[start, end)` is cut into `samples` equal sub-intervals (`count * 6`, 12..`MAX_SAMPLES`) and one frame is taken at
   the centre of each (analysed at `ANALYSIS_WIDTH` px wide).
2. A frame is rejected when it is *blurry* (variance of its Laplacian below `MIN_SHARPNESS`: motion blur, a defocused
   shot, a dissolve mid-way), *flat* (almost one grey level: a black or white card, a fade) or sits in a *transition*:
   within `CUT_MARGIN` seconds of a cut. On a timeline the cuts are exact (clip boundaries on the video tracks,
   the length of a crossfade, a fade in or out); on an asset they are the scene cuts if `scenes` has analysed it.
3. The rest score `0.7 * sharpness + 0.3 * change`: `sharpness` is the Laplacian variance relative to the sharpest
   frame of the sample, `change` is how much the picture differs from the previous sample (mean absolute grey
   difference, 32 levels or more = 1), so a moment where something happens beats the third frame of a static shot.
4. The best frame is taken, then the next best that is at least `(end - start) / (2 * count)` seconds from every
   one taken, until `count` or no frame is left. Fewer than `count` come back when the video has fewer good
   frames; none is a normal answer (`rejected` says why).

The chosen times are then rendered again at `width` px (default 640) for the result's stills.
"""

from __future__ import annotations

import math
import subprocess
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from split_video import assets, frames, preview, scenes
from split_video.ffmpeg import ExtractError, _require_binary
from split_video.jobs import CancelToken
from split_video.media_store import MediaStore
from split_video.timeline import Project

DEFAULT_COUNT = 5
MAX_COUNT = 12
MAX_SAMPLES = 72
MIN_SAMPLES = 12
SAMPLES_PER_CANDIDATE = 6
ANALYSIS_WIDTH = 320
DEFAULT_WIDTH = 640
MIN_SHARPNESS = 20.0  # variance of the Laplacian of a 320 px grey frame (0..255) below which a frame is blurry
MIN_CONTRAST = 8.0  # standard deviation of the grey levels below which a frame is flat
CUT_MARGIN = 0.4  # seconds either side of a cut that are a transition
CHANGE_FULL = 32.0  # mean absolute grey difference that counts as the biggest change
SHARPNESS_WEIGHT = 0.7
WORKERS = 4
TIMEOUT = 30.0
SOURCES = frames.SOURCES


@dataclass(frozen=True)
class Candidate:
    time: float  # seconds of the frame (asset time, or timeline time for a project)
    score: float  # 0..1, higher is better
    sharpness: float  # variance of the Laplacian (see the module docstring)
    change: float  # 0..1
    data: bytes  # the still, encoded
    width: int
    height: int

    def info(self) -> dict[str, Any]:
        return {
            "time": self.time,
            "score": self.score,
            "sharpness": self.sharpness,
            "change": self.change,
            "width": self.width,
            "height": self.height,
            "bytes": len(self.data),
        }


@dataclass(frozen=True)
class Suggestions:
    kind: str  # "asset" or "project"
    target: str  # the asset id or the project name
    revision: int | None  # of the project (None for an asset)
    start: float
    end: float
    duration: float
    source: str  # "proxy", "original" or "mixed"
    mime: str
    format: str
    samples: int  # frames looked at
    rejected: dict[str, int]  # reason -> count: "blurry", "flat", "transition", "unreadable"
    candidates: list[Candidate] = field(default_factory=list)

    def info(self) -> dict[str, Any]:
        """Everything but the image bytes (what the HTTP JSON, the CLI's `--json` and the MCP text block say)."""
        out: dict[str, Any] = {
            ("asset" if self.kind == "asset" else "project"): self.target,
            "start": self.start,
            "end": self.end,
            "duration": self.duration,
            "source": self.source,
            "mime": self.mime,
            "format": self.format,
            "samples": self.samples,
            "rejected": self.rejected,
            "candidates": [{"rank": i + 1, **c.info()} for i, c in enumerate(self.candidates)],
        }
        if self.revision is not None:
            out["revision"] = self.revision
        return out


@dataclass(frozen=True)
class _Sample:
    time: float
    grey: np.ndarray


def _decode_grey(data: bytes, width: int, height: int) -> np.ndarray | None:
    if width <= 0 or height <= 0:
        return None
    cmd = [
        _require_binary("ffmpeg"), "-nostdin", "-hide_banner", "-loglevel", "error", "-i", "-",
        "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-",
    ]  # fmt: skip
    try:
        result = subprocess.run(cmd, input=data, capture_output=True, check=False, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        return None
    if result.returncode != 0 or len(result.stdout) != width * height:
        return None
    return np.frombuffer(result.stdout, dtype=np.uint8).reshape(height, width).astype(np.float32)


def sharpness(grey: np.ndarray) -> float:
    """Variance of the Laplacian: high for a picture with crisp edges, near 0 for a blurred or flat one."""
    if grey.shape[0] < 3 or grey.shape[1] < 3:
        return 0.0
    lap = 4 * grey[1:-1, 1:-1] - grey[:-2, 1:-1] - grey[2:, 1:-1] - grey[1:-1, :-2] - grey[1:-1, 2:]
    return float(lap.var())


def _change(a: np.ndarray, b: np.ndarray) -> float:
    if a.shape != b.shape:
        return 0.0
    return min(1.0, float(np.abs(a - b).mean()) / CHANGE_FULL)


def select(
    samples: list[_Sample], cuts: Callable[[float], bool], count: int, span: float
) -> tuple[list[tuple[_Sample, float, float, float]], dict[str, int]]:
    """The chosen `(sample, score, sharpness, change)` tuples best first, and the rejection counts (module docstring,
    steps 2 to 4). `cuts(t)` says whether time `t` is in a transition."""
    rejected = {"blurry": 0, "flat": 0, "transition": 0}
    kept: list[tuple[_Sample, float, float]] = []
    for i, s in enumerate(samples):
        other = samples[i - 1] if i > 0 else samples[i + 1] if len(samples) > 1 else s
        change = _change(s.grey, other.grey)
        if cuts(s.time):
            rejected["transition"] += 1
        elif float(s.grey.std()) < MIN_CONTRAST:
            rejected["flat"] += 1
        elif (sharp := sharpness(s.grey)) < MIN_SHARPNESS:
            rejected["blurry"] += 1
        else:
            kept.append((s, sharp, change))
    if not kept:
        return [], rejected
    top = max(sharp for _, sharp, _ in kept)
    scored = sorted(
        (
            (s, SHARPNESS_WEIGHT * sharp / top + (1 - SHARPNESS_WEIGHT) * change, sharp, change)
            for s, sharp, change in kept
        ),
        key=lambda row: -row[1],
    )
    gap = span / (2 * count)
    chosen: list[tuple[_Sample, float, float, float]] = []
    for row in scored:
        if all(abs(row[0].time - c[0].time) >= gap for c in chosen):
            chosen.append(row)
            if len(chosen) == count:
                break
    return chosen, rejected


def timeline_cuts(project: Project) -> list[tuple[float, float]]:
    """The spans of a timeline's final cut that are not a stable picture: around every clip boundary on the video
    tracks, the whole of a crossfade, a fade in and a fade out."""
    zones: list[tuple[float, float]] = []
    for track in project.tracks:
        if track.kind != "video":
            continue
        for clip in track.clips:
            fade_in = max(clip.fade_in, clip.transition_duration if clip.transition == "crossfade" else 0.0)
            zones.append((clip.start - CUT_MARGIN, clip.start + fade_in + CUT_MARGIN))
            zones.append((clip.end - clip.fade_out - CUT_MARGIN, clip.end + CUT_MARGIN))
    return zones


def _in_zones(zones: list[tuple[float, float]]) -> Callable[[float], bool]:
    return lambda t: any(a <= t <= b for a, b in zones)


def _check(count: int, start: float, end: float | None, duration: float, width: int, fmt: str, source: str):
    fmt = frames.normalize_format(fmt)
    if source not in SOURCES:
        raise frames.FrameArgumentError(f"unknown source {source!r}: use auto or original")
    if not 1 <= count <= MAX_COUNT:
        raise frames.FrameArgumentError(f"count must be between 1 and {MAX_COUNT}")
    if not 2 <= width <= frames.MAX_DIMENSION:
        raise frames.FrameArgumentError(f"width must be between 2 and {frames.MAX_DIMENSION} pixels")
    if math.isnan(start) or start < 0:
        raise frames.FrameTimeError(f"start must be 0 or more seconds, not {start}")
    stop = duration if end is None else end
    if stop > duration + frames.END_TOLERANCE:
        raise frames.FrameTimeError(f"end {stop:g} s is past the end, which is {duration:g} s long")
    stop = min(stop, duration)
    if not start < stop:
        raise frames.FrameTimeError(f"start {start:g} s must be before end {stop:g} s")
    return fmt, stop


def _run(
    render: Callable[[float, int, str], Any],
    cuts: Callable[[float], bool],
    *,
    start: float,
    end: float,
    count: int,
    width: int,
    fmt: str,
    cancel: CancelToken | None,
) -> tuple[list[tuple[Any, float, float, float]], dict[str, int], int, set[str]]:
    n = min(MAX_SAMPLES, max(MIN_SAMPLES, count * SAMPLES_PER_CANDIDATE))
    step = (end - start) / n
    times = [start + (i + 0.5) * step for i in range(n)]

    def look(t: float) -> _Sample | None:
        if cancel is not None:
            cancel.raise_if_cancelled()
        try:
            f = render(t, ANALYSIS_WIDTH, "jpeg")
        except ExtractError:
            return None
        grey = _decode_grey(f.data, f.width, f.height)
        return None if grey is None else _Sample(f.time, grey)

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        looked = list(pool.map(look, times))
    samples = [s for s in looked if s is not None]
    if not samples:
        raise ExtractError("could not read any frame to choose a thumbnail from")
    chosen, rejected = select(samples, cuts, count, end - start)
    rejected["unreadable"] = n - len(samples)

    def still(row: tuple[_Sample, float, float, float]) -> Any:
        if cancel is not None:
            cancel.raise_if_cancelled()
        return render(row[0].time, width, fmt)

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        stills = list(pool.map(still, chosen))
    return [(f, *row[1:]) for f, row in zip(stills, chosen, strict=True)], rejected, n, {f.source for f in stills}


def _result(
    kind: str,
    target: str,
    revision: int | None,
    start: float,
    end: float,
    duration: float,
    fmt: str,
    done: tuple[list[tuple[Any, float, float, float]], dict[str, int], int, set[str]],
    source: str,
) -> Suggestions:
    rows, rejected, n, kinds = done
    return Suggestions(
        kind=kind,
        target=target,
        revision=revision,
        start=round(start, 3),
        end=round(end, 3),
        duration=round(duration, 3),
        source=kinds.pop() if len(kinds) == 1 else "mixed" if kinds else source,
        mime=frames.FORMATS[fmt],
        format=fmt,
        samples=n,
        rejected=rejected,
        candidates=[
            Candidate(
                time=round(f.time, 3),
                score=round(score, 3),
                sharpness=round(sharp, 1),
                change=round(change, 3),
                data=f.data,
                width=f.width,
                height=f.height,
            )
            for f, score, sharp, change in rows
        ],
    )


def suggest_from_asset(
    media: MediaStore,
    asset_id: str,
    *,
    start: float = 0.0,
    end: float | None = None,
    count: int = DEFAULT_COUNT,
    width: int = DEFAULT_WIDTH,
    format: str = "jpeg",
    source: str = "auto",
    cancel: CancelToken | None = None,
) -> Suggestions:
    """Candidate thumbnails of the asset's `[start, end)` (default: all of it). Raises `frames.FrameArgumentError`,
    `frames.FrameTimeError`, `frames.FrameAudioOnlyError`, `AssetNotFoundError` / `SourceNotFoundError`,
    `ExtractError` and `JobCancelledError`."""
    asset = assets.get_asset(media, asset_id)
    if not asset.has_video:
        raise frames.FrameAudioOnlyError(f"asset {asset.id} is audio-only: it has no picture to choose from")
    fmt, stop = _check(count, start, end, asset.duration, width, format, source)
    document = scenes.load(media, asset.id)
    found = (
        [s["time"] for s in scenes.scenes_between(document, start, stop) if s.get("kind") == "cut"] if document else []
    )
    cuts = _in_zones([(t - CUT_MARGIN, t + CUT_MARGIN) for t in found])

    def render(t: float, w: int, f: str) -> frames.Frame:
        return frames.extract_frame(media, asset.id, t, width=w, format=f, source=source, cancel=cancel)

    done = _run(render, cuts, start=start, end=stop, count=count, width=width, fmt=fmt, cancel=cancel)
    return _result("asset", asset.id, None, start, stop, asset.duration, fmt, done, source)


def suggest_from_project(
    project: Project,
    media: MediaStore,
    *,
    name: str = "",
    start: float = 0.0,
    end: float | None = None,
    count: int = DEFAULT_COUNT,
    width: int = DEFAULT_WIDTH,
    format: str = "jpeg",
    source: str = "auto",
    preset: str | None = None,
    fit: str | None = None,
    cancel: CancelToken | None = None,
) -> Suggestions:
    """Candidate thumbnails of the timeline's final cut (times are timeline seconds). `preset` and `fit` are the
    export's, as in `preview.preview_frame`. Raises what that does, plus `frames.FrameArgumentError` for a bad
    count and `JobCancelledError`."""
    fmt, stop = _check(count, start, end, project.duration, width, format, source)
    cuts = _in_zones(timeline_cuts(project))

    def render(t: float, w: int, f: str) -> preview.PreviewFrame:
        return preview.preview_frame(
            project, media, t, name=name, width=w, preset=preset, fit=fit, format=f, source=source
        )

    done = _run(render, cuts, start=start, end=stop, count=count, width=width, fmt=fmt, cancel=cancel)
    return _result("project", name, project.revision, start, stop, project.duration, fmt, done, source)
