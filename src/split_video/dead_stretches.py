"""Dead stretches: spans where nobody is talking and nothing is moving on screen (SPL-149).

`find_dead_stretches(media, asset, preset="default", ...)` returns the spans of a recording where speech is sparse AND
screen activity is low for at least `min_seconds`: a long build, an install progress bar, idle typing, a speaker who
walked away. Each span carries the signals it was judged on, so an agent can accept, trim or reject it. The list is
shaped to feed a condensed plan directly (`[{start, end, reason, signals}]`: speed these up or cut them); nothing is
cut or sped up here, and the highlight scorer's silence penalty is untouched. Like `suggest_highlights` it only reads
the stored documents through `TimeIndex` (time_index.py): nothing is decoded and no model runs.

Method (deterministic: the same stored signals give the same answer)
-------------------------------------------------------------------
1. A 1 s grid over `[start, end]` (default the whole asset): words started in each second (transcript), the screen
   activity of each second (0..1, scenes.py) and the share of each second inside a silence (silence scan).
2. A second is quiet when, over the `SMOOTH_SECONDS` (10 s) window centred on it, the words per minute are at most
   `max_words_per_minute` AND the mean activity is at most `max_activity`. A second whose own activity is above
   `SPIKE_FACTOR` (3) times `max_activity` (and at least `MIN_SPIKE`, 0.4: a cut, a window switch, a scroll) is never
   quiet, so a single event ends a wait instead of being averaged away.
3. Runs of quiet seconds are trimmed at both ends past any second with a word or with activity above `max_activity`
   (the smoothing would otherwise stretch a span about 5 s into the busy part), and kept when still at least
   `min_seconds` long. Edges are therefore accurate to about a second.
4. The signals of each span are measured on the span itself (not the smoothed window).

Signals that are not stored are skipped, not an error: without a transcript only the screen is judged (spans may then
contain talking: `notes` says so), without scene data only speech is. With neither stored `NoSignalsError` (409 over
HTTP) says which commands make them. `silence_share` is information only (it never decides a span) and is null without
a silence scan.

Presets (the defaults of the three thresholds; explicit arguments win)
---------------------------------------------------------------------
    preset    min_seconds  max_words_per_minute  max_activity
    default   30           20                    0.15
    stream    20           15                    0.20    a coding stream: idle typing and builds are dead time
    lecture   45           30                    0.10    slides barely move, so a long pause in talking counts

Activity reads about 0.0 for a still picture, 0.05 to 0.2 for typing in an otherwise still editor and 0.2 to 0.5 for
something moving (scenes.py).

The result (version 1)
----------------------
    {"version": 1, "asset": "a_...", "preset": "default",
     "params": {"min_seconds": 30.0, "max_words_per_minute": 20.0, "max_activity": 0.15, "start": 0.0, "end": 600.0,
                "smooth_seconds": 10.0},
     "signals": {"available": {...}, "missing": [{"signal", "how"}], "used": ["speech", "scenes"]},
     "spans": [{"start": 120.0, "end": 185.0, "duration": 65.0,
                "reason": "no speech and a still screen for 65 s",
                "signals": {"words_per_minute": 0.0, "word_count": 0, "activity_mean": 0.012, "activity_max": 0.08,
                            "silence_share": 0.97}}],     # a signal that was not judged is null
     "total_seconds": 65.0,
     "notes": []}
"""

from __future__ import annotations

import json
import math
from typing import Any

from split_video.media_store import MediaStore
from split_video.time_index import SIGNALS as INDEX_SIGNALS
from split_video.time_index import TimeIndex

VERSION = 1
SMOOTH_SECONDS = 10.0
SPIKE_FACTOR = 3.0
MIN_SPIKE = 0.4
DEFAULT_PRESET = "default"
_EPS = 1e-9

PRESETS: dict[str, dict[str, float]] = {
    "default": {"min_seconds": 30.0, "max_words_per_minute": 20.0, "max_activity": 0.15},
    "stream": {"min_seconds": 20.0, "max_words_per_minute": 15.0, "max_activity": 0.20},
    "lecture": {"min_seconds": 45.0, "max_words_per_minute": 30.0, "max_activity": 0.10},
}


class DeadStretchError(ValueError):
    """A bad argument (unknown preset, a threshold out of range, a bad span). The message says what is allowed."""


