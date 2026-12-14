"""Hiding parts of a recording in the render: blur or box a region, mute or bleep the sound (SPL-175, SPL-176).

A redaction (`timeline.Redaction`) is a span of a recording, `start` to `end` seconds into an `asset`, plus what to do:

- `blur`: the `region` of the picture is pixelated and blurred until it cannot be read;
- `box`: the `region` is covered by a solid black box;
- `mute`: the finished video's sound is silent over the span;
- `bleep`: the finished video's sound is a 1 kHz tone over the span.

`region` is `(x, y, w, h)`, fractions of the SOURCE frame with the origin at its top-left (like a clip's crop), so it is
the same wherever the clip is later cropped, fitted, scaled or moved. Like a chapter, a redaction belongs to the
recording, not to a time in the finished video: cutting, trimming, reordering or re-using the recording moves it with
its content, and every clip of that asset that shows any part of the span is redacted. A span no clip shows has no
effect (and costs nothing). Nothing here touches ffmpeg; `render.py` turns `windows` and `audio_spans` into filters.

Blur and box act on the clip's own picture before it is cropped or fitted, so a preview frame or range
(`preview.py`) shows exactly what the export will. Mute and bleep act on the finished mix: everything heard over the span
is silenced (or replaced by the tone), including other tracks, so nothing can leak through a second source. Captions
are not drawn for words that fall in a mute or bleep span.

`from_findings` turns the confirmed findings of the secret scan (`secret_scan.py`) into `add_redaction` ops with a safety
pad; reviewing a finding does not redact anything until those ops are applied.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Any

from split_video.timeline import REDACTION_KINDS, Clip, Project, Redaction, ms
from split_video.timeline_ops import RuleViolation

MAX_REDACTIONS = 500
PICTURE_KINDS = ("blur", "box")
SOUND_KINDS = ("mute", "bleep")
MIN_REGION = 0.01  # fraction of the frame; smaller is not a region anybody can aim at
DEFAULT_PAD = 1.0  # seconds added each side of a finding by `from_findings`


def _span(start: float, end: float) -> None:
    for name, value in (("start", start), ("end", end)):
        if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
            raise RuleViolation("redaction_span", f"`{name}` must be a number of seconds")
    if start < 0 or end <= start:
        raise RuleViolation("redaction_span", "a redaction needs 0 <= start < end (seconds into the recording)")


def check_region(
    region: dict[str, Any] | tuple[float, ...] | None, kind: str
) -> tuple[float, float, float, float] | None:
    """The region a redaction of `kind` carries, validated: required for `blur` and `box`, not allowed for `mute` and
    `bleep`; x, y in 0..1, w and h at least `MIN_REGION`, x+w and y+h at most 1."""
    if kind in SOUND_KINDS:
        if region is not None:
            raise RuleViolation("redaction_region", f"a {kind} has no picture region")
        return None
    if region is None:
        raise RuleViolation("redaction_region", f"a {kind} needs a `region` {{x, y, w, h}} (fractions of the frame)")
    try:
        x, y, w, h = (region[k] for k in "xywh") if isinstance(region, dict) else region  # type: ignore[misc]
        x, y, w, h = float(x), float(y), float(w), float(h)
    except (KeyError, TypeError, ValueError):
        raise RuleViolation("redaction_region", "the region needs numbers x, y, w and h") from None
    eps = 1e-9
    if not all(math.isfinite(v) for v in (x, y, w, h)) or not (
        0 <= x <= 1 and 0 <= y <= 1 and w >= MIN_REGION and h >= MIN_REGION and x + w <= 1 + eps and y + h <= 1 + eps
    ):
        raise RuleViolation(
            "redaction_region",
            f"the region must have x, y in 0..1, w and h at least {MIN_REGION:g}, and x+w and y+h at most 1",
        )
    return (x, y, min(w, 1 - x), min(h, 1 - y))


def add_redaction(
    project: Project,
    redaction_id: str,
    asset: str,
    start: float,
    end: float,
    kind: str,
    region: dict[str, Any] | tuple[float, ...] | None = None,
) -> Project:
    """Add a redaction of `asset` from `start` to `end` seconds. `RuleViolation` for an unknown kind, a bad span or
    region, or too many redactions."""
    if kind not in REDACTION_KINDS:
        raise RuleViolation("redaction_kind", f"unknown redaction kind {kind!r}; valid: {', '.join(REDACTION_KINDS)}")
    if not asset:
        raise RuleViolation("redaction_span", "a redaction needs the `asset` of the recording")
    _span(start, end)
    checked = check_region(region, kind)
    if len(project.redactions) >= MAX_REDACTIONS:
        raise RuleViolation("redaction_span", f"at most {MAX_REDACTIONS} redactions per project")
    new = Redaction(redaction_id, asset, float(start), float(end), kind, checked)
    return replace(project, redactions=(*project.redactions, new))


def remove_redaction(project: Project, redaction_id: str) -> Project:
    if redaction_id not in {r.id for r in project.redactions}:
        raise RuleViolation("redaction_not_found", f"no redaction {redaction_id!r}")
    return replace(project, redactions=tuple(r for r in project.redactions if r.id != redaction_id))


@dataclass(frozen=True)
class Window:
    """The part of a redaction one clip shows, in timeline seconds from the start of the clip."""

    redaction: Redaction
    start: float
    end: float


def windows(project: Project, clip: Clip, kinds: tuple[str, ...] = PICTURE_KINDS) -> list[Window]:
    """The picture redactions (by default) that apply to `clip`: those of its asset that overlap `[in, out)`, cut to the
    clip, in the order they were added."""
    if clip.kind != "media" or not clip.asset:
        return []
    out: list[Window] = []
    for r in project.redactions:
        if r.asset != clip.asset or r.kind not in kinds:
            continue
        a, b = max(r.start, clip.in_point), min(r.end, clip.out_point)
        if b > a:
            out.append(Window(r, (a - clip.in_point) / clip.speed, (b - clip.in_point) / clip.speed))
    return out


def audio_spans(project: Project) -> dict[str, list[tuple[float, float]]]:
    """Where the finished video is muted or bleeped: `{"mute": [(start, end)], "bleep": [...]}` in seconds of the
    finished video (merged, in time order). A span is found by looking at every media clip of the redacted asset on any
    track, so the sound of a recording that is used twice is hidden both times."""
    found: dict[str, list[tuple[float, float]]] = {k: [] for k in SOUND_KINDS}
    for track in project.tracks:
        for clip in track.clips:
            for w in windows(project, clip, SOUND_KINDS):
                found[w.redaction.kind].append((clip.start + w.start, clip.start + w.end))
    return {kind: _merge(spans) for kind, spans in found.items() if spans}


def silent_spans(project: Project) -> list[tuple[float, float]]:
    """Every span in which the finished video's words must not be captioned (mute and bleep), merged."""
    spans = [s for kind in audio_spans(project).values() for s in kind]
    return _merge(spans)


