"""A condensed plan: chosen keep spans, dead stretches and a target length become an edit plan, with a dry-run report (SPL-150).

`build_condensed_plan(media, store, asset_id, keep=[{start, end}, ...], target_seconds=..., project=...)` turns the
spans an agent chose (highlight candidates, or any `{start, end}` seconds of the recording) into ONE edit plan
(edit_plan.py: a single video track, one clip per kept piece, in source order) and reports what it keeps and what it
drops, against the target. It does not pick the spans. By default it asks `find_dead_stretches` for the waits and cuts
them out of the kept spans; `dead_mode="keep"` leaves them in (they are still reported), and `dead_stretches=[...]`
supplies the stretches instead of looking them up.

The default is a DRY RUN: nothing is written, the report says what the timeline would be. With `apply=True` the same
plan is applied (`edit_plan.apply_plan`: atomic, with `base_revision` for a replace) and the report carries the
result as `applied`. Over or under the target is a warning, never an error.

Rules, in order
---------------
1. Each keep span is clipped to `[0, asset duration]`; one wholly outside is dropped (`outside_asset`). A span with
   `end <= start` is a bad argument.
2. `order="source"` (default): spans are sorted and overlapping or touching ones merged (the merge is reported in
   `from`). `order="given"`: the order the caller gave, nothing merged (an overlap between two spans is a warning).
3. Dead stretches (cut mode) are removed from inside the kept spans, which splits a span in two when the stretch is in
   its middle. Stretches outside every kept span change nothing.
4. A piece shorter than `MIN_CLIP` (0.1 s, the shortest clip the timeline allows) is dropped (`too_short`) and listed.
5. Nothing left is `EmptyPlanError` (code `plan.empty`): there is no plan to build.

6. Joins. Every join between two output spans (a jump cut: two kept spans, or the two sides of a cut dead stretch)
   is a plain cut by default. `transition="crossfade"` makes every join a crossfade of `transition_duration` seconds
   (default 0.5), and `joins=[{"at": k, "transition": "cut" | "crossfade", "duration": s}]` overrides the one before
   span `k` of the report (k from 1; the first span has nothing before it). A crossfade overlaps the end of the span
   before with the start of this one, so each one makes the output its `duration` shorter than the kept time, and it
   is shortened to half of the shorter neighbour when it would not fit (`condensed.transition_shortened`).
   The edit plan the report carries has `transition` / `transition_duration` on the clips that crossfade, which is
   what the render shows.

7. Silences (optional, `silences={"min_silence": 1.0, "keep": 0.25}`, `{}` takes the defaults). The stored silences of
   the recording (the scan `report --prepare` makes; the same rules and defaults as `cut_silences`) are trimmed out of
   the kept pieces, after dead stretches, so `target`, `totals.output` and the report's spans are the length AFTER
   trimming and an agent can size its `keep` to hit the target in one pass. Applying gives the same clips as building
   the plan without `silences`, applying it, and running `cut_silences` (the `silences` of `apply_cleanup`) on the
   timeline. A piece a trim leaves under `MIN_CLIP` is dropped (`too_short`). The pieces one span is split into join as
   plain cuts (as `cut_silences` leaves them), and `joins[].at` counts the report's spans, split ones included. No
   stored silence scan is an error (`CondensedPlanError`), as for `cut_silences`.

The plan does not speed spans up (a clip's `speed` is set separately, SPL-121), so `totals.sped_up` is always 0 (it is
in the report so the shape will not change if it ever does).

The report (version 1)
----------------------
    {"version": 1, "asset": "a_...", "project": "reel", "dry_run": true, "order": "source",
     "target": {"seconds": 900.0, "tolerance": 45.0, "status": "over_target",       # or on_target, under_target
                "difference": 63.5},                                                 # output - target
     "totals": {"asset": 3600.0, "kept": 963.5, "cut": 2636.5, "cut_dead": 40.0, "cut_silence": 0.0, "sped_up": 0.0,
                "output": 963.5},
     "spans": [{"index": 0, "source_start": 120.0, "source_end": 300.0, "duration": 180.0,
                "output_start": 0.0, "output_end": 180.0, "from": [2, 0],       # `from`: indexes into `keep`
                "transition": "cut", "transition_duration": 0.0}],              # how it joins the span before
     "dropped": [{"from": [3], "start": 10.0, "end": 10.05, "duration": 0.05, "reason": "too_short"}],
     "dead_stretches": {"mode": "cut", "source": "found", "spans": [{"start", "end", "duration", "reason"}],
                        "cut_seconds": 40.0, "left_in_seconds": 0.0},
     "silences": null,                                    # with `silences`: {min_silence, keep, cuts, cut_seconds,
                                                          #   output_before, output_after}; output_after is `totals.output`
     "warnings": [{"code": "condensed.over_target", "message": "...", "hint": "..."}],
     "plan": {...}, "plan_check": {"clips", "duration", "revision", "action", "plan_hash", "warnings"},
     "applied": null}                                                                # apply_plan's result with apply=True
"""

