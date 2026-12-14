"""Time ranges of a recording that are not the speaker: an AI voice, a played-back clip, a guest (SPL-152).

The transcript has every voice in it, so filler detection and highlight speech-rate scoring would count somebody
else's words as the speaker's. An agent or a person tags those ranges here; `speech_cleanup` (filler, repeat and
false-start candidates) and `highlights` (the speech-rate signal) skip them. Nothing identifies a speaker
automatically: the ranges are given.

One document per asset, stored through `MediaStore.save_cache(<asset media id>, "not-speaker", ...)`: a sidecar next to
the video (like `publish_metadata.py`), so it survives the `make dev` container and a changed file starts afresh. It is
revisioned: `revision` is 0 when nothing was saved and each write adds 1; writes take `base_revision` and a stale one is
a `RevisionConflictError` with nothing written.

The document (version 1)
------------------------
    {"version": 1, "revision": 2, "asset": "a_...",
     "spans": [{"start": 62.0, "end": 95.5, "label": "AI voice"}]}

`spans` are seconds into the asset, sorted, each `0 <= start < end <= duration` (a span a hair past the end is clipped), at
most `MAX_SPANS`, labels optional (at most `MAX_LABEL` characters). `set_spans` REPLACES the list: overlapping or touching
spans are merged (the first label that is not empty is kept), so the stored list never overlaps. A word counts as not the
speaker's when its middle falls inside a span.
"""

from __future__ import annotations

import math
import threading
from collections.abc import Sequence
from typing import Any

from split_video import assets
from split_video import store as store_module
from split_video.media_store import MediaStore
from split_video.timeline import TimelineError

VERSION = 1
CACHE_NAME = "not-speaker"
MAX_SPANS = 500
MAX_LABEL = 100
END_TOLERANCE = 0.001

_LOCK = threading.Lock()


class NotSpeakerError(TimelineError):
    """The spans are refused (a bad range, too many, a label over its limit)."""


def _doc(asset_id: str, revision: int, spans: list[dict[str, Any]]) -> dict[str, Any]:
    return {"version": VERSION, "revision": revision, "asset": asset_id, "spans": spans}


def load(media: MediaStore, asset_id: str) -> dict[str, Any]:
    """The asset's not-speaker document (no spans, revision 0, when nothing was saved). `AssetNotFoundError` for an
    unknown id."""
    asset = assets.get_asset(media, asset_id)
    stored = media.load_cache(asset.path, CACHE_NAME)
    if not isinstance(stored, dict) or stored.get("version") != VERSION or not isinstance(stored.get("spans"), list):
        return _doc(asset.id, 0, [])
    return _doc(asset.id, int(stored.get("revision", 0)), stored["spans"])


def spans_of(doc: dict[str, Any]) -> list[tuple[float, float]]:
    """The `(start, end)` pairs of a document, in time order."""
    return [(float(s["start"]), float(s["end"])) for s in doc["spans"]]


def spans(media: MediaStore, asset_id: str) -> list[tuple[float, float]]:
    """The asset's tagged ranges as `(start, end)` pairs (empty when none)."""
    return spans_of(load(media, asset_id))


def inside(ranges: Sequence[tuple[float, float]], start: float, end: float) -> bool:
    """Whether the middle of `[start, end]` falls in one of `ranges` (how a word is judged)."""
    mid = (start + end) / 2
    return any(a <= mid <= b for a, b in ranges)


def _number(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or math.isnan(value):
        raise NotSpeakerError(f"{name} must be a number of seconds")
    return float(value)


def _normalise(raw: Any, duration: float) -> list[dict[str, Any]]:
    if not isinstance(raw, list | tuple):
        raise NotSpeakerError("spans must be a list of {start, end, label?} ranges")
    if len(raw) > MAX_SPANS:
        raise NotSpeakerError(f"{len(raw)} spans; at most {MAX_SPANS}")
    clean: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict) or not {"start", "end"} <= set(item) or set(item) - {"start", "end", "label"}:
            raise NotSpeakerError("each span is {start, end} in seconds, with an optional label")
        start, end = _number("start", item["start"]), _number("end", item["end"])
        label = item.get("label") or ""
        if not isinstance(label, str):
            raise NotSpeakerError("a span's label must be text")
        label = " ".join(label.split())
        if len(label) > MAX_LABEL:
            raise NotSpeakerError(f"a label is {len(label)} characters; at most {MAX_LABEL}")
        if start < 0 or end <= start:
            raise NotSpeakerError(f"a span needs 0 <= start < end, not {start:g}..{end:g}")
        if end > duration + END_TOLERANCE:
            raise NotSpeakerError(
                f"span {start:g}..{end:g} s is past the end of the asset, which is {duration:g} s long"
            )
        clean.append({"start": round(start, 3), "end": round(min(end, duration), 3), "label": label})
    clean.sort(key=lambda s: (s["start"], s["end"]))
    merged: list[dict[str, Any]] = []
    for span in clean:
        if merged and span["start"] <= merged[-1]["end"]:
            last = merged[-1]
            last["end"] = max(last["end"], span["end"])
            last["label"] = last["label"] or span["label"]
        else:
            merged.append(dict(span))
    return merged


def set_spans(media: MediaStore, asset_id: str, new_spans: Any, *, base_revision: int | None = None) -> dict[str, Any]:
    """Replace the asset's tagged ranges with `new_spans` (`[]` clears them) and return the new document (revision + 1).
    `NotSpeakerError` for a bad range, too many spans or a long label, `RevisionConflictError` for a stale
    `base_revision` (nothing written), `AssetNotFoundError` for an unknown asset."""
    asset = assets.get_asset(media, asset_id)
    clean = _normalise(new_spans, asset.duration)
    with _LOCK:
        current = load(media, asset.id)
        store_module.check_base_revision("not-speaker spans", asset.id, current["revision"], base_revision)
        doc = _doc(asset.id, current["revision"] + 1, clean)
        media.save_cache(asset.path, CACHE_NAME, doc)
    return doc
