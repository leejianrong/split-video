"""Edit by transcript (SPL-87): delete spoken words and the video under them is cut out.

The rule lives here; `edit_ops` (`cut_words`), `timeline_service.cut_words` and so the API, CLI and MCP are thin
adapters over `cut_words`.

    cut_words(media, project, spans, *, asset=None, track_id=None, pad=DEFAULT_PAD, ...) -> (Project, report)

A span names words of an asset's stored transcript, by SOURCE time (`{"start", "end"}`, what transcript search and
`transcript_range` return) or by word index (`{"first_word", "last_word"}`, inclusive, the `word` of a search hit).
A word is in a time span when its middle is. Selected words that follow each other are ONE cut, from the start of the
first word to the end of the last, widened by `pad` seconds on both sides (so the cut does not clip a syllable) but
never past the middle of the gap to the neighbouring word that stays (so it never eats it). The cut is taken out of
every main-track clip of that asset: clips are split where needed and the track closes the gap (magnetic), so what
follows moves earlier. Other tracks are left alone (a warning says so when they hold media).

The report says exactly what happened, per cut: the words, the source range, how far the cut edges moved from the
span the caller gave (`snap`), and in total the source seconds removed and the output seconds saved.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from split_video import chapters, timeline_ops, transcribe
from split_video.media_store import MediaStore
from split_video.render import JOIN_FADE_SECONDS
from split_video.timefmt import r3
from split_video.timeline import Clip, Project, TimelineError

DEFAULT_PAD = 0.03  # seconds added on each side of a cut; short enough to stay inside the usual gap between words
MAX_PAD = 0.25
LONG_GAP = 2.0  # a pause this long inside a cut is reported: the cut removes silence too


class CutWordsError(TimelineError):
    """The cut is refused. `code` is the `ops.cut_words.*` code, `field` the op field to point at ("" = the op)."""

    def __init__(self, code: str, message: str, hint: str = "", field: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.hint = hint
        self.field = field


@dataclass
class _Run:
    first: int  # index of the first word of the cut
    last: int
    lo: float
    hi: float
    requested: tuple[float, float]


def normalize_spans(spans: list[dict[str, Any]] | None, start: float | None, end: float | None) -> list[dict[str, Any]]:
    """The spans of an op: `spans` plus the `start`/`end` shortcut as one more. Each is checked to be a complete pair
    (times or word indexes, not mixed) in the right order."""
    out: list[dict[str, Any]] = [dict(s) for s in spans or []]
    if (start is None) != (end is None):
        raise CutWordsError(
            "ops.cut_words.span_invalid", "start_time and end_time go together", "give both, or use `spans`", "end_time"
        )
    if start is not None:
        out.append({"start": start, "end": end})
    if not out:
        raise CutWordsError(
            "ops.cut_words.no_spans",
            "nothing to cut: no spans",
            "give `spans` ([{start, end}] in source seconds) or `start_time` and `end_time`",
            "spans",
        )
    for n, span in enumerate(out):
        times = "start" in span or "end" in span
        words = "first_word" in span or "last_word" in span
        where = f"spans/{n}"
        if times == words:
            raise CutWordsError(
                "ops.cut_words.span_invalid",
                f"span {n} must give either start and end, or first_word and last_word",
                "times are source seconds; word indexes are positions in the transcript's word list",
                where,
            )
        keys = ("start", "end") if times else ("first_word", "last_word")
        if any(k not in span for k in keys):
            raise CutWordsError("ops.cut_words.span_invalid", f"span {n} needs both {keys[0]} and {keys[1]}", "", where)
        if span[keys[1]] < span[keys[0]] or (times and span[keys[1]] <= span[keys[0]]):
            raise CutWordsError(
                "ops.cut_words.span_invalid", f"span {n} ends before it starts", "swap the two values", where
            )
    return out


def flat_words(transcript: dict[str, Any]) -> list[dict[str, Any]]:
    """The transcript's words in order (the index of a word is its position here)."""
    return [w for s in transcript["segments"] for w in s["words"]]


