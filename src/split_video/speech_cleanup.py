"""Filler words, repeats and false starts found in a stored transcript (SPL-144), and the reviewed cleanup that
removes them together with the silences (SPL-146).

    find_candidates(media, asset, *, fillers=None, contextual=None, ...) -> {"candidates": [...], ...}

Nothing is removed here: the result lists WHAT could go, each with its kind, text, source seconds, `first_word` /
`last_word` (indexes into the transcript's word list, what `cut_words` takes), a confidence and the words around
it, so a person or an agent can review before applying. `apply_cleanup` takes the candidates that were kept and
applies them (with the silence cuts) as one `apply_ops` batch: one revision, one undo step, `dry_run` and
`base_revision` like every edit. The cuts themselves are `cut_words` and `cut_silences`; the rules of where a cut
falls live there.

Kinds
-----
- `filler`: a hesitation (`um`, `uh`, `er`, `ah`, `hmm`, ...), always; or a contextual filler (`you know`, `like`)
  only when it is set off from the sentence by punctuation (`like,`) or by a pause on both sides.
- `repeat`: a word or short phrase (up to 3 words) said twice in a row ("the the", "I went to I went to"). The first
  copy is the candidate. Emphatic doubles ("very very", "no no") are left alone, and so are copies split by a
  sentence end.
- `false_start`: a word cut off ("wh-") or a short fragment that stops, pauses and starts again with the same words
  ("I was going to ... I was thinking"). The abandoned fragment is the candidate.

A word whose probability is below `min_probability` is never flagged and never taken for speech: whisper makes up
words over silence at low probability. With a stored silence scan, a word of probability under 0.6 that lies inside
a silence is dropped the same way.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from typing import Any

from split_video import edit_ops, not_speaker, silence_cut, transcribe, transcript_search
from split_video.media_store import MediaStore
from split_video.store import ProjectStore

HESITATIONS = ("um", "umm", "uh", "uhh", "uhm", "er", "erm", "ah", "hmm", "hm", "mm", "mmm")
CONTEXTUAL = ("you know", "like")
DEFAULT_MIN_PROBABILITY = 0.35
DEFAULT_MIN_CONFIDENCE = 0.5
DEFAULT_PAUSE = 0.25  # a pause this long on both sides sets a contextual filler apart
DEFAULT_RESTART_PAUSE = 0.4  # the pause between an abandoned fragment and its restart
MAX_REPEAT_WORDS = 3
MAX_FRAGMENT_WORDS = 6
MAX_REPEAT_GAP = 0.8  # seconds between the two copies of a repeat
CONTEXT_WORDS = 3
KINDS = ("filler", "repeat", "false_start")
# Doubles that are normal emphasis or normal speech, not stumbles.
_EMPHATIC = frozenset(
    ["very", "no", "so", "ha", "bye", "yeah", "really", "many", "more", "well", "okay", "ok", "go", "now", "never", "way", "long", "far"]
)  # fmt: skip
_SENTENCE_END = re.compile(r"[.!?]+[\"')\]]*$")
_TRUNCATED = re.compile(r"[-–—]$|…$|\.\.\.$")
_NON_WORD = re.compile(r"[^\w']+", re.UNICODE)
_LOW_IN_SILENCE = 0.6


def norm(word: str) -> str:
    return _NON_WORD.sub("", word.lower()).strip("'")


def _r(x: float) -> float:
    return round(x, 3)


def _valid_list(name: str, value: Sequence[str] | None, default: Sequence[str]) -> list[list[str]]:
    items = list(default if value is None else value)
    out = []
    for item in items:
        if not isinstance(item, str):
            raise transcript_search.TranscriptQueryError(f"{name} must be a list of words or phrases")
        tokens = [t for t in (norm(p) for p in item.split()) if t]
        if tokens:
            out.append(tokens)
    return sorted(out, key=len, reverse=True)  # longest phrase first


def _check_number(name: str, value: float, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise transcript_search.TranscriptQueryError(f"{name} must be a number")
    if not low <= value <= high:
        raise transcript_search.TranscriptQueryError(f"{name} must be from {low:g} to {high:g}")
    return float(value)


def find_candidates_in(
    transcript: dict[str, Any],
    *,
    fillers: Sequence[str] | None = None,
    contextual: Sequence[str] | None = None,
    min_probability: float = DEFAULT_MIN_PROBABILITY,
    min_confidence: float = DEFAULT_MIN_CONFIDENCE,
    pause: float = DEFAULT_PAUSE,
    restart_pause: float = DEFAULT_RESTART_PAUSE,
    kinds: Sequence[str] | None = None,
    silences: Sequence[tuple[float, float]] = (),
    not_speaker_spans: Sequence[tuple[float, float]] = (),
    start: float | None = None,
    end: float | None = None,
) -> dict[str, Any]:
    """The candidates in a transcript document. Pure. See the module docstring. A word whose middle is in one of
    `not_speaker_spans` (`not_speaker.py`) is somebody else's: never flagged, never part of a candidate."""
    min_probability = _check_number("min_probability", min_probability, 0.0, 1.0)
    min_confidence = _check_number("min_confidence", min_confidence, 0.0, 1.0)
    pause = _check_number("pause", pause, 0.0, 5.0)
    restart_pause = _check_number("restart_pause", restart_pause, 0.0, 10.0)
    wanted = list(KINDS if kinds is None else kinds)
    bad = [k for k in wanted if k not in KINDS]
    if bad:
        raise transcript_search.TranscriptQueryError(f"unknown kind {bad[0]!r}; the kinds are {', '.join(KINDS)}")
    hesitations = _valid_list("fillers", fillers, HESITATIONS)
    ctx_fillers = _valid_list("contextual", contextual, CONTEXTUAL)

    words = [w for s in transcript["segments"] for w in s["words"]]
    tokens = [norm(w["word"]) for w in words]
    n = len(words)

    def solid(i: int) -> bool:
        """The word is speech (not a low-probability invention over silence)."""
        w = words[i]
        if not_speaker_spans and not_speaker.inside(not_speaker_spans, w["start"], w["end"]):
            return False
        p = float(w.get("probability", 1.0))
        if p < min_probability:
            return False
        mid = (w["start"] + w["end"]) / 2
        return not (p < _LOW_IN_SILENCE and any(a <= mid <= b for a, b in silences))

    def gap_before(i: int) -> float:
        return words[i]["start"] - words[i - 1]["end"] if i > 0 else math.inf

    def gap_after(i: int) -> float:
        return words[i + 1]["start"] - words[i]["end"] if i + 1 < n else math.inf

    def ends_clause(i: int) -> bool:
        return bool(re.search(r"[,;:.!?—]+[\"')\]]*$", words[i]["word"]))

    def matches(i: int, phrase: list[str]) -> bool:
        return i + len(phrase) <= n and tokens[i : i + len(phrase)] == phrase

    found: list[dict[str, Any]] = []

    def add(kind: str, first: int, last: int, confidence: float, reason: str) -> None:
        if kind not in wanted or not all(solid(i) for i in range(first, last + 1)):
            return
        lo, hi = words[first]["start"], words[last]["end"]
        if (start is not None and hi < start) or (end is not None and lo > end):
            return
        before = [w["word"] for w in words[max(0, first - CONTEXT_WORDS) : first]]
        after = [w["word"] for w in words[last + 1 : last + 1 + CONTEXT_WORDS]]
        found.append(
            {
                "kind": kind,
                "text": " ".join(w["word"] for w in words[first : last + 1]),
                "first_word": first,
                "last_word": last,
                "start": _r(lo),
                "end": _r(hi),
                "confidence": _r(confidence),
                "reason": reason,
                "context_before": " ".join(before),
                "context_after": " ".join(after),
                "pause_before": None if first == 0 else _r(gap_before(first)),
                "pause_after": None if last + 1 >= n else _r(gap_after(last)),
            }
        )

    # fillers
    i = 0
    while i < n:
        hit = next((p for p in hesitations if matches(i, p)), None)
        if hit:
            add("filler", i, i + len(hit) - 1, 0.9, f"hesitation {' '.join(hit)!r}")
            i += len(hit)
            continue
        hit = next((p for p in ctx_fillers if matches(i, p)), None)
        if hit:
            last = i + len(hit) - 1
            punct = ends_clause(last)
            paused = gap_before(i) >= pause and gap_after(last) >= pause
            if punct or paused:
                add(
                    "filler",
                    i,
                    last,
                    0.7 if punct else 0.6,
                    f"{' '.join(hit)!r} set off by " + ("punctuation" if punct else "pauses on both sides"),
                )
            i += len(hit)
            continue
        i += 1

    # repeats
    i = 0
    while i < n:
        done = False
        for size in range(min(MAX_REPEAT_WORDS, (n - i) // 2), 0, -1):
            a, b = tokens[i : i + size], tokens[i + size : i + 2 * size]
            if a != b or not all(a):
                continue
            if size == 1 and a[0] in _EMPHATIC:
                continue
            if gap_after(i + size - 1) > MAX_REPEAT_GAP or _SENTENCE_END.search(words[i + size - 1]["word"]):
                continue
            if any(_SENTENCE_END.search(words[j]["word"]) for j in range(i, i + size - 1)):
                continue
            tight = gap_after(i + size - 1) < 0.5
            conf = 0.85 if size > 1 else (0.75 if tight else 0.6)
            add("repeat", i, i + size - 1, conf, f"{' '.join(a)!r} said twice in a row")
            i += 2 * size
            done = True
            break
        if not done:
            i += 1

    # false starts: a cut-off word, and a fragment that restarts
    for k in range(n):
        if _TRUNCATED.search(words[k]["word"]) and k + 1 < n:
            add("false_start", k, k, 0.8, "word cut off")
    for k in range(n - 1):
        if gap_after(k) < restart_pause:
            continue
        best = None
        for size in range(min(MAX_FRAGMENT_WORDS, k + 1), 0, -1):
            first = k - size + 1
            if any(_SENTENCE_END.search(words[j]["word"]) for j in range(first, k + 1)):
                continue
            if first > 0 and not (ends_clause(first - 1) or gap_before(first) >= 0.15):
                continue  # the fragment must begin where a clause begins
            shared = 0
            while shared < size and k + 1 + shared < n and tokens[first + shared] == tokens[k + 1 + shared]:
                shared += 1
            if shared == size:
                continue  # the whole fragment is said again: that is a repeat, not a false start
            if shared >= 2 or (shared == 1 and size <= 3 and gap_after(k) >= 0.6):
                best = (first, shared)
                break
        if best:
            first, shared = best
            conf = 0.85 if shared >= 3 else (0.75 if shared == 2 else 0.6)
            add("false_start", first, k, conf, f"stopped, paused {gap_after(k):.1f}s and restarted")

    # a span found twice (a repeat that is also a restart) is kept once, the more confident reading first
    found.sort(key=lambda c: (c["first_word"], -c["confidence"]))
    kept: list[dict[str, Any]] = []
    for c in found:
        if c["confidence"] < min_confidence:
            continue
        if kept and c["first_word"] <= kept[-1]["last_word"]:
            continue
        kept.append(c)
    counts = {k: sum(1 for c in kept if c["kind"] == k) for k in KINDS}
    notes: list[str] = []
    if not any(c["kind"] == "filler" for c in kept) and "filler" in wanted:
        notes.append(
            "no filler words found: whisper often leaves out um and uh when it transcribes, so they cannot be "
            "found in text that never held them"
        )
    skipped = (
        sum(not_speaker.inside(not_speaker_spans, w["start"], w["end"]) for w in words) if not_speaker_spans else 0
    )
    if skipped:
        notes.append(f"{skipped} word(s) in {len(not_speaker_spans)} not-speaker span(s) were left out (SPL-152)")
    return {
        "count": len(kept),
        "counts": counts,
        "candidates": kept,
        "settings": {
            "fillers": [" ".join(p) for p in hesitations],
            "contextual": [" ".join(p) for p in ctx_fillers],
            "min_probability": min_probability,
            "min_confidence": min_confidence,
            "pause": pause,
            "restart_pause": restart_pause,
            "kinds": wanted,
        },
        "notes": notes,
    }


def find_candidates(
    media: MediaStore,
    asset: str,
    *,
    fillers: Sequence[str] | None = None,
    contextual: Sequence[str] | None = None,
    min_probability: float = DEFAULT_MIN_PROBABILITY,
    min_confidence: float = DEFAULT_MIN_CONFIDENCE,
    pause: float = DEFAULT_PAUSE,
    restart_pause: float = DEFAULT_RESTART_PAUSE,
    kinds: Sequence[str] | None = None,
    start: float | None = None,
    end: float | None = None,
) -> dict[str, Any]:
    """Candidates in the stored transcript of the asset with id `asset`: `{asset, count, counts, candidates,
    settings, notes}`. `transcript_search.TranscriptNotFoundError` without a transcript;
    `transcript_search.TranscriptQueryError` for a bad setting."""
    transcript = transcribe.load(media, asset)
    if transcript is None:
        raise transcript_search.TranscriptNotFoundError(
            f"no transcript for {asset}: {transcript_search.NOT_FOUND_HINT}"
        )
    found = find_candidates_in(
        transcript,
        fillers=fillers,
        contextual=contextual,
        min_probability=min_probability,
        min_confidence=min_confidence,
        pause=pause,
        restart_pause=restart_pause,
        kinds=kinds,
        silences=silence_cut.stored_silences(media, asset),
        not_speaker_spans=not_speaker.spans(media, asset),
        start=start,
        end=end,
    )
    return {"asset": asset, **found}


def selection_spans(selection: Sequence[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """The `cut_words` spans for the candidates the caller kept: each is a candidate as returned above (its
    `first_word` / `last_word` are used) or a plain `{start, end}`."""
    spans = []
    for item in selection or []:
        if not isinstance(item, dict):
            raise transcript_search.TranscriptQueryError("each kept candidate must be an object")
        if "first_word" in item and "last_word" in item:
            spans.append({"first_word": item["first_word"], "last_word": item["last_word"]})
        elif "start" in item and "end" in item:
            spans.append({"start": item["start"], "end": item["end"]})
        else:
            raise transcript_search.TranscriptQueryError(
                "a kept candidate needs first_word and last_word, or start and end"
            )
    return spans


def cleanup_ops(
    selection: Sequence[dict[str, Any]] | None,
    silences: dict[str, Any] | None,
    *,
    asset: str | None = None,
    track: str | None = None,
    pad: float | None = None,
) -> list[dict[str, Any]]:
    """The ops of a cleanup: one `cut_words` for the kept candidates, then one `cut_silences` when `silences` is
    given (`{}` takes the defaults; keys `min_silence`, `keep`)."""
    ops: list[dict[str, Any]] = []
    spans = selection_spans(selection)
    if spans:
        op: dict[str, Any] = {"op": "cut_words", "spans": spans}
        for key, value in (("asset", asset), ("track", track), ("pad", pad)):
            if value is not None:
                op[key] = value
        ops.append(op)
    if silences is not None:
        unknown = set(silences) - {"min_silence", "keep"}
        if unknown:
            raise transcript_search.TranscriptQueryError(
                f"unknown silences setting {min(unknown)!r}; the settings are min_silence and keep"
            )
        cut: dict[str, Any] = {"op": "cut_silences", **{k: v for k, v in silences.items() if v is not None}}
        for key, value in (("asset", asset), ("track", track)):
            if value is not None:
                cut[key] = value
        ops.append(cut)
    if not ops:
        raise transcript_search.TranscriptQueryError(
            "nothing to clean up: give the candidates to remove (`selection`) and/or `silences` settings"
        )
    return ops


def apply_cleanup(
    media: MediaStore,
    store: ProjectStore,
    name: str,
    selection: Sequence[dict[str, Any]] | None = None,
    silences: dict[str, Any] | None = None,
    *,
    asset: str | None = None,
    track: str | None = None,
    pad: float | None = None,
    dry_run: bool = False,
    base_revision: int | None = None,
    target: edit_ops.OpsTarget | None = None,
) -> dict[str, Any]:
    """Apply the reviewed cleanup to project `name` as ONE batch (`edit_ops.apply_ops`): the kept filler / repeat /
    false-start candidates are cut by `cut_words`, then the silences by `cut_silences`, all or none, one revision,
    one undo step. `dry_run` writes nothing. Returns the `apply_ops` result plus `cleanup`: `{words, silences,
    source_seconds, output_seconds_saved, duration_before, duration_after, warnings}` (what was removed, from
    the ops' `detail`). `OpsInvalidError` / `RevisionConflictError` as for `apply_ops`."""
    ops = cleanup_ops(selection, silences, asset=asset, track=track, pad=pad)
    doc = {"schema_version": 1, "project": name, "ops": ops}
    result = edit_ops.apply_ops(media, store, doc, dry_run=dry_run, base_revision=base_revision, target=target)
    result["cleanup"] = summarize(result)
    return result


def summarize(result: dict[str, Any]) -> dict[str, Any]:
    words = silences = None
    cuts_source = 0.0
    warnings: list[dict[str, str]] = []
    for r in result["results"]:
        detail = r.get("detail")
        if not detail:
            continue
        warnings += detail["warnings"]
        cuts_source += detail["source_seconds"]
        if "removed_words" in detail:
            words = detail
        else:
            silences = detail
    details = [d for d in (words, silences) if d]
    before = details[0]["duration_before"] if details else None
    after = details[-1]["duration_after"] if details else None
    return {
        "words": words,
        "silences": silences,
        "source_seconds": _r(cuts_source),
        "output_seconds_saved": _r(before - after) if before is not None and after is not None else 0.0,
        "duration_before": before,
        "duration_after": after,
        "warnings": warnings,
    }
