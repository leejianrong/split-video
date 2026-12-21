"""One export operation with four modes (SPL-117, SPL-161): each segment, the whole timeline, the accepted highlights as
shorts, a list of clips of one recording as shorts.

Exporting is a batch on the render queue (`render_queue.py`): one `render` job per output file, tagged with a
shared batch id, so concurrency is bounded, each file has a state and progress, cancel is real and one file that
fails (a missing source, an ffmpeg error, an output that exists) never stops the others. `submit_export` returns the
render queue's batch status (`{batch_id, concurrency, total, counts, finished, jobs}`) plus `mode`; poll and cancel
with `render_queue.batch_status` / `cancel_renders`, which every surface already has.

Modes
-----
`segments` (a recording): each included segment of the video's main track as its own file in `<video>_split/`, named
by its export name, else its label made safe for a filename (`Song 2.mp4`), else the numbered default.
Without render options a file is a stream copy (`precise` re-encodes for frame accuracy). With `manifest`, a `manifest.json` (source, parameters, one
entry per file) is written beside them when the export is queued. With a preset, size, fit or captions each segment is rendered as a one-clip timeline (its clip's crop,
gain and colour kept) to `.mp4`. When the recording's timeline has a canvas (`Project.canvas`) and no size or preset
is given, the canvas's preset is used, so the segments are rendered at the canvas (SPL-136); preset `original`
opts out and keeps the stream copy.

`timeline` (a timeline project, or a recording's own timeline): the whole timeline as one `<name>.mp4`, named after
the project (a recording's name without its extension). Rendered; every clip plays, whatever `included` says. It uses the
project's canvas when no size or preset is given; preset `original` renders at the first clip's size instead.

`highlights` (a list of timeline names): each named timeline as a vertical short, `<name>.mp4`, default preset
`vertical-1080` with `fit` crop, and the `shorts` captions when a clip's asset has a transcript.

`clips` (a recording and a list of `{start, end, title?}`; the `clips` of `find_clips` work as returned): each span of
`video` as a vertical short in `<video>_shorts/` (or `output_dir`), with the highlights' defaults (preset
`vertical-1080`, `shorts` captions when there is a transcript). No timeline is stored: each short is a timeline made
for the render. When the recording has a camera tile (`camera`: a region `{x,y,w,h}` or a hint `{corner, width}`, or `"none"` to skip this and centre crop without a warning; else
`reframe.find_overlay_region` looks for one, SPL-189) each short is the stacked layout (`reframe.stack_layout`: the
screen above, the camera below, fit `letterbox`); without a camera it is a centre crop (fit `crop`) and the result
carries the warning `export.camera_not_found`, because a centre crop of a screen recording can be unreadable. The
result of every mode has `layout` (`stacked`, `crop` or null), `camera` (the region used, or null) and `warnings`. A file is named after its content: the clip's `title`, else the first words
of its `text` / `excerpt`, else `clip-N`, made safe for a filename (lower case, ASCII letters, digits and hyphens, at
most `MAX_NAME_CHARS` characters); two clips that would get the same name get `-2`, `-3`, so one call never overwrites
itself. One call queues all clips (at most `MAX_BATCH`); each is a render job with its own progress.

What "accepted" means
---------------------
The project data has no accepted flag. `suggest_highlights` returns candidates and an edit plan turns one into a
timeline; a highlight is accepted when the caller names that timeline in `timelines`. The caller (the highlights panel,
an agent) owns the list, so unreviewed suggestions are never exported, and nothing new is stored in a project file.
"""

from __future__ import annotations

import math
import posixpath
import re
import unicodedata
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from split_video import assets, captions, project, reframe, timeline_ops, timeline_service, transcribe
from split_video.errors import ProjectError
from split_video.ffmpeg import ExtractError, FfmpegNotFoundError, extract_segment
from split_video.frames import FrameError
from split_video.identity import LOCAL_PRINCIPAL, Principal
from split_video.job_work import RENDER_STEPS, render_work
from split_video.jobs import RENDER, JobCancelledError, JobContext, JobQueue
from split_video.media_store import MediaError, MediaStore
from split_video.naming import build_manifest, manifest_text
from split_video.presets import resolve_export
from split_video.render_queue import MAX_BATCH, _info_of, batch_status
from split_video.segments import Segment
from split_video.split_model import main_track_index
from split_video.store import ProjectStore
from split_video.timeline import Clip, OutputExistsError, Project, Redaction, TimelineError, Track