def plan_cuts(
    transcript: dict[str, Any], spans: list[dict[str, Any]], pad: float
) -> tuple[list[_Run], list[tuple[str, str]]]:
    """The cuts the spans make, in source order, and warnings `(code, message)`. Pure."""
    words = flat_words(transcript)
    if not words:
        raise CutWordsError("ops.cut_words.no_transcript", "the transcript has no words", "transcribe the asset first")
    duration = float(transcript.get("duration") or words[-1]["end"])
    warnings: list[tuple[str, str]] = []
    picked: dict[int, list[tuple[float, float]]] = {}
    for n, span in enumerate(spans):
        if "first_word" in span:
            first, last = int(span["first_word"]), int(span["last_word"])
            if first < 0 or last >= len(words):
                raise CutWordsError(
                    "ops.cut_words.outside_transcript",
                    f"span {n}: words {first}..{last} are outside the transcript (it has {len(words)} words)",
                    "word indexes run from 0 to the word count minus one",
                    f"spans/{n}",
                )
            idx = list(range(first, last + 1))
            req = (words[first]["start"], words[last]["end"])
        else:
            a, b = float(span["start"]), float(span["end"])
            if b <= 0 or a >= duration:
                raise CutWordsError(
                    "ops.cut_words.outside_transcript",
                    f"span {n}: {a:g}s..{b:g}s is outside the transcript (0..{duration:g}s)",
                    "use the source times of transcript_search or transcript_range",
                    f"spans/{n}",
                )
            if a < 0 or b > duration:
                warnings.append(
                    ("ops.cut_words.partly_outside", f"span {n} reaches outside the transcript (0..{duration:g}s)")
                )
            idx = [i for i, w in enumerate(words) if a <= (w["start"] + w["end"]) / 2 <= b]
            req = (a, b)
            if not idx:
                raise CutWordsError(
                    "ops.cut_words.no_words",
                    f"span {n}: no word of the transcript lies in {a:g}s..{b:g}s",
                    "the span must contain the middle of at least one word; look it up with transcript_range",
                    f"spans/{n}",
                )
        for i in idx:
            picked.setdefault(i, []).append(req)
    ordered = sorted(picked)
    groups: list[list[int]] = []
    for i in ordered:
        if groups and i == groups[-1][-1] + 1:
            groups[-1].append(i)
        else:
            groups.append([i])
    runs: list[_Run] = []
    for g in groups:
        first, last = g[0], g[-1]
        w0, w1 = words[first], words[last]
        lo = w0["start"] - pad
        hi = w1["end"] + pad
        if first > 0:  # never past the middle of the gap to the word that stays
            lo = max(lo, min(w0["start"], (words[first - 1]["end"] + w0["start"]) / 2))
        if last + 1 < len(words):
            hi = min(hi, max(w1["end"], (w1["end"] + words[last + 1]["start"]) / 2))
        lo = max(lo, 0.0)
        reqs = [r for i in g for r in picked[i]]
        runs.append(_Run(first, last, lo, max(hi, lo), (min(r[0] for r in reqs), max(r[1] for r in reqs))))
        gaps = [words[i + 1]["start"] - words[i]["end"] for i in range(first, last)]
        if gaps and max(gaps) > LONG_GAP:
            warnings.append(
                (
                    "ops.cut_words.long_pause",
                    f"the cut of words {first}..{last} contains a pause of {max(gaps):.1f}s, which goes too",
                )
            )
    return runs, warnings


def _main_track(project: Project, track_id: str | None) -> Any:
    if track_id is not None:
        try:
            return timeline_ops.find_track(project, track_id)
        except TimelineError:
            raise CutWordsError(
                "ops.track.not_found", f"no track {track_id!r}", "track ids come from show_timeline", "track"
            ) from None
    track = next((t for t in project.tracks if t.kind == "video"), None)
    if track is None:
        raise CutWordsError("ops.track.not_found", "the project has no video track", "", "track")
    return track


