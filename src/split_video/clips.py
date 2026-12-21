"""Self-contained clips for Shorts and Reels: edges on sentence boundaries, a hook and an ending (SPL-158).

`find_clips(media, asset)` proposes 15 to 60 second clips (configurable) that start where a sentence starts and end
where a sentence ends, so a clip never opens or closes in the middle of what somebody is saying. Highlights
(`highlights.py`) score fixed windows on signals and snap their edges afterwards; clips are built the other way round:
the stored transcript is cut into sentences first, every run of whole sentences within the length limit is a candidate,
and the best non-overlapping ones are returned. It needs a transcript, reads the other stored signals when there are
any (silences, screen activity) and decodes nothing. It proposes: an agent (or person) approves a clip, then renders it
(`export clips`, `export_modes.py`). Nothing is cut here.

Method (deterministic: the same stored signals give the same answer)
-------------------------------------------------------------------
1. Sentences. A sentence ends at a word that ends in `.`, `?`, `!` or an ellipsis (`captions.ends_sentence`, so "Mr."
   does not end one). A transcript with almost no punctuation (fewer than one sentence end per 100 words, a model that
   did not punctuate) is cut at pauses of `PAUSE_BREAK` (0.7 s) instead, and `notes` says so.
2. Edges. A clip starts `LEAD_PAD` (0.15 s) before its first word and ends `TAIL_PAD` (0.3 s) after its last word, each
   at most half the silence next to it, so an edge is always in a gap between words and never inside one.
3. Candidates. Every run of whole sentences of `min_seconds` to `max_seconds`. With punctuation, a run is only
   offered when its last sentence really ends (a pause-cut sentence is not a sentence end).
4. Each candidate is scored 0 to 1 from parts (`score_parts` shows each part times its weight):
   hook (0.30)           the first sentence: a question 1.0, a known opener ("here's", "the secret", "why", ...) 0.8,
                         a short statement of 12 words or fewer 0.5, any other 0.3; 0 when it opens with a connective
                         ("and", "but", "so", ...), which only makes sense after what came before
   ending (0.25)         the last sentence: ends on `.`, `!` or an ellipsis 0.7, on `?` 0.5; 0.3 more when a pause of
                         `ENDING_PAUSE` (0.6 s) follows or the recording ends: a clip that stops where the speaker
                         stopped
   self_contained (0.15) 1.0; 0.5 when the opening points back at something ("it", "this", "they", ...); 0 for a connective
   density (0.15)        words per second over 2.5 (capped at 1), times the share of the clip that is not silent
   length (0.10)         how close the duration is to `target_seconds` (default 40, clamped to the limit)
   screen (0.05)         mean screen activity over 0.3 (capped); left out, with the rest renormalised, without scene data
   Engagement parts (SPL-192), each left out (the rest renormalised, and `notes` names the analysis to run) when the
   analysis it reads is not stored, so a recording with only a transcript is scored as before:
   pace (0.06)           words per second of the speaker (words in not-speaker spans are not counted) against the
                         recording's own rate: 0.5 at the same pace, 1.0 at one and a half times it
   energy (0.06)         mean loudness of the clip against the recording's median speech level: 0.5 at the median, 1.0
                         at 6 dB above it
   reaction (0.08)       share of the clip the audio classification files as laughter or applause/crowd (singing counts
                         half), over 15 % of the clip for the full part
   topic (0.05)          the clip opens within 20 s of a new section (`sections.py`): a fresh topic, 1.0 at the start,
                         falling to 0 at 20 s
5. Greedy selection: the best candidate first, then the next best that does not overlap a pick, until `count`.

The result (version 1)
----------------------
    {"version": 1, "asset": "a_...", "params": {...},
     "signals": {"available", "missing", "used"},
     "clips": [{"rank": 1, "start": 120.35, "end": 158.9, "duration": 38.55, "score": 0.81,
                "score_parts": {"hook": 0.3, "ending": 0.25, ...},
                "title": "Here's the thing nobody tells you about caching",
                "hook": {"text": "...", "kind": "question|phrase|short|statement|dependent"},
                "ending": {"text": "...", "kind": "sentence|question|pause"},
                "excerpt": "up to 240 characters of what is said, cut at a word",
                "reason": "opens with a question; ends on a full stop and a 1.2 s pause; 41 words in 38.6 s",
                "sentences": 4, "words": 96}],
     "notes": []}

Each clip is `{start, end, title, ...}`: a list of them is the `clips` argument of `export clips` as it is.
"""