def _merge(spans: list[tuple[float, float]]) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def to_dict(r: Redaction) -> dict[str, Any]:
    """A redaction as the timeline view and the API show it."""
    return {
        "id": r.id,
        "asset": r.asset,
        "start": ms(r.start),
        "end": ms(r.end),
        "kind": r.kind,
        "region": None if r.region is None else {k: round(v, 6) + 0.0 for k, v in zip("xywh", r.region, strict=True)},
    }


# --- from the secret scan -----------------------------------------------------------------------------------------


def from_findings(
    document: dict[str, Any],
    *,
    pad: float = DEFAULT_PAD,
    region: dict[str, Any] | None = None,
    screen_kind: str = "blur",
    spoken: str = "mute",
) -> list[dict[str, Any]]:
    """`add_redaction` ops (dicts for `edit_ops.apply_ops`) for the CONFIRMED findings of a secret findings document
    (`secret_scan.load`); flagged and dismissed ones are left alone, so a human decision always comes first.

    A screen finding becomes a `blur` (or `box`, `screen_kind="box"`) of `region` from `earliest_start` (the sampled frame
    before the one that saw it: the secret appeared somewhere after that) to `end`. The text scan knows when a secret
    was on screen but not where, so `region` (`{x, y, w, h}`, fractions of the frame) defaults to the whole frame; pass
    the box of the terminal pane to hide less. A spoken finding becomes a `mute` (or `bleep`, `spoken="bleep"`) over
    its words. Both are widened by `pad` seconds each side (never below 0)."""
    if pad < 0 or not math.isfinite(pad):
        raise RuleViolation("redaction_span", "pad must be a number of seconds, 0 or more")
    if screen_kind not in PICTURE_KINDS:
        raise RuleViolation("redaction_kind", f"screen_kind must be one of {', '.join(PICTURE_KINDS)}")
    if spoken not in SOUND_KINDS:
        raise RuleViolation("redaction_kind", f"spoken must be one of {', '.join(SOUND_KINDS)}")
    asset = document["asset"]
    ops: list[dict[str, Any]] = []
    for f in document["findings"]:
        if f.get("status") != "confirmed":
            continue
        start = max(0.0, (f["earliest_start"] if f["source"] == "screen" else f["start"]) - pad)
        op: dict[str, Any] = {
            "op": "add_redaction",
            "id": f"red_{f['id'][2:]}",
            "asset": asset,
            "start": round(start, 3),
            "end": round(f["end"] + pad, 3),
        }
        if f["source"] == "screen":
            op |= {"kind": screen_kind, "region": dict(region) if region else {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}}
        else:
            op["kind"] = spoken
        ops.append(op)
    return ops
