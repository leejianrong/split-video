"""Plain-language descriptions of sampled frames, per timestamp, stored with the asset (SPL-97).

An agent that wants to know what was on screen at 00:41:10 should not have to look at pixels. This module samples frames
and has a small local vision-language model write one caption for each; the captions are kept with a timestamp.

The captioner
-------------
`Captioner` is the whole contract with a model: `name` and `caption(frame_path) -> str` (the path is a `str`). `SmolVlmCaptioner` is the one
real implementation, behind the optional extra (`pip install 'split-video[describe]'`: transformers, torch, pillow).
The model is a PROPOSAL (SPL-97 is flagged for a human decision, see docs/describe.md): swap it by `--model` /
`model=` / `SPLIT_VIDEO_DESCRIBE_MODEL` (any Hugging Face image-text-to-text repo that the transformers
`AutoModelForImageTextToText` class loads) or by writing another `Captioner`. Tests pass a fake.

Without the extra every entry point raises `DescribeUnavailableError` (the install hint; catalogue code
`extra.describe_missing`). Weights are never downloaded unless `SPLIT_VIDEO_DESCRIBE_ALLOW_DOWNLOAD=1`: otherwise
the first caption raises `DescribeModelMissingError` (`describe.model_missing`, as transcription does).
`SPLIT_VIDEO_WORKER_MODEL_DIR`, when set, is where the weights are looked for.

Which frames
------------
The frames of `ocr.schedule`: a frame after each scene change (`scenes.load`; none if `scenes` has not run) plus one
every `interval` seconds (default 30), no two closer than 2 s, at most `max_frames`. They are read from the proxy when
there is one (`frames.extract_frame` source "auto", 512 px wide), one at a time.

Bound for a 90 minute (5400 s) proxy: at the default interval that is at most 181 interval frames, and scene frames
add as many as there are scene changes, but never more than `max_frames` (default 300, at most 2000) in all. Memory is
one model (about 1 GB in float32 for the default, from its parameter count, not measured) plus one 512 px JPEG and its
decoded image; nothing grows with the recording. The stored document is at most `max_frames * (MAX_CAPTION_CHARS +
about 60)` bytes, 0.17 MB at the default. Time is `max_frames` times the seconds one caption takes on the machine
(plus about 0.2 s to cut the frame): the cap is what makes the run bounded, not a measured speed.

The document
------------
`MediaStore.save_cache(<asset path>, "describe", ...)`, keyed by the file's size and mtime (stale when it changes):

    {"version": 1, "asset": "a_...", "model": "HuggingFaceTB/SmolVLM-256M-Instruct", "duration": 5400.0,
     "interval": 30.0, "max_frames": 300, "scenes_used": true, "capped": false, "frames_before_cap": 212,
     "descriptions": [{"time": 12.0, "text": "A code editor with a Python file open.", "source_scene": false}, ...]}

`describe` is idempotent: a current document made with the same model, `interval`, `max_frames` and scene
availability is reused. A failed or cancelled run stores nothing.
"""

from __future__ import annotations

import importlib.util
import os
import tempfile
import threading
from collections.abc import Callable
from typing import Any, Protocol

from split_video import assets, frames, ocr, scenes
from split_video.ffmpeg import ExtractError
from split_video.jobs import CancelToken
from split_video.media_store import MediaStore

VERSION = 1
CACHE_NAME = "describe"

DEFAULT_MODEL = "HuggingFaceTB/SmolVLM-256M-Instruct"
MODEL_ENV = "SPLIT_VIDEO_DESCRIBE_MODEL"
ALLOW_DOWNLOAD_ENV = "SPLIT_VIDEO_DESCRIBE_ALLOW_DOWNLOAD"
MODEL_DIR_ENV = "SPLIT_VIDEO_WORKER_MODEL_DIR"
PROMPT = "Describe what is on screen in one or two plain sentences."

DEFAULT_INTERVAL = ocr.DEFAULT_INTERVAL
MIN_INTERVAL = ocr.MIN_INTERVAL
DEFAULT_MAX_FRAMES = 300
MAX_FRAMES_LIMIT = 2000
FRAME_WIDTH = 512
MAX_CAPTION_CHARS = 500
DEFAULT_PAGE = 50
MAX_PAGE = 100  # 100 captions of MAX_CAPTION_CHARS stay under the 64 KB MCP result cap (docs/tool-response-caps.md)

AUDIO_ONLY = "audio-only asset"
UNAVAILABLE = (
    "Describing frames needs the optional vision packages, which are not installed. Install them with "
    "`pip install 'split-video[describe]'` (or `uv sync --extra describe` in a source checkout)."
)
NOT_FOUND_HINT = (
    "run `split-video describe <target>` (CLI), the describe_asset tool (MCP) or POST /api/v1/assets/{id}/describe "
    "(HTTP) to make them"
)