from __future__ import annotations

import json
import math
import re
from bisect import bisect_right
from typing import Any

from split_video import captions, sections
from split_video.media_store import MediaStore
from split_video.time_index import SIGNALS as INDEX_SIGNALS
from split_video.time_index import TimeIndex
from split_video.timefmt import r3

VERSION = 1
DEFAULT_COUNT = 10
MAX_COUNT = 50
DEFAULT_MIN_SECONDS = 15.0
DEFAULT_MAX_SECONDS = 60.0
DEFAULT_TARGET_SECONDS = 40.0
LEAD_PAD = 0.15
TAIL_PAD = 0.3
PAUSE_BREAK = 0.7
ENDING_PAUSE = 0.6
PUNCTUATED_SHARE = 0.01
EXCERPT_CHARS = 240
HOOK_CHARS = 160
TITLE_CHARS = 70
SHORT_HOOK_WORDS = 12
WEIGHTS = {
    "hook": 0.30,
    "ending": 0.25,
    "self_contained": 0.15,
    "density": 0.15,
    "length": 0.10,
    "screen": 0.05,
    "pace": 0.06,
    "energy": 0.06,
    "reaction": 0.08,
    "topic": 0.05,
}
OPTIONAL_PARTS = ("screen", "pace", "energy", "reaction", "topic")
REACTION_BUCKETS = {"laughter": 1.0, "applause_crowd": 1.0, "singing": 0.5}
REACTION_FULL_SHARE = 0.15
ENERGY_FULL_DB = 6.0
PACE_FULL_RATIO = 1.5
TOPIC_WINDOW = 20.0
SPEECH_FLOOR_DB = -50.0
RAISED_AT = 0.75
_RAISED = {
    "pace": "fast pace",
    "energy": "loud delivery",
    "reaction": "laughter or applause",
    "topic": "opens on a new topic",
}
_EPS = 1e-9
_OPENERS = (
    "here's",
    "here is",
    "here are",
    "the secret",
    "the biggest",
    "the best",
    "the worst",
    "the one",
    "what if",
    "did you know",
    "why",
    "how",
    "what",
    "imagine",
    "stop",
    "never",
    "nobody",
    "most people",
    "everyone",
    "let me show",
    "i'll show",
    "the truth",
    "a lot of people",
)
_CONNECTIVES = frozenset(
    [
        "and",
        "but",
        "so",
        "because",
        "which",
        "then",
        "also",
        "or",
        "plus",
        "anyway",
        "however",
        "yet",
        "though",
        "nor",
        "whereas",
        "although",
        "since",
        "while",
    ]
)
_ANAPHORA = frozenset(["it", "its", "they", "them", "he", "she", "him", "her", "this", "these", "those"])
_WORDS = re.compile(r"[^\W_]+(?:'[^\W_]+)?", re.UNICODE)


class ClipsError(ValueError):
    """A bad argument. The message says what is allowed."""


class NoSignalsError(ClipsError):
    """No transcript is stored. The message names the commands that make one."""