from __future__ import annotations

import itertools
import json
import math
from typing import TYPE_CHECKING, Any

from split_video import assets, edit_plan, silence_cut, timeline, transcribe
from split_video import dead_stretches as dead
from split_video.media_store import MediaStore
from split_video.store import ProjectStore
from split_video.timefmt import r3
from split_video.timeline_ops import MIN_CLIP

if TYPE_CHECKING:
    from split_video.edit_ops import OpsTarget

VERSION = 1
ORDERS = ("source", "given")
DEAD_MODES = ("cut", "keep")
TRANSITIONS = tuple(timeline.TRANSITIONS)
DEFAULT_TRANSITION_SECONDS = 0.5
MAX_TRANSITION_SECONDS = 10.0
DEFAULT_TOLERANCE = 0.05  # of the target
_EPS = 1e-6
_TOUCH = 1e-3  # spans closer than this are adjacent


class CondensedPlanError(ValueError):
    """A bad argument (a span with end <= start, a non-positive target, an unknown order). The message says what is
    allowed."""


class EmptyPlanError(CondensedPlanError):
    """Nothing is left to keep after clipping, cutting dead stretches and dropping pieces that are too short."""

    error_code = "plan.empty"


def _span(name: str, i: int, raw: Any) -> tuple[float, float]:
    if not isinstance(raw, dict):
        raise CondensedPlanError(f"{name}[{i}] must be an object with start and end (seconds)")
    out = []
    for key in ("start", "end"):
        v = raw.get(key)
        if isinstance(v, bool) or not isinstance(v, int | float) or not math.isfinite(v):
            raise CondensedPlanError(f"{name}[{i}].{key} must be a number of seconds")
        out.append(float(v))
    if out[1] <= out[0]:
        raise CondensedPlanError(
            f"{name}[{i}] ends ({out[1]:g}) before it starts ({out[0]:g}): end must be above start"
        )
    return out[0], out[1]


def _merge(spans: list[tuple[float, float, list[int]]]) -> list[tuple[float, float, list[int]]]:
    out: list[tuple[float, float, list[int]]] = []
    for s, e, src in sorted(spans, key=lambda x: (x[0], x[1])):
        if out and s <= out[-1][1] + _TOUCH:
            ps, pe, psrc = out[-1]
            out[-1] = (ps, max(pe, e), psrc + src)
        else:
            out.append((s, e, list(src)))
    return out


def _subtract(s: float, e: float, dead: list[tuple[float, float]]) -> tuple[list[tuple[float, float]], float]:
    """The pieces of `[s, e]` outside every (sorted, disjoint) dead span, and the seconds removed."""
    pieces, cursor, removed = [], s, 0.0
    for ds, de in dead:
        if de <= cursor or ds >= e:
            continue
        lo, hi = max(ds, s), min(de, e)
        if lo > cursor:
            pieces.append((cursor, lo))
        removed += hi - lo
        cursor = max(cursor, hi)
    if cursor < e:
        pieces.append((cursor, e))
    return pieces, removed


def _overlap(spans: list[tuple[float, float, list[int]]], dead: list[tuple[float, float]]) -> float:
    return sum(max(0.0, min(e, de) - max(s, ds)) for s, e, _ in spans for ds, de in dead)


