"""Remove the dead air inside the clips of the main track (SPL-145): the `cut_silences` edit op.

    cut_silences(media, project, *, asset=None, track_id=None, min_silence=1.0, keep=0.25, ...) -> (Project, report)

The silences are the ones the stored silence scan holds (`report --prepare`, `propose`; the scan nearest to
-35 dB, like `TimeIndex`), never a new scan: without one the op is refused with a hint. A silence of `min_silence`
seconds or more (at least 0.5, the shortest the scan rules count) is cut, but `keep` seconds of it stay on each side
so the speech does not run together: a 3 s silence with the default `keep` 0.25 loses 2.5 s. Where a stored transcript
says a word is spoken inside a silence interval (the scan and the words can disagree by a few tenths at an onset)
the cut stops short of the word. The cuts come out of every clip of the asset on the main track through
`timeline_ops.remove_source_ranges`, the same machinery as `cut_words`: clips split, the track closes the gap, one
undo step. Captions are generated from the clips' transcript at render time, so they follow the cut.

The report lists each cut (asset, source range, the silence it came from) and the totals, `output_seconds_saved`
included, so a dry run says what would be saved.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

from split_video import assets, chapters, timeline_ops, transcribe
from split_video.editor.cache import SilenceCache
from split_video.media_store import MediaStore
from split_video.timefmt import r3
from split_video.timeline import Clip, Project
from split_video.transcript_cut import CutWordsError, _main_track  # the same refusals as cut_words

DEFAULT_MIN_SILENCE = 1.0
DEFAULT_KEEP = 0.25
MIN_SILENCE = 0.5  # time_index.MIN_SILENCE: the scan is not trusted below this
MAX_MIN_SILENCE = 60.0
MAX_KEEP = 2.0
MIN_CUT = 0.05  # a cut shorter than this is not worth a join
SCAN_DB = -35.0  # the scan TimeIndex prefers


class CutSilencesError(CutWordsError):
    """A refusal of `cut_silences`; `code` is an `ops.cut_silences.*` code (or one shared with the track rules)."""


def stored_silences(media: MediaStore, asset_id: str) -> list[tuple[float, float]]:
    """The stored silence scan of the asset as `(start, end)` pairs of at least `MIN_SILENCE`, or `[]` when none was
    stored. Reads only; never scans."""
    asset = assets.get_asset(media, asset_id)
    stored = SilenceCache(media, asset.path).stored()
    if not stored:
        return []
    threshold = min(stored, key=lambda t: (abs(t - SCAN_DB), t))
    return sorted((i.start, i.end) for i in stored[threshold] if i.end - i.start >= MIN_SILENCE)


def plan_silence_cuts(
    silences: list[tuple[float, float]],
    words: list[dict[str, Any]],
    *,
    min_silence: float,
    keep: float,
) -> tuple[list[tuple[float, float, float, float]], int]:
    """`(lo, hi, silence_start, silence_end)` cuts, in source order, and how many were held back by spoken words.
    A silence at least `min_silence` long loses everything but `keep` seconds on each side; a word inside it splits
    the cut around the word (with the same `keep` on both sides of the word). Pure."""
    cuts: list[tuple[float, float, float, float]] = []
    held = 0
    for a, b in silences:
        if b - a < min_silence - 1e-9:
            continue
        lo, hi = a + keep, b - keep
        pieces = [(lo, hi)]
        inside = [w for w in words if w["end"] > a and w["start"] < b and w["end"] > lo and w["start"] < hi]
        if inside:
            held += 1
            pieces = []
            cursor = lo
            for w in sorted(inside, key=lambda w: w["start"]):
                if w["start"] - keep > cursor:
                    pieces.append((cursor, w["start"] - keep))
                cursor = max(cursor, w["end"] + keep)
            if hi > cursor:
                pieces.append((cursor, hi))
        for p, q in pieces:
            if q - p >= MIN_CUT:
                cuts.append((p, q, a, b))
    return cuts, held


def check_settings(min_silence: Any, keep: Any) -> None:
    """Raise `CutSilencesError` (`ops.cut_silences.setting_invalid`) unless both settings are numbers in range."""
    for name, value, low, high in (
        ("min_silence", min_silence, MIN_SILENCE, MAX_MIN_SILENCE),
        ("keep", keep, 0.0, MAX_KEEP),
    ):
        if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
            raise CutSilencesError("ops.cut_silences.setting_invalid", f"{name} must be a number", "", name)
        if not low <= value <= high:
            raise CutSilencesError(
                "ops.cut_silences.setting_invalid", f"{name} must be from {low:g} to {high:g} seconds", "", name
            )


def cut_silences(
    media: MediaStore,
    project: Project,
    *,
    asset: str | None = None,
    track_id: str | None = None,
    min_silence: float = DEFAULT_MIN_SILENCE,
    keep: float = DEFAULT_KEEP,
    asset_of: Callable[[Clip], str] = lambda c: c.asset,
    make_id: Callable[[], str] | None = None,
) -> tuple[Project, dict[str, Any]]:
    """Cut the stored silences of `min_silence` seconds or more out of the main track (or `track_id`, which must be
    magnetic), leaving `keep` seconds on each side. `asset` limits it to one asset; default every asset the track
    plays (one without a stored scan is skipped with a warning). Returns the new project and the report. Raises
    `CutSilencesError`; `timeline.TimelineError` for a rule of the timeline (locked track). Writes nothing."""
    check_settings(min_silence, keep)
    try:
        track = _main_track(project, track_id)
    except CutWordsError as exc:
        raise CutSilencesError(exc.code, str(exc), exc.hint, exc.field) from None
    if not track.magnetic:
        raise CutSilencesError(
            "ops.cut_words.track_not_magnetic",
            f"track {track.id} places clips by start time, so a cut would leave a hole",
            "cut on the main track",
            "track",
        )
    used = sorted({asset_of(c) for c in track.clips if c.kind == "media" and asset_of(c)})
    if asset is not None:
        if asset not in used:
            raise CutSilencesError(
                "ops.cut_words.asset_not_on_track",
                f"no clip of track {track.id} plays asset {asset}",
                "name an asset the track uses",
                "asset",
            )
        used = [asset]
    if not used:
        raise CutSilencesError("ops.cut_silences.no_media", f"track {track.id} has no media clips", "", "track")
    notes: list[tuple[str, str]] = []
    per_asset: list[tuple[str, list[tuple[float, float, float, float]]]] = []
    held_total = 0
    for a in used:
        silences = stored_silences(media, a)
        if not silences:
            notes.append(("ops.cut_silences.no_scan", f"asset {a} has no stored silence scan (or no silence): skipped"))
            continue
        transcript = transcribe.load(media, a)
        words = [w for s in transcript["segments"] for w in s["words"]] if transcript else []
        cuts, held = plan_silence_cuts(silences, words, min_silence=min_silence, keep=keep)
        held_total += held
        per_asset.append((a, cuts))
    if not per_asset:
        raise CutSilencesError(
            "ops.cut_silences.no_scan",
            "no asset on the track has a stored silence scan",
            "make one first: `split-video report --prepare` (media_report with prepare in MCP) or `propose`",
            "asset",
        )
    if held_total:
        notes.append(
            (
                "ops.cut_silences.words_in_silence",
                f"{held_total} silence(s) hold spoken words (scan and transcript disagree): cut around the words",
            )
        )
    before = track.end
    kwargs: dict[str, Any] = {"asset_of": asset_of}
    if make_id is not None:
        kwargs["make_id"] = make_id
    new = project
    cuts_out: list[dict[str, Any]] = []
    removed_all: list[dict[str, float | str]] = []
    dropped_all: list[dict[str, float | str]] = []
    for a, cuts in per_asset:
        if not cuts:
            continue
        new, removed, dropped = timeline_ops.remove_source_ranges(
            new, track.id, a, [(lo, hi) for lo, hi, _, _ in cuts], **kwargs
        )
        removed_all += removed
        dropped_all += dropped
        for lo, hi, sa, sb in cuts:
            on_timeline = sum(max(0.0, min(hi, x["end"]) - max(lo, x["start"])) for x in removed)  # type: ignore[operator]
            if on_timeline <= 1e-9:
                continue  # outside every clip's in..out
            cuts_out.append(
                {
                    "asset": a,
                    "source_start": r3(lo),
                    "source_end": r3(hi),
                    "source_seconds": r3(hi - lo),
                    "silence": {"start": r3(sa), "end": r3(sb)},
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
    if dropped_all:
        notes.append(
            (
                "ops.cut_words.sliver_dropped",
                f"{len(dropped_all)} leftover piece(s) shorter than {timeline_ops.MIN_CLIP:g}s went with the cut",
            )
        )
    slid = chapters.moved(project, new)
    if slid:
        notes.append((f"{'ops.cut_silences'}.chapters_moved", chapters.moved_note(slid)))
    report = {
        "assets": [a for a, _ in per_asset],
        "track": track.id,
        "min_silence": float(min_silence),
        "keep": float(keep),
        "cuts": cuts_out,
        "removed_silences": len(cuts_out),
        "source_seconds": r3(sum(x["end"] - x["start"] for x in removed_all)),  # type: ignore[operator]
        "output_seconds_saved": r3(before - after),
        "duration_before": r3(before),
        "duration_after": r3(after),
        "dropped": [{k: (r3(v) if isinstance(v, float) else v) for k, v in d.items()} for d in dropped_all],
        "chapters_moved": slid,
        "warnings": [{"code": c, "message": m} for c, m in notes],
    }
    return new, report