def _number(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ClipsError(f"{name} must be a number")
    return float(value)


def _lead(text: str) -> list[str]:
    return [w.lower() for w in _WORDS.findall(text)]


def _cut(text: str, limit: int, *, from_end: bool = False) -> str:
    """`text` shortened to at most `limit` characters at a word, with an ellipsis where it was cut."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    if from_end:
        piece = text[-limit:]
        return "…" + piece[piece.find(" ") + 1 :] if " " in piece else "…" + piece
    piece = text[:limit]
    return (piece[: piece.rfind(" ")] if " " in piece else piece).rstrip(" ,;:-") + "…"


def _title(text: str) -> str:
    plain = " ".join(text.split()).strip(" \"'“”‘’")
    plain = plain.rstrip(".!…").strip()
    return _cut(plain, TITLE_CHARS) if plain else "clip"


def _sentences(words: list[tuple[float, float, str]], punctuated: bool) -> list[dict[str, Any]]:
    """The transcript cut into sentences: `{first, last, start, end, text, kind}` (word indexes, inclusive), kind
    `sentence` (ends in . ! or an ellipsis), `question` or `pause` (a gap ended it)."""
    out: list[dict[str, Any]] = []
    first = 0
    for i, (_, end, text) in enumerate(words):
        last = i == len(words) - 1
        ends = captions.ends_sentence(text)
        gap = words[i + 1][0] - end if not last else math.inf
        if not (ends or last or (not punctuated and gap >= PAUSE_BREAK)):
            continue
        bare = text.rstrip("\"')]”’")
        kind = ("question" if bare.endswith("?") else "sentence") if ends else "pause"
        out.append(
            {
                "first": first,
                "last": i,
                "start": words[first][0],
                "end": end,
                "text": " ".join(w[2] for w in words[first : i + 1]),
                "kind": kind,
            }
        )
        first = i + 1
    return out


def _hook(sentence: dict[str, Any]) -> tuple[float, str]:
    text = sentence["text"]
    tokens = _lead(text)
    if not tokens:
        return 0.3, "statement"
    if tokens[0] in _CONNECTIVES:
        return 0.0, "dependent"
    if sentence["kind"] == "question":
        return 1.0, "question"
    lowered = " ".join(tokens)
    if any(lowered == o or lowered.startswith(o + " ") for o in _OPENERS):
        return 0.8, "phrase"
    if len(tokens) <= SHORT_HOOK_WORDS:
        return 0.5, "short"
    return 0.3, "statement"


def _self_contained(sentence: dict[str, Any]) -> float:
    tokens = _lead(sentence["text"])
    if not tokens:
        return 1.0
    if tokens[0] in _CONNECTIVES:
        return 0.0
    return 0.5 if tokens[0] in _ANAPHORA else 1.0


def find_from_index(
    index: TimeIndex,
    *,
    count: int = DEFAULT_COUNT,
    min_seconds: float = DEFAULT_MIN_SECONDS,
    max_seconds: float = DEFAULT_MAX_SECONDS,
    target_seconds: float | None = None,
    start: float | None = None,
    end: float | None = None,
) -> dict[str, Any]:
    """`find_clips` on a loaded `TimeIndex` (see the module docstring)."""
    if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= MAX_COUNT:
        raise ClipsError(f"count must be a whole number from 1 to {MAX_COUNT}")
    min_s, max_s = _number("min_seconds", min_seconds), _number("max_seconds", max_seconds)
    if min_s < 1 or max_s < min_s:
        raise ClipsError("min_seconds must be at least 1 and max_seconds at least min_seconds")
    target = None if target_seconds is None else _number("target_seconds", target_seconds)
    if target is not None and not min_s <= target <= max_s:
        raise ClipsError(f"target_seconds must be between min_seconds ({min_s:g}) and max_seconds ({max_s:g})")
    goal = min(max(DEFAULT_TARGET_SECONDS, min_s), max_s) if target is None else target
    duration = index.duration
    lo_t = 0.0 if start is None else _number("start", start)
    hi_t = duration if end is None else _number("end", end)
    if lo_t < 0 or hi_t > duration + _EPS or hi_t <= lo_t:
        raise ClipsError(f"start and end must satisfy 0 <= start < end <= {duration:g} (the asset's duration)")
    hi_t = min(hi_t, duration)

    timed = index.timed_words
    if timed is None:
        raise NoSignalsError(
            "no transcript is stored, and clips are cut on sentence boundaries from it. Run "
            "`split-video transcribe <target>` first (MCP: transcribe_asset; HTTP: POST /api/v1/assets/{id}/transcribe)"
        )
    words = [(s, e, w.strip()) for s, e, w in timed if w.strip()]
    notes: list[str] = []
    if not words:
        raise NoSignalsError("the stored transcript has no words")
    ending_words = sum(1 for _, _, w in words if captions.ends_sentence(w))
    punctuated = ending_words >= max(1.0, len(words) * PUNCTUATED_SHARE)
    if not punctuated:
        notes.append(
            f"the transcript has almost no sentence punctuation: sentences are cut at pauses of {PAUSE_BREAK:g} s or more"
        )
    sentences = _sentences(words, punctuated)

    silences = index.silences
    s_starts = [a for a, _ in silences] if silences is not None else []
    s_ends = [b for _, b in silences] if silences is not None else []
    activity = index.activity

    def silent_share(a: float, b: float) -> float:
        if silences is None or b <= a:
            return 0.0
        covered = 0.0
        i = bisect_right(s_ends, a)
        while i < len(s_starts) and s_starts[i] < b:
            covered += max(0.0, min(s_ends[i], b) - max(s_starts[i], a))
            i += 1
        return min(1.0, covered / (b - a))

    def screen(a: float, b: float) -> float:
        assert activity is not None
        step, values = activity
        chunk = values[int(a // step) : max(int(a // step) + 1, math.ceil(b / step))]
        return min(1.0, (sum(chunk) / len(chunk) if chunk else 0.0) / 0.3)

    # Edges: a little before the first word and after the last, never more than half the gap next to it.
    def edges(first: int, last: int) -> tuple[float, float]:
        before = words[first][0] - (words[first - 1][1] if first > 0 else 0.0)
        after = (words[last + 1][0] if last + 1 < len(words) else duration) - words[last][1]
        return (
            max(0.0, words[first][0] - min(LEAD_PAD, max(0.0, before) / 2)),
            min(duration, words[last][1] + min(TAIL_PAD, max(0.0, after) / 2)),
        )

    # Engagement signals (SPL-192): each is judged only when the analysis behind it is stored.
    engagement_notes: list[str] = []
    how = {item["signal"]: item["how"] for item in index.missing}
    speaker = index.speaker_words or []
    span_words = [(s, e) for s, e, w in speaker if w.strip()]
    w_starts = [s for s, _ in span_words]
    base_rate = (
        len(span_words) / (span_words[-1][1] - span_words[0][0])
        if len(span_words) > 1 and span_words[-1][1] > span_words[0][0]
        else 0.0
    )
    curve, step = index.loudness_db, index.loudness_window_seconds
    speech_db = sorted(v for v in curve or [] if v > SPEECH_FLOOR_DB)
    median_db = speech_db[len(speech_db) // 2] if speech_db else None
    class_regions = index.class_regions
    reaction_regions = [
        (r.start, r.end, REACTION_BUCKETS[r.bucket]) for r in class_regions or [] if r.bucket in REACTION_BUCKETS
    ]
    topic_starts: list[float] | None = None
    try:
        topic_starts = sorted(sec["start"] for sec in sections.find_from_index(index)["sections"] if sec["start"] > 0)
    except sections.SectionError as exc:
        engagement_notes.append(f"topic change not judged: {exc}")

    def pace(a: float, b: float) -> float:
        n = bisect_right(w_starts, b) - bisect_right(w_starts, a - _EPS)
        return min(1.0, max(0.0, 0.5 + (n / (b - a) / base_rate - 1.0) / (2 * (PACE_FULL_RATIO - 1.0))))

    def energy(a: float, b: float) -> float:
        assert curve is not None and step and median_db is not None
        chunk = [v for v in curve[int(a // step) : max(int(a // step) + 1, math.ceil(b / step))] if v > SPEECH_FLOOR_DB]
        mean = sum(chunk) / len(chunk) if chunk else median_db
        return min(1.0, max(0.0, 0.5 + (mean - median_db) / (2 * ENERGY_FULL_DB)))

    def reaction(a: float, b: float) -> float:
        covered = sum(max(0.0, min(e, b) - max(s, a)) * w for s, e, w in reaction_regions)
        return min(1.0, covered / (b - a) / REACTION_FULL_SHARE)

    def topic(a: float) -> float:
        assert topic_starts is not None
        i = bisect_right(topic_starts, a + LEAD_PAD)
        return max(0.0, 1.0 - abs(a - topic_starts[i - 1]) / TOPIC_WINDOW) if i else 0.0

    judged = {
        "screen": activity is not None,
        "pace": base_rate > 0,
        "energy": median_db is not None,
        "reaction": class_regions is not None,
        "topic": bool(topic_starts),
    }
    if base_rate <= 0:
        engagement_notes.append("pace not judged: too few words outside not-speaker spans")
    if median_db is None:
        engagement_notes.append(f"energy not judged: no loudness curve stored; {how.get('loudness', '')}".rstrip("; "))
    if class_regions is None:
        engagement_notes.append(
            f"laughter, applause and singing not judged: no audio classification; {how.get('audio', '')}"
        )
    if topic_starts is not None and not topic_starts:
        engagement_notes.append("topic change not judged: the recording is one section")
    notes.extend(engagement_notes)
    weights = {k: v for k, v in WEIGHTS.items() if k not in OPTIONAL_PARTS or judged[k]}
    total_weight = sum(weights.values())
    pool: list[tuple[float, float, float, int, int, dict[str, float], str, str]] = []
    for i, first in enumerate(sentences):
        a, _ = edges(first["first"], first["last"])
        if a < lo_t - _EPS:
            continue
        hook, hook_kind = _hook(first)
        contained = _self_contained(first)
        for j in range(i, len(sentences)):
            last = sentences[j]
            b = edges(last["first"], last["last"])[1]
            if b > hi_t + _EPS:
                break
            span = b - a
            if span > max_s + _EPS:
                break
            if span < min_s - _EPS or (punctuated and last["kind"] == "pause"):
                continue
            after = (words[last["last"] + 1][0] - words[last["last"]][1]) if last["last"] + 1 < len(words) else math.inf
            tail = 0.7 if last["kind"] == "sentence" else 0.5 if last["kind"] == "question" else 0.0
            if last["kind"] == "pause":  # unpunctuated: the pause is all there is to end on
                tail = 0.7 if after >= ENDING_PAUSE else 0.3
            elif after >= ENDING_PAUSE:
                tail += 0.3
            n_words = last["last"] - first["first"] + 1
            parts = {
                "hook": hook,
                "ending": min(1.0, tail),
                "self_contained": contained,
                "density": min(1.0, n_words / span / 2.5) * (1 - silent_share(a, b)),
                "length": max(0.0, 1 - abs(span - goal) / max(max_s - min_s, 1.0)),
            }
            if judged["screen"]:
                parts["screen"] = screen(a, b)
            if judged["pace"]:
                parts["pace"] = pace(a, b)
            if judged["energy"]:
                parts["energy"] = energy(a, b)
            if judged["reaction"]:
                parts["reaction"] = reaction(a, b)
            if judged["topic"]:
                parts["topic"] = topic(a)
            score = sum(weights[k] * v for k, v in parts.items()) / total_weight
            pool.append((score, a, b, i, j, parts, hook_kind, last["kind"]))

    pool.sort(key=lambda c: (-c[0], c[1]))
    picked: list[tuple[float, float, float, int, int, dict[str, float], str, str]] = []
    for cand in pool:
        if len(picked) >= count:
            break
        if all(cand[2] <= p[1] + _EPS or cand[1] >= p[2] - _EPS for p in picked):
            picked.append(cand)
    if not picked:
        notes.append(
            f"no run of whole sentences lasts {min_s:g} to {max_s:g} s here: widen the limit or check the transcript"
        )
    elif len(picked) < count:
        notes.append(f"{len(picked)} clips: no more non-overlapping runs of sentences within the limit")

    clips: list[dict[str, Any]] = []
    for rank, (score, a, b, i, j, parts, hook_kind, end_kind) in enumerate(
        sorted(picked, key=lambda c: (-c[0], c[1])), 1
    ):
        first, last = sentences[i], sentences[j]
        n_words = last["last"] - first["first"] + 1
        text = " ".join(w[2] for w in words[first["first"] : last["last"] + 1])
        after = (words[last["last"] + 1][0] - words[last["last"]][1]) if last["last"] + 1 < len(words) else math.inf
        stop = {"sentence": "a full stop", "question": "a question", "pause": "a pause"}[end_kind]
        pause = "" if math.isinf(after) else f" and a {after:.1f} s pause" if after >= ENDING_PAUSE else ""
        opens = {
            "question": "opens with a question",
            "phrase": "opens with a hook phrase",
            "short": "opens with a short statement",
            "statement": "opens with a statement",
            "dependent": "opens mid-thought (it starts with a connective)",
        }[hook_kind]
        raised = "".join(f"; raised by {_RAISED[k]}" for k in _RAISED if parts.get(k, 0.0) >= RAISED_AT)
        clips.append(
            {
                "rank": rank,
                "start": r3(a),
                "end": r3(b),
                "duration": r3(b - a),
                "score": r3(score),
                "score_parts": {k: r3(weights[k] * v / total_weight) for k, v in parts.items()},
                "title": _title(first["text"]),
                "hook": {"text": _cut(first["text"], HOOK_CHARS), "kind": hook_kind},
                "ending": {"text": _cut(last["text"], HOOK_CHARS, from_end=True), "kind": end_kind},
                "excerpt": _cut(text, EXCERPT_CHARS),
                "reason": f"{opens}; ends on {stop}{pause}; {n_words} words in {b - a:.1f} s{raised}",
                "sentences": j - i + 1,
                "words": n_words,
            }
        )
    return {
        "version": VERSION,
        "asset": index.asset.id,
        "params": {
            "count": count,
            "min_seconds": r3(min_s),
            "max_seconds": r3(max_s),
            "target_seconds": r3(goal),
            "start": r3(lo_t),
            "end": r3(hi_t),
            "punctuated": punctuated,
        },
        "signals": {
            "available": {key: index.available[key] for key in INDEX_SIGNALS},
            "missing": index.missing,
            "used": [
                "speech",
                *(["silence"] if silences is not None else []),
                *(["scenes"] if activity else []),
                *(["loudness"] if judged["energy"] else []),
                *(["audio"] if judged["reaction"] else []),
                *(["sections"] if judged["topic"] else []),
            ],
        },
        "clips": clips,
        "notes": notes,
    }


def find_clips(
    media: MediaStore,
    asset_id: str,
    *,
    count: int = DEFAULT_COUNT,
    min_seconds: float = DEFAULT_MIN_SECONDS,
    max_seconds: float = DEFAULT_MAX_SECONDS,
    target_seconds: float | None = None,
    start: float | None = None,
    end: float | None = None,
) -> dict[str, Any]:
    """Self-contained clip candidates of the asset (see the module docstring). Reads the stored transcript (and other
    signals when stored) only. `AssetNotFoundError` for an unknown asset, `ClipsError` for bad arguments,
    `NoSignalsError` without a transcript."""
    return find_from_index(
        TimeIndex.load(media, asset_id),
        count=count,
        min_seconds=min_seconds,
        max_seconds=max_seconds,
        target_seconds=target_seconds,
        start=start,
        end=end,
    )


def dumps(doc: dict[str, Any]) -> str:
    """The document as the CLI's `--json` prints it: compact JSON."""
    return json.dumps(doc, separators=(",", ":"), ensure_ascii=False)