def cut_words(
    media: MediaStore,
    project: Project,
    spans: list[dict[str, Any]],
    *,
    asset: str | None = None,
    track_id: str | None = None,
    pad: float = DEFAULT_PAD,
    asset_of: Callable[[Clip], str] = lambda c: c.asset,
    make_id: Callable[[], str] | None = None,
) -> tuple[Project, dict[str, Any]]:
    """Cut the words in `spans` out of the main track (or `track_id`, which must be magnetic). `asset` is the asset
    whose transcript the spans are in; absent, the one asset the track uses. `asset_of` says which asset a clip
    plays (for projects whose clips are not linked yet). Returns the new project and the report (see the module
    docstring). Raises `CutWordsError` for what it refuses; `TimelineError` for a rule of the timeline (locked
    track). Writes nothing."""
    if not isinstance(pad, int | float) or isinstance(pad, bool) or not math.isfinite(pad) or not 0 <= pad <= MAX_PAD:
        raise CutWordsError("ops.cut_words.pad_invalid", f"pad must be from 0 to {MAX_PAD:g} seconds", "", "pad")
    track = _main_track(project, track_id)
    if not track.magnetic:
        raise CutWordsError(
            "ops.cut_words.track_not_magnetic",
            f"track {track.id} places clips by start time, so a cut would leave a hole",
            "cut on the main track",
            "track",
        )
    used = sorted({asset_of(c) for c in track.clips if c.kind == "media" and asset_of(c)})
    if asset is None:
        if len(used) != 1:
            raise CutWordsError(
                "ops.cut_words.asset_required",
                "the main track uses " + (f"{len(used)} assets" if used else "no media"),
                "name the asset whose transcript the spans are in" + (f" (one of: {', '.join(used)})" if used else ""),
                "asset",
            )
        asset = used[0]
    elif asset not in used:
        raise CutWordsError(
            "ops.cut_words.asset_not_on_track",
            f"no clip of track {track.id} plays asset {asset}",
            "the spans are source times of an asset the track uses",
            "asset",
        )
    transcript = transcribe.load(media, asset)
    if transcript is None:
        raise CutWordsError(
            "ops.cut_words.no_transcript",
            f"asset {asset} has no transcript",
            "transcribe it first (transcribe_asset / `split-video transcribe`)",
            "asset",
        )
    runs, notes = plan_cuts(transcript, spans, pad)
    words = flat_words(transcript)
    before = track.end
    kwargs: dict[str, Any] = {"asset_of": asset_of}
    if make_id is not None:
        kwargs["make_id"] = make_id
    new, removed, dropped = timeline_ops.remove_source_ranges(
        project, track.id, asset, [(r.lo, r.hi) for r in runs], **kwargs
    )
    if not removed:
        raise CutWordsError(
            "ops.cut_words.not_on_timeline",
            "none of the words is in the part of the source the main track plays",
            "those words are not on the timeline (already cut out, or outside every clip's in..out)",
            "",
        )
    cuts = []
    for r in runs:
        got = sum(
            max(0.0, min(r.hi, x["end"]) - max(r.lo, x["start"]))
            for x in removed  # type: ignore[operator]
        )
        if got < (r.hi - r.lo) - 0.01:
            notes.append(
                (
                    "ops.cut_words.partly_on_timeline",
                    (
                        f"words {r.first}..{r.last}: only {got:.2f}s of {r.hi - r.lo:.2f}s is on the timeline "
                        "(the rest was cut out earlier)"
                    ),
                )
            )
        cuts.append(
            {
                "first_word": r.first,
                "last_word": r.last,
                "words": [w["word"] for w in words[r.first : r.last + 1]],
                "text": " ".join(w["word"].strip() for w in words[r.first : r.last + 1]),
                "source_start": r3(r.lo),
                "source_end": r3(r.hi),
                "source_seconds": r3(r.hi - r.lo),
                "requested": {"start": r3(r.requested[0]), "end": r3(r.requested[1])},
                "snap": {"start": r3(r.lo - r.requested[0]), "end": r3(r.hi - r.requested[1])},
                "snap_seconds": r3(max(abs(r.lo - r.requested[0]), abs(r.hi - r.requested[1]))),
            }
        )
    after = timeline_ops.find_track(new, track.id).end
    if any(t.id != track.id and any(c.kind == "media" for c in t.clips) for t in new.tracks):
        notes.append(
            (
                "ops.cut_words.other_tracks",
                "overlay and audio tracks are not cut and may now be out of sync with the main track",
            )
        )
    if dropped:
        notes.append(
            (
                "ops.cut_words.sliver_dropped",
                f"{len(dropped)} leftover piece(s) shorter than {timeline_ops.MIN_CLIP:g}s went with the cut",
            )
        )
    slid = chapters.moved(project, new)
    if slid:
        notes.append((f"{'ops.cut_words'}.chapters_moved", chapters.moved_note(slid)))
    report = {
        "asset": asset,
        "track": track.id,
        "pad": pad,
        "cuts": cuts,
        "max_snap_seconds": max((c["snap_seconds"] for c in cuts), default=0.0),
        "join_fade_seconds": JOIN_FADE_SECONDS,
        "removed_words": sum(r.last - r.first + 1 for r in runs),
        "source_seconds": r3(sum(x["end"] - x["start"] for x in removed)),  # type: ignore[operator]
        "output_seconds_saved": r3(before - after),
        "duration_before": r3(before),
        "duration_after": r3(after),
        "dropped": [{k: (r3(v) if isinstance(v, float) else v) for k, v in d.items()} for d in dropped],
        "chapters_moved": slid,
        "warnings": [{"code": c, "message": m} for c, m in notes],
    }
    return new, report