ProgressFn = Callable[[int, int], None]  # (frames done, frames in all)


class DescribeUnavailableError(RuntimeError):
    """The optional packages are not installed. The message is the install hint."""

    def __init__(self, detail: str = "") -> None:
        super().__init__(UNAVAILABLE + (f" ({detail})" if detail else ""))


class DescribeModelMissingError(RuntimeError):
    """The model's weights are not on this machine and downloading them is not allowed."""

    error_code = "describe.model_missing"

    def __init__(self, model: str) -> None:
        super().__init__(f"the description model {model!r} is not on this machine and downloads are not allowed")
        self.details = {"model": model}


class DescribeNotFoundError(LookupError):
    """The asset has no current descriptions (never made, or the file changed since)."""


class DescribeArgumentError(ValueError):
    """A bad interval, frame cap, span or page size."""


class Captioner(Protocol):
    name: str  # recorded in the document: the model id

    def caption(self, frame: str) -> str:
        """One plain-language description of the image file at path `frame`."""
        ...


class SmolVlmCaptioner:
    """SmolVLM through transformers. The model loads on the first caption, so making one is cheap."""

    def __init__(self, model: str) -> None:
        self.name = model
        self._loaded: tuple[Any, Any] | None = None

    def _load(self) -> tuple[Any, Any]:
        from transformers import AutoModelForImageTextToText, AutoProcessor

        local = os.environ.get(ALLOW_DOWNLOAD_ENV, "").strip() not in ("1", "true", "yes")
        folder = os.environ.get(MODEL_DIR_ENV, "").strip() or None
        try:
            processor = AutoProcessor.from_pretrained(self.name, cache_dir=folder, local_files_only=local)
            model = AutoModelForImageTextToText.from_pretrained(self.name, cache_dir=folder, local_files_only=local)
        except OSError as exc:  # transformers' "not in the local cache" / "cannot reach the hub"
            if local:
                raise DescribeModelMissingError(self.name) from exc
            raise
        return processor, model.eval()

    def caption(self, frame: str) -> str:
        import torch
        from PIL import Image

        if self._loaded is None:
            self._loaded = self._load()
        processor, model = self._loaded
        messages = [{"role": "user", "content": [{"type": "image"}, {"type": "text", "text": PROMPT}]}]
        prompt = processor.apply_chat_template(messages, add_generation_prompt=True)
        with Image.open(frame) as image:
            inputs = processor(text=prompt, images=[image.convert("RGB")], return_tensors="pt")
        with torch.inference_mode():
            out = model.generate(**inputs, max_new_tokens=80, do_sample=False)
        return processor.batch_decode(out[:, inputs["input_ids"].shape[1] :], skip_special_tokens=True)[0]


def model_name(model: str | None = None) -> str:
    return (model or os.environ.get(MODEL_ENV, "")).strip() or DEFAULT_MODEL


def default_captioner(model: str | None = None) -> Captioner:
    """The real captioner, or `DescribeUnavailableError` (with the install hint) when an extra package is missing."""
    missing = [m for m in ("transformers", "torch", "PIL") if importlib.util.find_spec(m) is None]
    if missing:
        raise DescribeUnavailableError("missing " + ", ".join(missing))
    return SmolVlmCaptioner(model_name(model))


def require_available() -> None:
    """Raise `DescribeUnavailableError` unless the captioner can be made. Surfaces call it before queueing."""
    default_captioner()