def _transition(name: str, value: Any, seconds: Any) -> tuple[str, float]:
    """A validated (transition, seconds): a cut has no length."""
    if value not in TRANSITIONS:
        raise CondensedPlanError(f"unknown {name} {value!r}: valid transitions are {', '.join(TRANSITIONS)}")
    if value == "cut":
        return "cut", 0.0
    if isinstance(seconds, bool) or not isinstance(seconds, int | float) or not 0 < seconds <= MAX_TRANSITION_SECONDS:
        raise CondensedPlanError(
            f"the crossfade length for {name} must be above 0 and at most {MAX_TRANSITION_SECONDS:g} seconds"
        )
    return "crossfade", float(seconds)


def _join_overrides(joins: list[dict[str, Any]] | None, default_seconds: float) -> dict[int, tuple[str, float]]:
    out: dict[int, tuple[str, float]] = {}
    for i, raw in enumerate(joins or []):
        if not isinstance(raw, dict) or set(raw) - {"at", "transition", "duration"}:
            raise CondensedPlanError(f"joins[{i}] must be an object with at, transition and optionally duration")
        at = raw.get("at")
        if isinstance(at, bool) or not isinstance(at, int) or at < 1:
            raise CondensedPlanError(f"joins[{i}].at must be a whole number from 1: the span the join leads into")
        if at in out:
            raise CondensedPlanError(f"joins[{i}].at repeats {at}: give each join once")
        out[at] = _transition(f"joins[{i}].transition", raw.get("transition"), raw.get("duration", default_seconds))
    return out


def _silence_settings(silences: dict[str, Any] | None) -> tuple[float, float] | None:
    """`(min_silence, keep)` from the `silences` argument (`None` = no trimming, `{}` = the defaults)."""
    if silences is None:
        return None
    if not isinstance(silences, dict) or set(silences) - {"min_silence", "keep"}:
        raise CondensedPlanError(
            "silences must be an object with min_silence and keep (seconds), or {} for the defaults"
        )
    min_silence = silences.get("min_silence", silence_cut.DEFAULT_MIN_SILENCE)
    keep = silences.get("keep", silence_cut.DEFAULT_KEEP)
    try:
        silence_cut.check_settings(min_silence, keep)
    except silence_cut.CutSilencesError as exc:
        raise CondensedPlanError(f"silences: {exc}") from None
    return float(min_silence), float(keep)


def _silence_ranges(media: MediaStore, asset_id: str, min_silence: float, keep: float) -> list[tuple[float, float]]:
    """The source ranges `cut_silences` would cut from this asset, merged and in order."""
    stored = silence_cut.stored_silences(media, asset_id)
    if not stored:
        raise CondensedPlanError(
            f"asset {asset_id} has no stored silence scan, so the silences cannot be sized into the plan: "
            "make one first (`split-video report --prepare`, media_report with prepare in MCP) or leave `silences` out"
        )
    transcript = transcribe.load(media, asset_id)
    words = [w for seg in transcript["segments"] for w in seg["words"]] if transcript else []
    cuts, _ = silence_cut.plan_silence_cuts(stored, words, min_silence=min_silence, keep=keep)
    return [(s, e) for s, e, _ in _merge([(lo, hi, []) for lo, hi, _, _ in cuts])]