MODES = ("segments", "timeline", "highlights", "clips")
MAX_NAME_CHARS = 60
NAME_WORDS = 6
ORIGINAL = "original"  # preset value: no canvas, the recording's own shape (segments stay a stream copy)
SHORT_PRESET = "vertical-1080"
SHORT_FIT = "crop"
STACKED_FIT = "letterbox"  # the stacked layout sizes each part itself; a cover fit would stretch it over the canvas
SHORT_CAPTIONS = "shorts"
VIDEO_EXTENSIONS = (".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".mpg", ".mpeg", ".ts")


class ExportError(TimelineError):
    """The export request itself is unusable (unknown mode, missing argument, nothing to export)."""

    error_code = "export.invalid"


@dataclass(frozen=True)
class RenderOptions:
    """The render options of an export, as a render request has them."""

    width: int | None = None
    height: int | None = None
    preset: str | None = None
    fit: str | None = None
    captions: str | bool | None = None
    caption_range: Any = None
    caption_font_size: float | None = None
    caption_highlight_color: str | None = None
    caption_position: str | None = None
    caption_tracks: list[int] | None = None

    @property
    def any_set(self) -> bool:
        return any(v is not None for v in (self.width, self.height, self.preset, self.fit, self.captions))

    def caption_request(self, captions_value: str | bool | None) -> captions.CaptionRequest | None:
        return captions.request(
            captions_value,
            self.caption_range,
            self.caption_font_size,
            self.caption_highlight_color,
            self.caption_position,
            self.caption_tracks,
        )


@dataclass
class _Item:
    """One output file: its label, and either the work that writes it or the reason it cannot be written."""

    label: str
    work: Callable[[JobContext], Any] | None = None
    error: Exception | None = None


def _plain_filename(name: str) -> str:
    if not name or "/" in name or "\\" in name or name.startswith("."):
        raise ExportError("output must be a plain filename")
    if not name.lower().endswith(".mp4"):
        raise ExportError("output must end in .mp4")
    return name


def _directory(media: MediaStore, output_dir: str | None, default: str) -> str:
    """The media id of the folder the files go in: `output_dir` (a folder in the root) or `default`."""
    if output_dir is None:
        return default
    return media.resolve(output_dir) if output_dir else ""


def _stem(name: str) -> str:
    stem, ext = posixpath.splitext(posixpath.basename(name))
    return stem if ext.lower() in VIDEO_EXTENSIONS else posixpath.basename(name)


_UNSAFE_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


def _label_names(chosen: list[Any]) -> list[str | None]:
    """The custom name of each chosen segment: its `export_name`, else its label made safe for a filename (so a
    "Song 2" segment is written as `Song 2.mp4`), else None (the numbered default). Two segments with the same label
    stay distinct (`Song`, `Song (2)`), so a repeated label never fails the whole export."""
    names: list[str | None] = []
    taken: set[str] = {s.export_name for s in chosen if s.export_name}
    for seg in chosen:
        if seg.export_name:
            names.append(seg.export_name)
            continue
        base = _UNSAFE_NAME.sub(" - ", seg.label or "").strip(" .-")
        base = re.sub(r"\s+", " ", re.sub(r"( - )+", " - ", base)).strip(" .-")
        if not base:
            names.append(None)
            continue
        name, n = base, 1
        while name.lower() in {t.lower() for t in taken}:
            n += 1
            name = f"{base} ({n})"
        taken.add(name)
        names.append(name)
    return names


def _single_clip(clip: Clip, canvas: str | None = None, redactions: tuple[Redaction, ...] = ()) -> Project:
    """A timeline of just `clip` (crop, gain and colour kept), for rendering one segment on its own, with the
    project's `canvas` so the render follows it when no preset is given, and its redactions (they are anchored to the
    recording, so they hide the same content in the single clip)."""
    plain = replace(clip, start=0.0, transition="cut", transition_duration=0.0)
    return Project(
        tracks=(Track(id="main", kind="video", clips=(plain,), magnetic=True),), canvas=canvas, redactions=redactions
    )


def _render_item(
    label: str,
    timeline: Project,
    media: MediaStore,
    out_id: str,
    filename: str,
    options: RenderOptions,
    caption_value: str | bool | None,
    overwrite: bool,
    claimed: set[str],
    sources: set[str],
) -> _Item:
    """A rendered output, checked as `plan_render` checks one: it must not exist, clash with another output of
    the batch or be one of the project's own sources, and the timeline needs clips and valid caption tracks."""
    try:
        if out_id in claimed:
            raise ExportError(f"{label} is already the output of another file in this export")
        if out_id in sources:
            raise OutputExistsError(f"{label} is a source file of this project: it would be overwritten")
        if media.exists(out_id) and not overwrite:
            raise OutputExistsError(f"{label} already exists")
        if not any(t.clips for t in timeline.tracks):
            raise TimelineError("the timeline has no clips to render")
        request = options.caption_request(caption_value)
        if request is not None:
            captions.caption_tracks(timeline, request)
        claimed.add(out_id)
        work = render_work(
            timeline, media, out_id, filename, options.width, options.height, options.preset, options.fit, label,
            request,
        )  # fmt: skip
        return _Item(label, work)
    except (TimelineError, ValueError) as exc:
        return _Item(label, error=exc)


def _has_transcript(media: MediaStore, timeline: Project) -> bool:
    """Whether any media clip's asset has a stored transcript (a clip whose asset is gone has none; its render fails
    with the real reason)."""
    for track in timeline.tracks:
        for clip in track.clips:
            if clip.kind != "media" or not clip.asset:
                continue
            try:
                if transcribe.load(media, clip.asset) is not None:
                    return True
            except (TimelineError, ValueError):
                continue
    return False


def _segments_items(
    store: ProjectStore,
    media: MediaStore,
    video: str,
    only: list[int] | None,
    output_dir: str | None,
    overwrite: bool,
    precise: bool,
    output_format: str | None,
    options: RenderOptions,
    original: bool,
    manifest: bool,
) -> list[_Item]:
    segments = project.current_segments(store, media, video)
    project.select_for_export(segments, only)  # validates `only`
    numbers = sorted(set(only)) if only is not None else [n + 1 for n, s in enumerate(segments) if s.included]
    if not numbers:
        raise ProjectError("segments list must not be empty: no segment is included (pass `only` to name some)")
    chosen = [segments[n - 1] for n in numbers]
    timeline = project.video_timeline(store, media, video)
    canvas = None if original else timeline.canvas
    rendering = options.any_set or canvas is not None
    # The same planning as the split export: names, order and validation. Conflicts are per file below.
    plan = project.plan_export(
        media,
        video,
        [(s.start, s.end, name) for s, name in zip(chosen, _label_names(chosen))],
        output_format="mp4" if rendering else output_format,
        overwrite=True,
    )
    folder = _directory(media, output_dir, plan.output_dir)
    if manifest:
        data = build_manifest(
            media.name(video),
            [Segment(index=i + 1, start=a, end=b) for i, (a, b) in enumerate(plan.segments)],
            plan.filenames,
            {"precise": precise},
            datetime.now(UTC),
        )
        media.write_bytes(media.join(folder, "manifest.json"), manifest_text(data).encode())
    index = main_track_index(timeline)
    clips = [c for c in timeline.tracks[index].clips if c.kind == "media"] if index is not None else []
    items: list[_Item] = []
    claimed: set[str] = set()
    for number, seg, filename in zip(numbers, chosen, plan.filenames):
        out_id = media.join(folder, filename)
        if rendering:
            clip = clips[number - 1]
            items.append(
                _render_item(
                    filename, _single_clip(clip, canvas, timeline.redactions), media, out_id, filename, options, options.captions, overwrite,
                    claimed, {video},
                )
            )  # fmt: skip
            continue
        if out_id in claimed:
            items.append(_Item(filename, error=ExportError(f"{filename} is already the output of another file")))
            continue
        if media.exists(out_id) and not overwrite:
            items.append(_Item(filename, error=OutputExistsError(f"{filename} already exists")))
            continue
        claimed.add(out_id)
        items.append(_Item(filename, _copy_work(media, video, out_id, seg.start, seg.end, precise, output_format)))
    return items


def _copy_work(
    media: MediaStore, video: str, out_id: str, start: float, end: float, precise: bool, output_format: str | None
) -> Callable[[JobContext], dict[str, Any]]:
    def work(ctx: JobContext) -> dict[str, Any]:
        try:
            with media.local_path(video) as source, media.write_local(out_id) as out_path:
                extract_segment(source, start, end, out_path, precise, output_format, cancel=ctx)
        except JobCancelledError:
            media.delete(out_id)
            raise
        except Exception:
            media.delete(out_id)
            raise
        ctx.progress(RENDER_STEPS, RENDER_STEPS)
        return {"name": media.name(out_id), "output": media.name(out_id), "duration": round(end - start, 3)}

    return work


def _timeline_items(
    store: ProjectStore,
    media: MediaStore,
    video: str | None,
    name: str | None,
    output: str | None,
    output_dir: str | None,
    overwrite: bool,
    options: RenderOptions,
    original: bool,
) -> list[_Item]:
    if (video is None) == (name is None):
        raise ExportError("mode timeline needs exactly one of video (a recording's own timeline) and project (a name)")
    if video is not None:
        timeline = project.video_timeline(store, media, video)
        project_name = _stem(media.name(video))
        default_dir = posixpath.dirname(video)
    else:
        assert name is not None
        timeline = timeline_service.load_existing(store, name, media)
        project_name = _stem(name)
        default_dir = ""
    if original:
        timeline = replace(timeline, canvas=None)
    filename = _plain_filename(output) if output else f"{project_name}.mp4"
    out_id = media.join(_directory(media, output_dir, default_dir), filename)
    sources = {c.source for t in timeline.tracks for c in t.clips if c.kind == "media"}
    return [
        _render_item(filename, timeline, media, out_id, filename, options, options.captions, overwrite, set(), sources)
    ]


def _highlight_items(
    store: ProjectStore,
    media: MediaStore,
    names: list[str],
    output_dir: str | None,
    overwrite: bool,
    options: RenderOptions,
) -> list[_Item]:
    if not isinstance(names, list | tuple) or not names or not all(isinstance(n, str) and n for n in names):
        raise ExportError(
            "mode highlights needs timelines: the names of the accepted highlights' timelines "
            "(a highlight is accepted when you list its timeline; unreviewed suggestions are not exported)"
        )
    shorts = replace(
        options,
        preset=options.preset if options.preset is not None else SHORT_PRESET,
        fit=options.fit if options.fit is not None else SHORT_FIT,
    )
    folder = _directory(media, output_dir, "")
    items: list[_Item] = []
    claimed: set[str] = set()
    for name in names:
        label = f"{_stem(name)}.mp4"
        try:
            timeline = timeline_service.load_existing(store, name, media)
        except (TimelineError, ValueError) as exc:
            items.append(_Item(label, error=exc))
            continue
        if options.captions is None:
            caption_value: str | bool | None = SHORT_CAPTIONS if _has_transcript(media, timeline) else None
        else:
            caption_value = None if options.captions == "off" else options.captions
        sources = {c.source for t in timeline.tracks for c in t.clips if c.kind == "media"}
        items.append(
            _render_item(
                label, timeline, media, media.join(folder, label), label, shorts, caption_value, overwrite, claimed,
                sources,
            )
        )  # fmt: skip
    return items


def slug(text: str) -> str:
    """`text` as a filename stem: ASCII letters and digits in lower case joined by single hyphens, at most
    `MAX_NAME_CHARS` characters, cut at a hyphen. Empty when nothing usable is left."""
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    plain = re.sub(r"[^a-z0-9]+", "-", plain.lower().replace("'", "")).strip("-")
    if len(plain) > MAX_NAME_CHARS:
        plain = plain[:MAX_NAME_CHARS]
        if "-" in plain:
            plain = plain[: plain.rfind("-")]
    return plain.strip("-")


def clip_names(specs: list[dict[str, Any]]) -> list[str]:
    """One unique, filesystem-safe filename (`.mp4`) per clip: its title, else the first words of its text or excerpt,
    else `clip-N` (N the clip's number in the list). A repeated name gets `-2`, `-3`, ... (compared without case)."""
    names: list[str] = []
    taken: set[str] = set()
    for number, spec in enumerate(specs, 1):
        title = spec.get("title")
        text = next((spec[k] for k in ("text", "excerpt") if isinstance(spec.get(k), str) and spec[k].strip()), "")
        base = (
            slug(title if isinstance(title, str) else "")
            or slug(" ".join(text.split()[:NAME_WORDS]))
            or f"clip-{number}"
        )
        name, n = base, 1
        while name in taken:
            n += 1
            name = f"{base}-{n}"
        taken.add(name)
        names.append(f"{name}.mp4")
    return names


def _number(spec: dict[str, Any], key: str, number: int) -> float:
    value = spec.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ExportError(f"clip {number}: {key} must be a number of seconds")
    return float(value)


_CAMERA_REGION = ("x", "y", "w", "h")
_CAMERA_HINT = ("corner", "width")
NO_CAMERA = "none"  # camera value: skip the detection and the stacked layout


def _camera_regions(
    media: MediaStore, asset_id: str, camera: dict[str, Any] | str | None
) -> tuple[dict[str, float] | None, dict[str, float] | None, list[dict[str, Any]]]:
    """`(screen, camera_box, warnings)` for the stacked layout: the camera box from the explicit `camera` region, else
    from `find_overlay_region` (with `camera` as its hint `{corner, width}`). `(None, None, [warning])` when there is none."""
    if camera == NO_CAMERA:
        return None, None, []  # asked for: no detection, no warning, centre crop
    if isinstance(camera, str):
        raise ExportError(f'camera as text can only be "{NO_CAMERA}" (centre crop, no detection)')
    camera = camera or {}
    unknown = set(camera) - set(_CAMERA_REGION) - set(_CAMERA_HINT)
    if unknown or (set(camera) & set(_CAMERA_REGION) and set(camera) & set(_CAMERA_HINT)):
        raise ExportError("camera is a region {x, y, w, h} or a hint {corner, width} (either key may be left out)")
    if set(camera) & set(_CAMERA_REGION):
        if set(_CAMERA_REGION) - set(camera):
            raise ExportError(
                'camera region needs x, y, w and h, fractions of the frame (0 to 1), not pixels, e.g. {"x": 0.7, "y": 0.6, "w": 0.3, "h": 0.4}'
            )
        try:
            box = timeline_ops.check_crop(*(camera[k] for k in _CAMERA_REGION))
        except timeline_ops.RuleViolation as exc:
            raise ExportError(f"camera: {exc}") from None
        return reframe.screen_region_for(box), box, []
    reframe.check_hint(camera.get("corner"), camera.get("width"))
    try:
        found = reframe.find_overlay_region(
            media, asset_id, hint_corner=camera.get("corner"), hint_width=camera.get("width")
        )
    except (TimelineError, MediaError, ExtractError, FfmpegNotFoundError, FrameError) as exc:
        reason = f"looking for it failed: {exc}"
    else:
        if found["found"]:
            return found["screen_region"], found["overlay"], []
        reason = "none was found in the recording"
    return None, None, [
        {
            "code": "export.camera_not_found",
            "message": f"No camera tile ({reason}), so the shorts are a centre crop of the recording: on a screen "
            "recording that can cut the screen off and be unreadable.",
            "fix": "Look at a frame (get_frame), then pass camera as the tile's region {x, y, w, h} or a hint "
            "{corner, width}; find_overlay_region shows what is detected.",
        }
    ]  # fmt: skip


def _stacked_short(one: Clip, layout: dict[str, Any], redactions: tuple[Redaction, ...]) -> Project:
    """The short as a 9:16 timeline: the screen on the main track, the camera (muted) on a track above it."""

    def part(clip: Clip, spec: dict[str, Any], **extra: Any) -> Clip:
        crop = spec["crop"]
        return replace(
            clip, crop_x=crop["x"], crop_y=crop["y"], crop_w=crop["w"], crop_h=crop["h"],
            x=spec["x"], y=spec["y"], scale=spec["scale"], **extra,
        )  # fmt: skip

    return Project(
        tracks=(
            Track(id="main", kind="video", clips=(part(one, layout["top"]),), magnetic=True),
            Track(
                id="camera", kind="video", clips=(part(one, layout["bottom"], id="camera", muted=True),), magnetic=False
            ),
        ),
        canvas=layout["canvas"]["ratio"],
        redactions=redactions,
    )


def clips_layout(
    media: MediaStore, asset_id: str, camera: dict[str, Any] | str | None, name: str = "the recording"
) -> tuple[dict[str, Any] | None, dict[str, float] | None, list[dict[str, Any]]]:
    """`(stack layout or None, camera box or None, warnings)` that mode `clips` would use for the asset: the stacked
    9:16 layout when a camera tile is given or found, else None (a centre crop) with the `export.camera_not_found`
    warning. Reads one frame at most; writes nothing."""
    screen, cam_box, warnings = _camera_regions(media, asset_id, camera)
    if screen is None or cam_box is None:
        return None, cam_box, warnings
    found = assets.get_asset(media, asset_id)
    if not found.width or not found.height:
        raise ExportError(f"{name} has no known picture size to lay out a camera on")
    return reframe.stack_layout(found.width, found.height, screen, cam_box), cam_box, warnings


def _clip_items(
    store: ProjectStore,
    media: MediaStore,
    video: str,
    specs: Any,
    output_dir: str | None,
    overwrite: bool,
    options: RenderOptions,
    camera: dict[str, Any] | str | None = None,
) -> tuple[list[_Item], dict[str, Any]]:
    if not isinstance(specs, list | tuple) or not specs or not all(isinstance(c, dict) for c in specs):
        raise ExportError(
            "mode clips needs clips: a list of {start, end, title?} spans of the video "
            "(the `clips` of find_clips work as they are)"
        )
    specs = list(specs)
    if len(specs) > MAX_BATCH:
        raise ExportError(f"at most {MAX_BATCH} clips per export, got {len(specs)}")
    timeline = project.video_timeline(store, media, video)
    template = next((c for t in timeline.tracks for c in t.clips if c.kind == "media" and c.asset), None)
    if template is None:
        raise ExportError(f"{media.name(video)} has no media clip to cut shorts from")
    limit = timeline_service.source_duration(media, template.source)
    layout, cam_box, warnings = clips_layout(media, template.asset, camera, media.name(video))
    shorts = replace(
        options,
        preset=options.preset if options.preset is not None else SHORT_PRESET,
        fit=options.fit if options.fit is not None else (SHORT_FIT if layout is None else STACKED_FIT),
    )
    folder = _directory(media, output_dir, media.join(posixpath.dirname(video), f"{_stem(video)}_shorts"))
    if options.captions is None:
        caption_value: str | bool | None = SHORT_CAPTIONS if _has_transcript(media, timeline) else None
    else:
        caption_value = None if options.captions == "off" else options.captions
    names = clip_names(specs)
    claimed: set[str] = set()
    items: list[_Item] = []
    for number, (spec, filename) in enumerate(zip(specs, names), 1):
        try:
            a, b = _number(spec, "start", number), _number(spec, "end", number)
            if a < 0 or b <= a or (limit is not None and b > limit + 1e-6):
                raise ExportError(
                    f"clip {number}: start and end must satisfy 0 <= start < end"
                    + (f" <= {limit:g} (the video's duration)" if limit is not None else "")
                )
        except ExportError as exc:
            items.append(_Item(filename, error=exc))
            continue
        one = replace(
            template,
            id="short",
            in_point=a,
            out_point=b,
            start=0.0,
            transition="cut",
            transition_duration=0.0,
            gain=1.0,
            muted=False,
            crop_x=0.0,
            crop_y=0.0,
            crop_w=1.0,
            crop_h=1.0,
        )
        short = (
            _single_clip(one, redactions=timeline.redactions)
            if layout is None
            else _stacked_short(one, layout, timeline.redactions)
        )
        items.append(
            _render_item(
                filename, short, media, media.join(folder, filename), filename, shorts, caption_value,
                overwrite, claimed, {video, template.source},
            )
        )  # fmt: skip
    report = {"layout": "crop" if layout is None else "stacked", "camera": cam_box, "warnings": warnings}
    return items, report


def submit_export(
    jobs: JobQueue,
    store: ProjectStore,
    media: MediaStore,
    mode: str,
    *,
    video: str | None = None,
    project_name: str | None = None,
    timelines: list[str] | None = None,
    clips: list[dict[str, Any]] | None = None,
    camera: dict[str, Any] | str | None = None,
    only: list[int] | None = None,
    output: str | None = None,
    output_dir: str | None = None,
    overwrite: bool = False,
    precise: bool = False,
    output_format: str | None = None,
    manifest: bool = False,
    options: RenderOptions | None = None,
    principal: Principal | None = None,
) -> dict[str, Any]:
    """Queue the export and return the batch's status (`render_queue.batch_status` plus `mode`), one job per file in
    output order. `video` is the recording's media id (already resolved); `project_name` a timeline's name;
    `timelines` the accepted highlights' timeline names; `clips` (mode clips) the `{start, end, title?}` spans of `video`, `camera` (mode clips) the camera tile's region
    `{x, y, w, h}` or hint `{corner, width}` (default: detect it), or `"none"` (centre crop, no detection, no warning). The status also has `layout`, `camera` and `warnings`. A file that cannot be written (it exists, an unknown
    timeline, bad caption tracks) is already `failed` with `{code, message, fix}`; the others carry on. Raises
    `ExportError` (code `export.invalid`) or the usual `TimelineError`/`ProjectError`/`PresetError`/`CaptionError`
    when the request itself is wrong, before anything is queued."""
    options = options or RenderOptions()
    report: dict[str, Any] = {"layout": None, "camera": None, "warnings": []}
    if camera is not None and mode != "clips":
        raise ExportError("camera applies to mode clips only")
    if mode not in MODES:
        raise ExportError(f"unknown export mode {mode!r}; valid modes: {', '.join(MODES)}")
    original = options.preset == ORIGINAL and mode not in ("highlights", "clips")
    if original:
        options = replace(options, preset=None)
    # Options shared by every file are checked once, before anything is queued.
    resolve_export(
        options.preset if options.preset is not None or mode not in ("highlights", "clips") else SHORT_PRESET,
        options.width,
        options.height,
        options.fit,
    )
    options.caption_request(None if options.captions in ("off", False) else options.captions)
    if mode == "segments":
        if video is None:
            raise ExportError("mode segments needs video (the recording whose segments are written)")
        items = _segments_items(
            store, media, video, only, output_dir, overwrite, precise, output_format, options, original, manifest
        )
    elif mode == "timeline":
        items = _timeline_items(store, media, video, project_name, output, output_dir, overwrite, options, original)
    elif mode == "clips":
        if video is None:
            raise ExportError("mode clips needs video (the recording the clips are cut from)")
        items, report = _clip_items(store, media, video, clips, output_dir, overwrite, options, camera)
    else:
        items = _highlight_items(store, media, list(timelines or []), output_dir, overwrite, options)
    if len(items) > MAX_BATCH:
        raise ExportError(f"at most {MAX_BATCH} files per export, got {len(items)}")
    batch_id = uuid.uuid4().hex
    owner = None if principal is None else principal.id
    for item in items:
        if item.work is None:
            exc = item.error or RuntimeError("export item failed")
            jobs.record_failed(
                RENDER,
                error=str(exc) or type(exc).__name__,
                error_code=getattr(exc, "error_code", None) or type(exc).__name__,
                error_info=_info_of(exc),
                label=item.label,
                total=RENDER_STEPS,
                owner=owner,
                group=batch_id,
            )
        else:
            jobs.submit(RENDER, item.work, label=item.label, total=RENDER_STEPS, owner=owner, group=batch_id)
    status = batch_status(jobs, batch_id, LOCAL_PRINCIPAL if principal is None else principal)
    return {**status, "mode": mode, **report}