_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock_for(asset_id: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(asset_id, threading.Lock())


def load(media: MediaStore, asset_id: str) -> dict[str, Any] | None:
    """The stored document, or None if there is none or the file has changed since."""
    asset = assets.get_asset(media, asset_id)
    payload = media.load_cache(asset.path, CACHE_NAME)
    ok = isinstance(payload, dict) and payload.get("version") == VERSION and payload.get("asset") == asset.id
    return payload if ok else None


def _summary(document: dict[str, Any], made: bool) -> dict[str, Any]:
    rows = document["descriptions"]
    return {
        **{k: v for k, v in document.items() if k != "descriptions"},
        "descriptions": len(rows),
        "scene_frames": sum(1 for r in rows if r["source_scene"]),
        "made": made,
    }


def descriptions(
    media: MediaStore,
    asset_id: str,
    start: float | None = None,
    end: float | None = None,
    *,
    limit: int | None = None,
) -> dict[str, Any]:
    """One page of the stored descriptions with `start <= time < end`: `{asset, model, duration, total_in_range,
    count, items: [{time, text, source_scene}], next_start}`. `next_start` is the time to pass as `start` for the
    next page (null on the last). Raises `DescribeNotFoundError` without stored descriptions."""
    size = DEFAULT_PAGE if limit is None else limit
    if isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= MAX_PAGE:
        raise DescribeArgumentError(f"limit must be a whole number from 1 to {MAX_PAGE}")
    lo, hi = 0.0 if start is None else start, float("inf") if end is None else end
    if not lo >= 0 or not hi > lo:  # also rejects NaN
        raise DescribeArgumentError("start must be 0 or more and end after start")
    document = load(media, asset_id)
    if document is None:
        raise DescribeNotFoundError(f"asset {asset_id} has no descriptions yet: {NOT_FOUND_HINT}")
    rows = [r for r in document["descriptions"] if lo <= r["time"] < hi]
    return {
        "asset": document["asset"],
        "model": document["model"],
        "duration": document["duration"],
        "total_in_range": len(rows),
        "count": len(rows[:size]),
        "items": rows[:size],
        "next_start": rows[size]["time"] if len(rows) > size else None,
    }


def describe(
    media: MediaStore,
    asset_id: str,
    *,
    interval: float = DEFAULT_INTERVAL,
    max_frames: int = DEFAULT_MAX_FRAMES,
    model: str | None = None,
    force: bool = False,
    captioner: Captioner | None = None,
    on_progress: ProgressFn | None = None,
    cancel: CancelToken | None = None,
) -> dict[str, Any]:
    """Describe the asset's sampled frames and store the result (see the module docstring), unless a current document
    made with the same model, `interval`, `max_frames` and scene availability exists (`force` redoes it). Returns the
    document without its descriptions plus `descriptions` (their count), `scene_frames` and `made`. An audio-only asset
    gives `{asset, skipped: "audio-only asset", made: False}`.

    Raises `DescribeArgumentError` (interval under `MIN_INTERVAL`, a cap outside 1..`MAX_FRAMES_LIMIT`),
    `DescribeUnavailableError` (nothing is decoded first), `DescribeModelMissingError`, `ExtractError` if a frame
    cannot be cut, `AssetNotFoundError` / `SourceNotFoundError` and `JobCancelledError` through `cancel` (between
    frames; a caption in progress finishes first)."""
    if isinstance(interval, bool) or not isinstance(interval, int | float) or not interval >= MIN_INTERVAL:
        raise DescribeArgumentError(f"interval must be at least {MIN_INTERVAL:g} seconds")
    if isinstance(max_frames, bool) or not isinstance(max_frames, int) or not 1 <= max_frames <= MAX_FRAMES_LIMIT:
        raise DescribeArgumentError(f"max_frames must be a whole number from 1 to {MAX_FRAMES_LIMIT}")
    asset = assets.get_asset(media, asset_id)
    if not asset.has_video:
        return {"asset": asset.id, "skipped": AUDIO_ONLY, "made": False}
    captioner = captioner if captioner is not None else default_captioner(model)
    with _lock_for(asset.id):  # a second job for the same asset waits, then finds the document current
        scene_document = scenes.load(media, asset.id)
        scenes_used = scene_document is not None
        current = None if force else load(media, asset.id)
        if (
            current is not None
            and current["model"] == captioner.name
            and current["interval"] == interval
            and current["max_frames"] == max_frames
            and current["scenes_used"] == scenes_used
        ):
            return _summary(current, False)
        plan = ocr.schedule(
            asset.duration,
            [s["time"] for s in scene_document["scenes"]] if scene_document else [],
            interval,
            max_frames=max_frames,
        )
        total = len(plan.frames)
        rows: list[dict[str, Any]] = []
        with tempfile.TemporaryDirectory(prefix="describe-") as tmp:
            path = os.path.join(tmp, "frame.jpg")
            for done, (time, is_scene) in enumerate(plan.frames):
                if cancel is not None:
                    cancel.raise_if_cancelled()
                if on_progress is not None:
                    on_progress(done, total)
                try:
                    frame = frames.extract_frame(media, asset.id, time, width=FRAME_WIDTH, cancel=cancel)
                except (ExtractError, frames.FrameError):  # one undecodable frame does not sink the run
                    continue
                with open(path, "wb") as f:
                    f.write(frame.data)
                text = " ".join(captioner.caption(path).split())[:MAX_CAPTION_CHARS]
                rows.append({"time": frame.time, "text": text, "source_scene": is_scene})
        if total and not rows:
            raise ExtractError("no frame could be cut from the asset")
        document = {
            "version": VERSION,
            "asset": asset.id,
            "model": captioner.name,
            "duration": asset.duration,
            "interval": interval,
            "max_frames": max_frames,
            "scenes_used": scenes_used,
            "capped": plan.capped,
            "frames_before_cap": plan.before_cap,
            "descriptions": rows,
        }
        media.save_cache(asset.path, CACHE_NAME, document)
        if on_progress is not None:
            on_progress(total, total)
        return _summary(document, True)
