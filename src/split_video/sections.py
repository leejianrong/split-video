"""Sections: minutes-long parts of a recording for cutting a long video down (SPL-178).

`find_sections(media, asset)` proposes contiguous spans of 2 to 10 minutes (configurable) that cover roughly one
topic or activity, so an agent can read a list of 15 to 40 sections of a two hour stream, keep some and hand them to the
condensed plan (`condensed_plan.py`) as keep spans. Highlights (`highlights.py`) are 20 to 30 second moments for
Shorts; sections are the building blocks of a 15 to 20 minute cut. Nothing is decoded and no model runs: like the dead
stretch finder it reads the stored signals through `TimeIndex`. Nothing is cut here.

Method (deterministic: the same stored signals give the same answer)
-------------------------------------------------------------------
1. Candidate boundaries every `STEP_SECONDS` (30 s). Each gets a strength from 0 to 1 from the evidence there is:
   - topic shift (transcript): one minus the cosine similarity of the content words in the `context_seconds` (120 s)
     before and after. Content words are lower-case, at least 4 letters and not stopwords. Judged only when each side
     has at least `MIN_CONTEXT_WORDS` (12) of them: a silent stretch has no topic.
   - screen shift (on-screen text): one minus the Jaccard overlap of the words on screen before and after.
   - scene bursts: the number of scene cuts within 20 s of the candidate, as a share of `BURST_CUTS` (4).
   The strength is the weighted mean of the signals judged (topic 0.5, screen 0.3, bursts 0.2), so a recording with no
   on-screen text is judged by speech and bursts alone.
2. Dead stretches (`dead_stretches.py`, the preset you pick) are hard boundaries: a section never runs through one
   (`dead_stretches=false` ignores them). Their start and end are boundaries with strength 1.
3. At most `duration / target_seconds - 1` soft boundaries are taken (default `target_seconds` 300, so a 97 minute
   recording gets about 20 sections), strongest first, when they are at least `min_seconds` from every boundary already
   taken and at least `min_strength` (0.35) strong. How many is capped because on real speech almost any two
   neighbouring windows differ: strengths are high everywhere, so the cap, not a threshold, sets how fine the sections
   are. Ask for smaller sections with a smaller `target_seconds`. A section still longer than `max_seconds` is split at
   its strongest candidate, or in the middle when it has none. A last piece shorter than `min_seconds` joins its
   neighbour.
4. Each section is described by the signals it was made from, and given a `score` that ranks how worth keeping it is.
   The score is a plain weighted sum, shown in `score_parts`, meant for ordering, not a verdict:
   speech (0.4: words per minute over 120, capped at 1), screen (0.25: mean activity over 0.3, capped), novelty
   (0.2: the boundary strength that opened it), minus 0.5 times the share of the section that is dead.

The result (version 1)
----------------------
    {"version": 1, "asset": "a_...", "params": {...}, "signals": {"available", "missing", "used"},
     "sections": [{"index": 1, "start": 0.0, "end": 372.0, "duration": 372.0, "rank": 3, "score": 0.41,
                   "score_parts": {"speech": 0.19, "screen": 0.1, "novelty": 0.12, "dead": 0.0},
                   "title_hint": "poker, table, demo", "key_terms": [...], "screen_terms": [...],
                   "opening": "first words said ...", "starts_because": ["start", "topic shift 0.62"],
                   "signals": {"words": 410, "words_per_minute": 66.1, "activity_mean": 0.1, "activity_max": 0.6,
                               "silence_share": 0.5, "dead_share": 0.0, "scene_cuts": 12}}],
     "total_seconds": 5808.8, "notes": []}

Every section is `{start, end, ...}`, so a list of them is a valid `keep` for the condensed plan. A signal that was not
judged is null.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from typing import Any

from split_video import dead_stretches as dead_module
from split_video.media_report import STOPWORDS
from split_video.media_store import MediaStore
from split_video.time_index import SIGNALS as INDEX_SIGNALS
from split_video.time_index import TimeIndex

VERSION = 1
STEP_SECONDS = 30.0
MIN_CONTEXT_WORDS = 12
BURST_RADIUS = 20.0
BURST_CUTS = 4
MIN_TERM_LENGTH = 4
TERMS_SHOWN = 5
OPENING_CHARS = 160
DEFAULTS = {
    "target_seconds": 300.0,
    "min_seconds": 120.0,
    "max_seconds": 600.0,
    "context_seconds": 120.0,
    "min_strength": 0.35,
}
WEIGHTS = {"topic": 0.5, "screen": 0.3, "bursts": 0.2}
_WORD = re.compile(r"[a-z][a-z0-9'-]+")
_EPS = 1e-9


class SectionError(ValueError):
    """A bad argument. The message says what is allowed."""


class NoSignalsError(SectionError):
    """No transcript, screen text or scene data is stored. The message names the commands that make them."""


def _r(value: float) -> float:
    return round(value, 3)


def _number(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise SectionError(f"{name} must be a number")
    return float(value)


def _terms(text: str) -> list[str]:
    return [w for w in _WORD.findall(text.lower()) if len(w) >= MIN_TERM_LENGTH and w not in STOPWORDS]


def _cosine(a: Counter[str], b: Counter[str]) -> float:
    if not a or not b:
        return 0.0
    dot = sum(v * b[k] for k, v in a.items() if k in b)
    return dot / (math.sqrt(sum(v * v for v in a.values())) * math.sqrt(sum(v * v for v in b.values())))


def _distinct(counts: Counter[str], documents: list[Counter[str]], n: int) -> list[str]:
    """The `n` terms that most set `counts` apart from the other sections: frequency times inverse section frequency."""
    total = len(documents)
    scored = []
    for term, tf in counts.items():
        df = sum(1 for d in documents if term in d)
        scored.append((tf * math.log(1 + total / df), term))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [t for _, t in scored[:n]]


def find_from_index(
    index: TimeIndex,
    *,
    min_seconds: float | None = None,
    max_seconds: float | None = None,
    target_seconds: float | None = None,
    context_seconds: float | None = None,
    min_strength: float | None = None,
    use_dead_stretches: bool = True,
    dead_preset: str = dead_module.DEFAULT_PRESET,
) -> dict[str, Any]:
    """`find_sections` on a loaded `TimeIndex` (see the module docstring)."""
    min_s = _number("min_seconds", DEFAULTS["min_seconds"] if min_seconds is None else min_seconds)
    max_s = _number("max_seconds", DEFAULTS["max_seconds"] if max_seconds is None else max_seconds)
    target = _number("target_seconds", DEFAULTS["target_seconds"] if target_seconds is None else target_seconds)
    context = _number("context_seconds", DEFAULTS["context_seconds"] if context_seconds is None else context_seconds)
    strength_floor = _number("min_strength", DEFAULTS["min_strength"] if min_strength is None else min_strength)
    if min_s < 10:
        raise SectionError("min_seconds must be at least 10")
    if max_s < 2 * min_s:
        raise SectionError("max_seconds must be at least twice min_seconds")
    if target < min_s:
        raise SectionError("target_seconds must be at least min_seconds")
    if context < STEP_SECONDS:
        raise SectionError(f"context_seconds must be at least {STEP_SECONDS:g}")
    if not 0 <= strength_floor <= 1:
        raise SectionError("min_strength must be between 0 and 1")
    duration = index.duration
    if duration < min_s:
        raise SectionError(f"the recording ({duration:g} s) is shorter than min_seconds ({min_s:g})")

    timed = index.timed_words
    states = index.text_states
    cuts = index.cuts
    activity_doc = index.activity
    silences = index.silences
    used = [
        name
        for name, on in (("speech", timed is not None), ("ocr", states is not None), ("scenes", cuts is not None))
        if on
    ]
    if not used:
        raise NoSignalsError(
            "no stored signal can find sections: they need a transcript, on-screen text and/or scene data. Run "
            "`split-video transcribe <target>`, `ocr` and/or `scenes` first (MCP: transcribe_asset, read_screen_text, "
            "analyze_scenes; HTTP: POST /api/v1/assets/{id}/transcribe, .../ocr, .../scenes)"
        )
    notes: list[str] = []
    if timed is None:
        notes.append("no transcript: topics were not judged (run transcribe)")
    if states is None:
        notes.append("no on-screen text: screen changes were not judged (run ocr)")
    if cuts is None:
        notes.append("no scene data: bursts of scene changes were not judged (run scenes)")

    word_terms = [(s, _terms(w)) for s, _, w in timed] if timed is not None else []
    word_times = [s for s, ts in word_terms for _ in ts]
    word_flat = [t for _, ts in word_terms for t in ts]
    screen = [(st["time"], st["until"], set(_terms(st["text"]))) for st in states] if states is not None else []

    def spoken(a: float, b: float) -> Counter[str]:
        lo, hi = _bisect(word_times, a), _bisect(word_times, b)
        return Counter(word_flat[lo:hi])

    def on_screen(a: float, b: float) -> set[str]:
        out: set[str] = set()
        for t0, t1, words in screen:
            if t1 > a and t0 < b:
                out |= words
        return out

    cut_times = [t for t, _ in cuts] if cuts is not None else []

    def strength(t: float) -> tuple[float, list[str]]:
        parts: dict[str, float] = {}
        why: list[str] = []
        if timed is not None:
            before, after = spoken(t - context, t), spoken(t, t + context)
            if sum(before.values()) >= MIN_CONTEXT_WORDS and sum(after.values()) >= MIN_CONTEXT_WORDS:
                parts["topic"] = 1 - _cosine(before, after)
                why.append(f"topic shift {parts['topic']:.2f}")
        if states is not None:
            b, a = on_screen(t - context, t), on_screen(t, t + context)
            if b and a:
                parts["screen"] = 1 - len(b & a) / len(b | a)
                why.append(f"screen change {parts['screen']:.2f}")
        if cuts is not None:
            n = _bisect(cut_times, t + BURST_RADIUS) - _bisect(cut_times, t - BURST_RADIUS)
            parts["bursts"] = min(1.0, n / BURST_CUTS)
            if n:
                why.append(f"{n} scene changes")
        weight = sum(WEIGHTS[k] for k in parts)
        return (sum(WEIGHTS[k] * v for k, v in parts.items()) / weight if weight else 0.0), why

    dead: list[dict[str, Any]] = []
    if use_dead_stretches:
        try:
            dead = dead_module.find_from_index(index, preset=dead_preset)["spans"]
        except dead_module.NoSignalsError:
            dead = []  # nothing to judge dead time by; the sections do not need it
        except dead_module.DeadStretchError as exc:
            raise SectionError(str(exc)) from None
    hard: dict[float, str] = {}
    for span in dead:
        for t, what in ((span["start"], "after a stretch of activity"), (span["end"], "after a dead stretch")):
            if min_s / 2 <= t <= duration - min_s / 2:
                hard[round(t, 3)] = what

    candidates: list[tuple[float, float, list[str]]] = []
    t = STEP_SECONDS
    while t <= duration - min_s / 2 + _EPS:
        if t >= min_s / 2:
            s, why = strength(t)
            candidates.append((t, s, why))
        t += STEP_SECONDS
    taken: dict[float, tuple[float, list[str]]] = {0.0: (1.0, ["start"])}
    for t, what in sorted(hard.items()):
        if all(abs(t - u) >= min_s / 2 for u in taken):
            taken[t] = (1.0, [what])
    soft_left = max(0, round(duration / target) - 1)
    for t, s, why in sorted(candidates, key=lambda c: (-c[1], c[0])):
        if s < strength_floor - _EPS or soft_left <= 0:
            break
        if all(abs(t - u) >= min_s for u in taken):
            taken[t] = (s, why)
            soft_left -= 1

    def split_long() -> bool:
        times = sorted(taken)
        for a, b in zip(times, [*times[1:], duration], strict=True):
            if b - a > max_s + _EPS:
                inside = [c for c in candidates if a + min_s <= c[0] <= b - min_s]
                if inside:
                    best = max(inside, key=lambda c: (c[1], -c[0]))
                    taken[best[0]] = (best[1], [*best[2], "split to stay under max_seconds"])
                else:
                    taken[round((a + b) / 2, 3)] = (0.0, ["split to stay under max_seconds"])
                return True
        return False

    while split_long():
        pass
    times = sorted(taken)
    if len(times) > 1 and duration - times[-1] < min_s:  # a short tail joins the section before it
        del taken[times[-1]]
        times = sorted(taken)
    bounds = list(zip(times, [*times[1:], duration], strict=True))

    # per-section numbers
    w_counts = [spoken(a, b) for a, b in bounds]
    s_counts = [_stable_screen_terms(screen, a, b) for a, b in bounds]
    sections = []
    total_dead = 0.0
    for k, (a, b) in enumerate(bounds):
        seconds = b - a
        n_words = sum(1 for s, _, _ in (timed or []) if a <= s < b)
        wpm = None if timed is None else round(n_words / seconds * 60, 1)
        act_mean = act_max = None
        if activity_doc is not None:
            step, values = activity_doc
            chunk = values[int(a // step) : max(int(a // step) + 1, math.ceil(b / step))]
            act_mean = round(sum(chunk) / len(chunk), 3) if chunk else 0.0
            act_max = round(max(chunk), 3) if chunk else 0.0
        sil = None
        if silences is not None:
            sil = round(min(1.0, sum(max(0.0, min(e, b) - max(s, a)) for s, e in silences) / seconds), 3)
        dead_seconds = sum(max(0.0, min(d["end"], b) - max(d["start"], a)) for d in dead)
        dead_share = round(min(1.0, dead_seconds / seconds), 3) if (dead or not use_dead_stretches) else 0.0
        n_cuts = (_bisect(cut_times, b) - _bisect(cut_times, a)) if cuts is not None else None
        novelty = taken[a][0] if a else 0.0
        parts = {
            "speech": _r(0.4 * min(1.0, (wpm or 0.0) / 120)),
            "screen": _r(0.25 * min(1.0, (act_mean or 0.0) / 0.3)),
            "novelty": _r(0.2 * novelty),
            "dead": _r(-0.5 * dead_share),
        }
        key_terms = _distinct(w_counts[k], w_counts, TERMS_SHOWN) if timed is not None else []
        screen_terms = _distinct(s_counts[k], s_counts, TERMS_SHOWN) if states is not None else []
        opening = ""
        if timed is not None:
            opening = " ".join(w for s, _, w in timed if a <= s < b)[:OPENING_CHARS].strip()
        total_dead += dead_seconds
        sections.append(
            {
                "index": k + 1,
                "start": _r(a),
                "end": _r(b),
                "duration": _r(seconds),
                "rank": 0,
                "score": _r(sum(parts.values())),
                "score_parts": parts,
                "title_hint": "(quiet stretch)" if dead_share > 0.5 else ", ".join((key_terms or screen_terms)[:3]),
                "key_terms": key_terms,
                "screen_terms": screen_terms,
                "opening": opening,
                "starts_because": taken[a][1],
                "signals": {
                    "words": n_words if timed is not None else None,
                    "words_per_minute": wpm,
                    "activity_mean": act_mean,
                    "activity_max": act_max,
                    "silence_share": sil,
                    "dead_share": dead_share,
                    "scene_cuts": n_cuts,
                },
            }
        )
    for rank, s in enumerate(sorted(sections, key=lambda s: (-s["score"], s["index"])), 1):
        s["rank"] = rank
    return {
        "version": VERSION,
        "asset": index.asset.id,
        "params": {
            "min_seconds": _r(min_s),
            "max_seconds": _r(max_s),
            "target_seconds": _r(target),
            "context_seconds": _r(context),
            "min_strength": _r(strength_floor),
            "dead_stretches": use_dead_stretches,
            "dead_preset": dead_preset,
        },
        "signals": {
            "available": {key: index.available[key] for key in INDEX_SIGNALS},
            "missing": index.missing,
            "used": used,
        },
        "sections": sections,
        "total_seconds": _r(duration),
        "notes": notes,
    }


def _stable_screen_terms(screen: list[tuple[float, float, set[str]]], a: float, b: float) -> Counter[str]:
    """Terms on screen in `[a, b)`, counted by how many text readings showed them. One that shows in a single reading
    is dropped when the section has several: a misread frame (`aedel`, `amd6u`) is noise, a tab title is not."""
    readings = [words for t0, t1, words in screen if t1 > a and t0 < b]
    counts: Counter[str] = Counter()
    for words in readings:
        counts.update(words)
    if len(readings) >= 3:
        counts = Counter({t: n for t, n in counts.items() if n >= 2})
    return counts


def _bisect(sorted_values: list[float], x: float) -> int:
    lo, hi = 0, len(sorted_values)
    while lo < hi:
        mid = (lo + hi) // 2
        if sorted_values[mid] < x:
            lo = mid + 1
        else:
            hi = mid
    return lo


def find_sections(
    media: MediaStore,
    asset_id: str,
    *,
    min_seconds: float | None = None,
    max_seconds: float | None = None,
    target_seconds: float | None = None,
    context_seconds: float | None = None,
    min_strength: float | None = None,
    dead_stretches: bool = True,
    dead_preset: str = "default",
) -> dict[str, Any]:
    """The sections of the asset (see the module docstring). Reads the stored signals only. `AssetNotFoundError` for an
    unknown asset, `SectionError` for bad arguments (or a dead-stretch preset that does not exist), `NoSignalsError`
    when no transcript, screen text or scene data is stored."""
    return find_from_index(
        TimeIndex.load(media, asset_id),
        min_seconds=min_seconds,
        max_seconds=max_seconds,
        target_seconds=target_seconds,
        context_seconds=context_seconds,
        min_strength=min_strength,
        use_dead_stretches=dead_stretches,
        dead_preset=dead_preset,
    )


def dumps(doc: dict[str, Any]) -> str:
    """The document as the CLI's `--json` prints it: compact JSON."""
    return json.dumps(doc, separators=(",", ":"), ensure_ascii=False)