class NoSignalsError(DeadStretchError):
    """Neither a transcript nor screen activity is stored. The message names the commands that make them."""


def _r(value: float) -> float:
    return round(value, 3)


def _number(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise DeadStretchError(f"{name} must be a number")
    return float(value)


def _prefix(values: list[float]) -> list[float]:
    out = [0.0]
    for v in values:
        out.append(out[-1] + v)
    return out


def _describe(words_per_minute: float | None, activity_mean: float | None, seconds: float) -> str:
    parts = []
    if words_per_minute is not None:
        parts.append("no speech" if words_per_minute == 0 else f"sparse speech ({words_per_minute:g} words/min)")
    if activity_mean is not None:
        parts.append("a still screen" if activity_mean < 0.02 else f"little on screen (activity {activity_mean:g})")
    return f"{' and '.join(parts)} for {seconds:g} s"


def find_from_index(
    index: TimeIndex,
    *,
    preset: str = DEFAULT_PRESET,
    min_seconds: float | None = None,
    max_words_per_minute: float | None = None,
    max_activity: float | None = None,
    start: float | None = None,
    end: float | None = None,
) -> dict[str, Any]:
    """`find_dead_stretches` on a loaded `TimeIndex` (see the module docstring)."""
    if preset not in PRESETS:
        raise DeadStretchError(f"unknown preset {preset!r}: valid presets are {', '.join(PRESETS)}")
    base = PRESETS[preset]
    min_s = _number("min_seconds", base["min_seconds"] if min_seconds is None else min_seconds)
    max_wpm = _number(
        "max_words_per_minute", base["max_words_per_minute"] if max_words_per_minute is None else max_words_per_minute
    )
    max_act = _number("max_activity", base["max_activity"] if max_activity is None else max_activity)
    if min_s <= 0:
        raise DeadStretchError("min_seconds must be above 0")
    if max_wpm < 0:
        raise DeadStretchError("max_words_per_minute must not be negative")
    if not 0 <= max_act <= 1:
        raise DeadStretchError("max_activity must be between 0 and 1")
    duration = index.duration
    lo_t = 0.0 if start is None else _number("start", start)
    hi_t = duration if end is None else _number("end", end)
    if lo_t < 0 or hi_t > duration + _EPS or hi_t <= lo_t:
        raise DeadStretchError(f"start and end must satisfy 0 <= start < end <= {duration:g} (the asset's duration)")
    hi_t = min(hi_t, duration)

    timed_words = index.timed_words
    activity_doc = index.activity
    silences = index.silences
    used = [name for name, on in (("speech", timed_words is not None), ("scenes", activity_doc is not None)) if on]
    if not used:
        raise NoSignalsError(
            "no stored signal can find dead stretches: they need a transcript and/or screen activity. Run "
            "`split-video transcribe <target>` and/or `split-video scenes <target>` first (MCP: transcribe_asset, "
            "analyze_scenes; HTTP: POST /api/v1/assets/{id}/transcribe, .../scenes)"
        )
    notes: list[str] = []
    if timed_words is None:
        notes.append("no transcript: speech was not checked, so a span may contain talking (run transcribe)")
    if activity_doc is None:
        notes.append("no scene data: screen activity was not checked, so a span may have things moving (run scenes)")

    first = math.floor(lo_t + _EPS)
    last = math.ceil(hi_t - _EPS)  # seconds [first, last) of the grid
    n = max(0, last - first)
    words = [0.0] * n
    if timed_words is not None:
        for w_start, _, _ in timed_words:
            k = math.floor(w_start + _EPS) - first
            if 0 <= k < n and lo_t - _EPS <= w_start < hi_t:
                words[k] += 1
    activity: list[float] = [0.0] * n
    if activity_doc is not None:
        step, values = activity_doc
        for k in range(n):
            j = int((first + k) // step)
            activity[k] = values[j] if 0 <= j < len(values) else 0.0
    silent = [0.0] * n
    if silences is not None:
        for s, e in silences:
            for k in range(max(0, int(s) - first), min(n, math.ceil(e) - first)):
                silent[k] += max(0.0, min(e, first + k + 1) - max(s, first + k))

    w_sum, a_sum = _prefix(words), _prefix(activity)
    half = int(SMOOTH_SECONDS / 2)
    spike = max(MIN_SPIKE, SPIKE_FACTOR * max_act)
    quiet = []
    for k in range(n):
        a, b = max(0, k - half), min(n, k + half)
        width = max(b - a, 1)
        ok = True
        if timed_words is not None:
            ok = ok and (w_sum[b] - w_sum[a]) / width * 60 <= max_wpm + _EPS
        if activity_doc is not None:
            ok = ok and (a_sum[b] - a_sum[a]) / width <= max_act + _EPS and activity[k] <= spike
        quiet.append(ok)

    def busy(k: int) -> bool:
        return (timed_words is not None and words[k] > 0) or (activity_doc is not None and activity[k] > max_act + _EPS)

    runs: list[list[int]] = []
    k = 0
    while k < n:
        if not quiet[k]:
            k += 1
            continue
        j = k
        while j < n and quiet[j]:
            j += 1
        a, b = k, j
        while a < b and busy(a):
            a += 1
        while b > a and busy(b - 1):
            b -= 1
        k = j
        if a == b:
            continue
        # the smoothing eats into a span at both ends (a busy second within 5 s makes a second not quiet), so give
        # back every following second that is neither a word nor busy
        while a > 0 and not busy(a - 1) and not (runs and runs[-1][1] > a - 1):
            a -= 1
        while b < n and not busy(b):
            b += 1
        if runs and a <= runs[-1][1]:
            runs[-1][1] = b
        else:
            runs.append([a, b])
    spans = []
    for a, b in runs:
        s_t, e_t = max(lo_t, float(first + a)), min(hi_t, float(first + b))
        if e_t - s_t + _EPS >= min_s:
            spans.append((s_t, e_t))

    out = []
    for s_t, e_t in spans:
        a, b = round(s_t) - first, round(e_t) - first
        a, b = max(a, 0), min(b, n)
        seconds = e_t - s_t
        count = int(w_sum[b] - w_sum[a]) if timed_words is not None else None
        wpm = None if count is None else round(count / seconds * 60, 1)
        mean = None if activity_doc is None else round((a_sum[b] - a_sum[a]) / max(b - a, 1), 3)
        peak = None if activity_doc is None else (max(activity[a:b]) if b > a else 0.0)
        share = None if silences is None else round(min(1.0, sum(silent[a:b]) / seconds), 3)
        out.append(
            {
                "start": _r(s_t),
                "end": _r(e_t),
                "duration": _r(seconds),
                "reason": _describe(wpm, mean, _r(seconds)),
                "signals": {
                    "words_per_minute": wpm,
                    "word_count": count,
                    "activity_mean": mean,
                    "activity_max": None if peak is None else _r(peak),
                    "silence_share": share,
                },
            }
        )
    if not out:
        notes.append("no stretch is both quiet and still for min_seconds with these thresholds")
    available = index.available
    return {
        "version": VERSION,
        "asset": index.asset.id,
        "preset": preset,
        "params": {
            "min_seconds": _r(min_s),
            "max_words_per_minute": _r(max_wpm),
            "max_activity": _r(max_act),
            "start": _r(lo_t),
            "end": _r(hi_t),
            "smooth_seconds": SMOOTH_SECONDS,
        },
        "signals": {
            "available": {key: available[key] for key in INDEX_SIGNALS},
            "missing": index.missing,
            "used": used,
        },
        "spans": out,
        "total_seconds": _r(sum(s["duration"] for s in out)),
        "notes": notes,
    }


def find_dead_stretches(
    media: MediaStore,
    asset_id: str,
    *,
    preset: str = DEFAULT_PRESET,
    min_seconds: float | None = None,
    max_words_per_minute: float | None = None,
    max_activity: float | None = None,
    start: float | None = None,
    end: float | None = None,
) -> dict[str, Any]:
    """The dead stretches of the asset (see the module docstring). Reads the stored signals only.
    `AssetNotFoundError` for an unknown asset, `DeadStretchError` for bad arguments, `NoSignalsError` when neither a
    transcript nor scene data is stored."""
    return find_from_index(
        TimeIndex.load(media, asset_id),
        preset=preset,
        min_seconds=min_seconds,
        max_words_per_minute=max_words_per_minute,
        max_activity=max_activity,
        start=start,
        end=end,
    )


def dumps(doc: dict[str, Any]) -> str:
    """The document as the CLI's `--json` prints it: compact JSON."""
    return json.dumps(doc, separators=(",", ":"), ensure_ascii=False)