def build_condensed_plan(
    media: MediaStore,
    store: ProjectStore,
    asset_id: str,
    keep: list[dict[str, Any]],
    target_seconds: float,
    project: str | None,
    *,
    dead_mode: str = "cut",
    dead_stretches: list[dict[str, Any]] | None = None,
    dead_preset: str = dead.DEFAULT_PRESET,
    order: str = "source",
    tolerance_seconds: float | None = None,
    mode: str = "create",
    base_revision: int | None = None,
    replace_unconditionally: bool = False,
    apply: bool = False,
    transition: str = "cut",
    transition_duration: float = DEFAULT_TRANSITION_SECONDS,
    joins: list[dict[str, Any]] | None = None,
    silences: dict[str, Any] | None = None,
    target: OpsTarget | None = None,
) -> dict[str, Any]:
    """The condensed plan and its report (see the module docstring). Writes nothing unless `apply`.

    With `target` (a recording's own timeline, `project.video_ops_target`) the plan replaces that timeline's clips in
    one undoable edit instead of creating a named project: `project`, `mode` and `replace_unconditionally` are not
    used, `base_revision` is the timeline's revision (a stale one is a `RevisionConflictError`, also on the dry run).

    `CondensedPlanError` for bad arguments, `EmptyPlanError` when nothing is left, `AssetNotFoundError` for an unknown
    asset, `PlanInvalidError` when the plan is not valid (for instance `mode: create` on an existing project: fix it
    the same way as for `apply_plan`), `RevisionConflictError` for a stale `base_revision` on apply or on the dry run
    of a replace."""
    if order not in ORDERS:
        raise CondensedPlanError(f"unknown order {order!r}: valid orders are {', '.join(ORDERS)}")
    if dead_mode not in DEAD_MODES:
        raise CondensedPlanError(f"unknown dead_mode {dead_mode!r}: valid modes are {', '.join(DEAD_MODES)}")
    if isinstance(target_seconds, bool) or not isinstance(target_seconds, int | float) or not target_seconds > 0:
        raise CondensedPlanError("target_seconds must be a number above 0")
    if not isinstance(keep, list) or not keep:
        raise CondensedPlanError("keep must be a non-empty list of {start, end} spans")
    tolerance = DEFAULT_TOLERANCE * target_seconds if tolerance_seconds is None else tolerance_seconds
    if isinstance(tolerance, bool) or not isinstance(tolerance, int | float) or tolerance < 0:
        raise CondensedPlanError("tolerance_seconds must be a number, 0 or more")

    silence_settings = _silence_settings(silences)
    default_join = _transition("transition", transition, transition_duration)
    overrides = _join_overrides(joins, transition_duration)

    asset = assets.get_asset(media, asset_id)
    duration = asset.duration
    warnings: list[dict[str, str]] = []

    def warn(code: str, message: str, hint: str = "") -> None:
        warnings.append({"code": code, "message": message, "hint": hint})

    # 1. clip the keep spans to the asset
    dropped: list[dict[str, Any]] = []
    spans: list[tuple[float, float, list[int]]] = []
    for i, raw in enumerate(keep):
        s, e = _span("keep", i, raw)
        if s >= duration - _EPS or e <= _EPS:
            dropped.append(
                {"from": [i], "start": r3(s), "end": r3(e), "duration": r3(e - s), "reason": "outside_asset"}
            )
            warn(
                "condensed.span_dropped",
                f"keep[{i}] ({s:g}-{e:g}) is outside the asset, which is {duration:g} s long",
                "check the times are seconds on this asset",
            )
            continue
        cs, ce = max(s, 0.0), min(e, duration)
        if cs > s + _EPS or ce < e - _EPS:
            warn(
                "condensed.span_clipped",
                f"keep[{i}] ({s:g}-{e:g}) was clipped to {cs:g}-{ce:g} (the asset is {duration:g} s long)",
            )
        spans.append((cs, ce, [i]))

    # 2. order and merge
    if order == "source":
        merged = _merge(spans)
    else:
        merged = spans
        ordered = sorted(spans, key=lambda x: x[0])
        for (_, pe, psrc), (ns, _, nsrc) in itertools.pairwise(ordered):
            if ns < pe - _EPS:
                warn(
                    "condensed.overlap",
                    f"keep[{psrc[0]}] and keep[{nsrc[0]}] overlap, so that part plays twice",
                    "use order 'source' to merge overlapping spans",
                )

    # 3. dead stretches
    dead_source = "none"
    found_spans: list[dict[str, Any]] = []
    if dead_stretches is not None:
        dead_source = "given"
        found_spans = [
            {"start": r3(s), "end": r3(e), "duration": r3(e - s), "reason": str(raw.get("reason", "given"))}
            for i, raw in enumerate(dead_stretches)
            for s, e in [_span("dead_stretches", i, raw)]
        ]
    else:
        try:
            found = dead.find_dead_stretches(media, asset.id, preset=dead_preset)
            dead_source = "found"
            found_spans = [{k: s[k] for k in ("start", "end", "duration", "reason")} for s in found["spans"]]
        except dead.NoSignalsError as exc:
            warn(
                "condensed.dead_unavailable",
                "dead stretches were not looked for: no transcript or screen activity is stored",
                str(exc),
            )
    merged_dead = _merge([(d["start"], d["end"], []) for d in found_spans])
    dead_pairs = [(s, e) for s, e, _ in merged_dead]
    left_in = _overlap(merged, dead_pairs)
    cut_dead = 0.0
    pieces: list[tuple[float, float, list[int]]] = []
    for s, e, src in merged:
        if dead_mode == "cut" and dead_pairs:
            parts, removed = _subtract(s, e, dead_pairs)
            cut_dead += removed
            pieces.extend((a, b, src) for a, b in parts)
        else:
            pieces.append((s, e, src))
    if dead_mode == "cut":
        left_in = 0.0

    # 4. too short
    kept: list[tuple[float, float, list[int]]] = []
    for s, e, src in pieces:
        if r3(e - s) < MIN_CLIP - _EPS:
            dropped.append({"from": src, "start": r3(s), "end": r3(e), "duration": r3(e - s), "reason": "too_short"})
            warn(
                "condensed.span_dropped",
                f"a piece of keep {src} ({r3(s):g}-{r3(e):g}) is {r3(e - s):g} s, under the {MIN_CLIP:g} s a clip needs",
                "widen the span or leave it out",
            )
        else:
            kept.append((s, e, src))
    # 5. silences: trim the stored ones out of the kept pieces, as `cut_silences` would on the finished timeline
    inner: list[bool] = [False] * len(kept)  # a piece that continues the span before it (joins as a plain cut)
    silence_report: dict[str, Any] | None = None
    cut_silence = 0.0
    if silence_settings is not None and kept:
        ranges = _silence_ranges(media, asset.id, *silence_settings)
        untrimmed = kept
        trimmed: list[tuple[float, float, list[int]]] = []
        inner = []
        for s, e, src in kept:
            parts, removed = _subtract(s, e, ranges)
            cut_silence += removed
            first = True
            for a, b in parts:
                if r3(b - a) < MIN_CLIP - _EPS:
                    dropped.append(
                        {"from": src, "start": r3(a), "end": r3(b), "duration": r3(b - a), "reason": "too_short"}
                    )
                    warn(
                        "condensed.span_dropped",
                        f"a piece of keep {src} ({r3(a):g}-{r3(b):g}) is {r3(b - a):g} s after trimming silences, "
                        f"under the {MIN_CLIP:g} s a clip needs",
                        "widen the span or leave it out",
                    )
                    continue
                trimmed.append((a, b, src))
                inner.append(not first)
                first = False
        kept = trimmed
        silence_report = {
            "min_silence": silence_settings[0],
            "keep": silence_settings[1],
            "cuts": sum(1 for lo, hi in ranges if any(lo < e and hi > s for s, e, _ in untrimmed)),
            "cut_seconds": r3(cut_silence),
        }
    if not kept:
        raise EmptyPlanError(
            "nothing is left to keep: every span was outside the asset, cut away as dead time or too short "
            f"({len(dropped)} dropped, {r3(cut_dead):g} s cut as dead stretches)"
        )

    for at in overrides:
        if at >= len(kept):
            raise CondensedPlanError(
                f"joins: there is no join before span {at}; the plan has {len(kept)} spans, so joins are 1 to {len(kept) - 1}"
            )

    # the report's spans, with output times; a crossfade pulls a span back over the end of the one before it
    report_spans: list[dict[str, Any]] = []
    clips: list[dict[str, Any]] = []
    cursor = kept_seconds = 0.0
    for k, (s, e, src) in enumerate(kept):
        s, e = r3(s), r3(e)
        length = r3(e - s)
        style, wanted = ("cut", 0.0) if k == 0 else overrides.get(k, ("cut", 0.0) if inner[k] else default_join)
        overlap = 0.0
        if style == "crossfade":
            before = report_spans[-1]
            room = min(length, before["duration"] - before["transition_duration"]) / 2
            overlap = r3(min(wanted, room))
            if overlap < wanted - _EPS:
                warn(
                    "condensed.transition_shortened",
                    f"the crossfade into span {k} was shortened from {wanted:g} s to {overlap:g} s to fit",
                    "a crossfade is at most half of the shorter span next to it",
                )
        start = r3(cursor - overlap)
        report_spans.append(
            {
                "index": k,
                "source_start": s,
                "source_end": e,
                "duration": length,
                "output_start": start,
                "output_end": r3(start + length),
                "from": src,
                "transition": style,
                "transition_duration": overlap,
            }
        )
        clip: dict[str, Any] = {"asset": asset.id, "in": s, "out": e}
        if overlap > 0:
            clip.update(transition="crossfade", transition_duration=overlap)
        clips.append(clip)
        cursor = start + length
        kept_seconds += length
    total = r3(cursor)
    if silence_report is not None:
        silence_report["output_before"] = r3(total + cut_silence)
        silence_report["output_after"] = total

    difference = r3(total - target_seconds)
    if abs(difference) <= tolerance + _EPS:
        status = "on_target"
    elif difference > 0:
        status = "over_target"
        warn(
            "condensed.over_target",
            f"the cut is {total:g} s, {difference:g} s over the {target_seconds:g} s target",
            "drop a span, tighten a span or cut dead stretches; the plan is valid as it is",
        )
    else:
        status = "under_target"
        warn(
            "condensed.under_target",
            f"the cut is {total:g} s, {-difference:g} s under the {target_seconds:g} s target",
            "add a span or widen one; the plan is valid as it is",
        )

    if target is not None:
        project, mode, replace_unconditionally = target.name, "create", False
    elif not project:
        raise CondensedPlanError("give the project to build, or the video whose own timeline to replace")
    plan: dict[str, Any] = {
        "schema_version": edit_plan.SCHEMA_VERSION,
        "project": "video" if target is not None else project,
        "mode": mode,
        "tracks": [{"kind": "video", "clips": clips}],
        "meta": {"by": "condensed_plan", "asset": asset.id, "target_seconds": target_seconds},
    }
    if base_revision is not None and target is None:
        plan["base_revision"] = base_revision
    if replace_unconditionally:
        plan["replace_unconditionally"] = True

    checked = edit_plan.apply_plan(media, store, plan, dry_run=True, base_revision=base_revision, target=target)
    plan_check = {k: checked[k] for k in ("clips", "duration", "revision", "action", "plan_hash", "warnings")}
    for w in checked["warnings"]:
        warn(w["code"], w["message"], w.get("hint", ""))
    applied = edit_plan.apply_plan(media, store, plan, base_revision=base_revision, target=target) if apply else None

    return {
        "version": VERSION,
        "asset": asset.id,
        "project": project,
        "dry_run": not apply,
        "order": order,
        "target": {
            "seconds": r3(float(target_seconds)),
            "tolerance": r3(float(tolerance)),
            "status": status,
            "difference": difference,
        },
        "totals": {
            "asset": r3(duration),
            "kept": r3(kept_seconds),
            "cut": r3(max(0.0, duration - kept_seconds)),
            "cut_dead": r3(cut_dead),
            "cut_silence": r3(cut_silence),
            "sped_up": 0.0,  # the plan does not speed spans up (clip speed, SPL-121, is a clip property)
            "output": total,
        },
        "spans": report_spans,
        "dropped": dropped,
        "silences": silence_report,
        "dead_stretches": {
            "mode": dead_mode,
            "source": dead_source,
            "spans": found_spans,
            "cut_seconds": r3(cut_dead),
            "left_in_seconds": r3(left_in),
        },
        "warnings": warnings,
        "plan": plan,
        "plan_check": plan_check,
        "applied": applied,
    }


def dumps(doc: dict[str, Any]) -> str:
    """The document as the CLI's `--json` prints it: compact JSON."""
    return json.dumps(doc, separators=(",", ":"), ensure_ascii=False)
