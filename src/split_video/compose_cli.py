"""`split-video compose ...`: build and render multi-clip timeline projects
from the command line. Thin callers of `split_video.timeline_service`, which
the editor's compose page and the MCP server use too.

A project is a named `<name>.split-video-timeline.json` file in `--root`
(default: the current directory); clip sources are paths under that root.
Clips are numbered from 1 in track order, as in the editor. Every command
takes `--json`.

Clips reference media by asset id (`a_` + 16 hex digits, the content-derived ids
listed by `compose assets` and shown by `compose show`), so a renamed or moved
file is found again. `add-clip` takes a path or `--asset ID`. Opening a project
made before asset ids existed links its clips automatically; the first edit (or
`compose migrate`) rewrites the project file in the current format.
"""

from __future__ import annotations

import json
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from split_video import (
    assets,
    chapters,
    cli_errors,
    export_modes,
    frames,
    preview,
    preview_range,
    render_queue,
    timeline_service,
)
from split_video import captions as captions_module
from split_video import chapter_cards as chapter_cards_module
from split_video import project as split_project
from split_video.captions import CaptionError
from split_video.errors import ProjectError
from split_video.ffmpeg import ExtractError, FfmpegNotFoundError, ProbeError
from split_video.history import Step
from split_video.jobs import (
    MAX_RENDER_CONCURRENCY,
    RENDER,
    InProcessJobQueue,
    check_render_concurrency,
    render_concurrency_from_env,
)
from split_video.local_media_store import LocalMediaStore
from split_video.local_store import LocalProjectStore
from split_video.media_store import MediaOutsideRootError, MediaStore
from split_video.render import parse_size
from split_video.store import HistoryKind, ProjectStore
from split_video.timefmt import format_timestamp, parse_time
from split_video.timeline import Project, SourceNotFoundError, TimelineError

console = Console()
error_console = Console(stderr=True)

compose_app = typer.Typer(help="Build and render multi-clip timeline projects.", no_args_is_help=True)

_Root = typer.Option(
    Path("."), "--root", exists=True, file_okay=False, help="Directory holding the videos and project files."
)
_Json = typer.Option(False, "--json", help="Print machine-readable JSON instead of a table.")
_Name = typer.Argument(..., help="Project name (no extension).")
_Clip = typer.Argument(..., min=1, help="Clip number on its track, from 1.")
_Track = typer.Option(None, "--track", min=1, help="Track number (see `show`); default: the main video track.")

_BaseRevision = typer.Option(
    None,
    "--base-revision",
    min=0,
    help="The project revision (shown by `show`) this change is based on. If the project has changed "
    "since, nothing is written and the command exits with code 3. Omit to edit the latest version.",
)

_EXPECTED_ERRORS = (TimelineError, FfmpegNotFoundError, ProbeError, ExtractError, frames.FrameError)

CONFLICT_EXIT_CODE = 3


def _fail(exc: Exception, as_json: bool = False) -> typer.Exit:
    """Report `exc` (the error catalogue's `Error:` / `Fix:` lines, plus the JSON payload with `--json`) and return
    the exit to raise; a revision conflict exits with code 3."""
    return cli_errors.fail(exc, as_json)


def _time(text: str) -> float:
    try:
        return parse_time(text)
    except ValueError as exc:
        raise cli_errors.fail(exc, exit_code=2) from None


def _show(
    store: ProjectStore,
    media: MediaStore,
    name: str,
    project: Project,
    as_json: bool,
    kind: HistoryKind = "timeline",
    **extra: Any,
) -> None:
    info = timeline_service.describe(media, name, project, history=store.history_state(kind, name))
    if as_json:
        typer.echo(json.dumps({**extra, **info}, indent=2))
        return
    total = max(project.duration, 1.0)
    table = Table(title=f"{name} — {format_timestamp(project.duration, total)} — revision {project.revision}")
    for col in ("Track", "#", "Source", "Asset", "In", "Out", "Start", "Length", "Details"):
        # An asset id is useless cut short, so that column never wraps or shrinks.
        table.add_column(
            col,
            justify="right" if col == "#" else "left",
            **({"min_width": 18, "no_wrap": True} if col == "Asset" else {}),
        )
    for track in info["tracks"]:
        for c in track["clips"]:
            details = []
            if c["transition"] != "cut":
                details.append(f"crossfade {c['transition_duration']:g}s")
            if c["muted"]:
                details.append("muted")
            elif c["gain"] != 1.0:
                details.append(f"gain {c['gain']:g}")
            if c["opacity"] != 1.0:
                details.append(f"opacity {c['opacity']:g}")
            if c["crop"]:
                box = c["crop"]
                details.append(f"crop x{box['x']:.3g} y{box['y']:.3g} w{box['w']:.3g} h{box['h']:.3g}")
            table.add_row(
                f"{track['index']} {track['kind']}",
                str(c["index"]),
                f"“{c['text']}”" if c["kind"] == "text" else c["source"],
                c["asset"] or ("" if c["kind"] == "text" else "(unlinked)"),
                format_timestamp(c["in_point"], total),
                format_timestamp(c["out_point"], total),
                format_timestamp(c["start"], total),
                format_timestamp(c["duration"], total),
                ", ".join(details),
            )
    console.print(table)


def _clip_id(
    store: ProjectStore, name: str, clip: int, track: int | None = None, base_revision: int | None = None
) -> str:
    """The id of clip number `clip`, numbered in the version of the project at `base_revision` (which
    must still be the current one, else `RevisionConflictError`: the number would mean another clip)."""
    loaded = timeline_service.load_existing(store, name, base_revision=base_revision)
    return timeline_service.clip_id_at(loaded, clip, track)


def _track_id(store: ProjectStore, name: str, track: int | None, base_revision: int | None = None) -> str:
    return timeline_service.track_at(timeline_service.load_existing(store, name, base_revision=base_revision), track).id


def list_cmd(root: Path = _Root, as_json: bool = _Json) -> None:
    """List the timeline projects in the root."""
    names = LocalProjectStore(root.resolve()).list_timelines()
    if as_json:
        typer.echo(json.dumps({"projects": names}, indent=2))
    else:
        console.print("\n".join(names) if names else "No projects yet.")


def new_cmd(name: str = _Name, root: Path = _Root, as_json: bool = _Json) -> None:
    """Create an empty project."""
    root = root.resolve()
    store = LocalProjectStore(root)
    media = LocalMediaStore(root)
    try:
        project = timeline_service.create_project(store, name)
    except _EXPECTED_ERRORS as exc:
        raise _fail(exc, as_json)
    _show(store, media, name, project, as_json)


def show_cmd(
    name: str | None = typer.Argument(None, help="Project name (no extension)."),
    video: str | None = typer.Option(
        None, "--video", help="Show this recording's own timeline (the one the editor shows) instead of a project."
    ),
    root: Path = _Root,
    as_json: bool = _Json,
) -> None:
    """Show a project's clips, or with --video a recording's own timeline (clip ids and revision for `apply-ops --video`)."""
    if (name is None) == (video is None):
        raise typer.BadParameter("give exactly one of NAME and --video")
    root = root.resolve()
    store = LocalProjectStore(root)
    media = LocalMediaStore(root)
    try:
        if name is not None:
            project = timeline_service.load_existing(store, name, media)
        else:
            source = media.resolve_user_path(video or "")
            if not media.is_file(source):
                raise SourceNotFoundError(f"video not found: {video}")
            name = source
            project = replace(
                split_project.video_timeline(store, media, source),
                revision=split_project.current_revision(store, source),
            )
    except (*_EXPECTED_ERRORS, MediaOutsideRootError) as exc:
        raise _fail(exc, as_json)
    _show(store, media, name, project, as_json, "timeline" if video is None else "split")


def chapters_cmd(
    name: str = _Name,
    intro_title: str | None = typer.Option(
        None, "--intro-title", help="Add a chapter with this title at 0:00 if the first one starts later."
    ),
    root: Path = _Root,
    as_json: bool = _Json,
) -> None:
    """Print the chapters as a paste-ready YouTube list. Exit 1 (problems on stderr) if YouTube would ignore it."""
    root = root.resolve()
    try:
        report = chapters.export(
            timeline_service.load_existing(LocalProjectStore(root), name, LocalMediaStore(root)), intro_title
        )
    except _EXPECTED_ERRORS as exc:
        raise _fail(exc, as_json)
    if as_json:
        typer.echo(json.dumps(report, indent=2))
    else:
        if report["text"]:
            typer.echo(report["text"])
        for p in report["problems"]:
            error_console.print(f"[red]{p['code']}[/red]: {p['message']}")
    if not report["ok"]:
        raise typer.Exit(code=1)


def add_clip_cmd(
    name: str = _Name,
    video: str | None = typer.Argument(None, help="Video path, relative to --root (or use --asset)."),
    asset: str | None = typer.Option(None, "--asset", help="An asset id from `compose assets`, instead of a path."),
    at: int | None = typer.Option(
        None, "--at", min=1, help="Main track: insert as this clip number (default: the end)."
    ),
    start: str | None = typer.Option(
        None, "--start", help="Other tracks: where on the timeline (default: after the last clip)."
    ),
    track: int | None = _Track,
    in_point: str | None = typer.Option(None, "--in", help="Start within the video: seconds or [H:]MM:SS."),
    out_point: str | None = typer.Option(None, "--out", help="End within the video (default: its end)."),
    base_revision: int | None = _BaseRevision,
    root: Path = _Root,
    as_json: bool = _Json,
) -> None:
    """Add a clip of a video (a path, or --asset ID) to the video track."""
    if (video is None) == (asset is None):
        raise typer.BadParameter("give a video path or --asset ID, not both")
    root = root.resolve()
    store = LocalProjectStore(root)
    media = LocalMediaStore(root)
    try:
        project = timeline_service.add_clip(
            store,
            media,
            name,
            video,
            asset=asset,
            track_id=None if track is None else _track_id(store, name, track, base_revision),
            index=None if at is None else at - 1,
            start=None if start is None else _time(start),
            in_point=0.0 if in_point is None else _time(in_point),
            out_point=None if out_point is None else _time(out_point),
            base_revision=base_revision,
        )
    except _EXPECTED_ERRORS as exc:
        raise _fail(exc, as_json)
    _show(store, media, name, project, as_json)


def trim_cmd(
    name: str = _Name,
    clip: int = _Clip,
    in_point: str | None = typer.Option(None, "--in", help="New start within the source."),
    out_point: str | None = typer.Option(None, "--out", help="New end within the source."),
    track: int | None = _Track,
    base_revision: int | None = _BaseRevision,
    root: Path = _Root,
    as_json: bool = _Json,
) -> None:
    """Change which part of its source a clip uses."""
    if in_point is None and out_point is None:
        raise typer.BadParameter("pass --in and/or --out")
    root = root.resolve()
    store = LocalProjectStore(root)
    media = LocalMediaStore(root)
    try:
        project = timeline_service.trim_clip(
            store,
            media,
            name,
            _clip_id(store, name, clip, track, base_revision),
            in_point=None if in_point is None else _time(in_point),
            out_point=None if out_point is None else _time(out_point),
            base_revision=base_revision,
        )
    except _EXPECTED_ERRORS as exc:
        raise _fail(exc, as_json)
    _show(store, media, name, project, as_json)


def move_cmd(
    name: str = _Name,
    clip: int = _Clip,
    to: int = typer.Option(..., "--to", min=1, help="New clip number."),
    track: int | None = _Track,
    base_revision: int | None = _BaseRevision,
    root: Path = _Root,
    as_json: bool = _Json,
) -> None:
    """Move a clip to another position."""
    root = root.resolve()
    store = LocalProjectStore(root)
    media = LocalMediaStore(root)
    try:
        project = timeline_service.move_clip(
            store, name, _clip_id(store, name, clip, track, base_revision), to - 1, media, base_revision=base_revision
        )
    except _EXPECTED_ERRORS as exc:
        raise _fail(exc, as_json)
    _show(store, media, name, project, as_json)


def remove_cmd(
    name: str = _Name,
    clip: int = _Clip,
    track: int | None = _Track,
    base_revision: int | None = _BaseRevision,
    root: Path = _Root,
    as_json: bool = _Json,
) -> None:
    """Remove a clip."""
    root = root.resolve()
    store = LocalProjectStore(root)
    media = LocalMediaStore(root)
    try:
        project = timeline_service.remove_clip(
            store, name, _clip_id(store, name, clip, track, base_revision), media, base_revision=base_revision
        )
    except _EXPECTED_ERRORS as exc:
        raise _fail(exc, as_json)
    _show(store, media, name, project, as_json)


def transition_cmd(
    name: str = _Name,
    clip: int = _Clip,
    kind: str = typer.Option(..., "--kind", help="cut or crossfade."),
    duration: float = typer.Option(1.0, "--duration", help="Crossfade length in seconds."),
    track: int | None = _Track,
    base_revision: int | None = _BaseRevision,
    root: Path = _Root,
    as_json: bool = _Json,
) -> None:
    """Set how a clip joins the one before it."""
    root = root.resolve()
    store = LocalProjectStore(root)
    media = LocalMediaStore(root)
    try:
        project = timeline_service.set_transition(
            store,
            name,
            _clip_id(store, name, clip, track, base_revision),
            kind,
            0.0 if kind == "cut" else duration,
            media,
            base_revision=base_revision,
        )
    except _EXPECTED_ERRORS as exc:
        raise _fail(exc, as_json)
    _show(store, media, name, project, as_json)


def add_track_cmd(
    name: str = _Name,
    kind: str = typer.Option("video", "--kind", help="video or audio."),
    base_revision: int | None = _BaseRevision,
    root: Path = _Root,
    as_json: bool = _Json,
) -> None:
    """Add an empty track on top of the stack (clips on it are placed by start time)."""
    root = root.resolve()
    store = LocalProjectStore(root)
    media = LocalMediaStore(root)
    try:
        project = timeline_service.add_track(store, name, kind, media, base_revision=base_revision)
    except _EXPECTED_ERRORS as exc:
        raise _fail(exc, as_json)
    _show(store, media, name, project, as_json)


def remove_track_cmd(
    name: str = _Name,
    track: int = typer.Argument(..., min=1, help="Track number (see `show`)."),
    base_revision: int | None = _BaseRevision,
    root: Path = _Root,
    as_json: bool = _Json,
) -> None:
    """Remove a track and its clips (the last video track can't be removed)."""
    root = root.resolve()
    store = LocalProjectStore(root)
    media = LocalMediaStore(root)
    try:
        project = timeline_service.remove_track(
            store, name, _track_id(store, name, track, base_revision), media, base_revision=base_revision
        )
    except _EXPECTED_ERRORS as exc:
        raise _fail(exc, as_json)
    _show(store, media, name, project, as_json)


def move_track_cmd(
    name: str = _Name,
    track: int = typer.Argument(..., min=1, help="Track number (see `show`)."),
    to: int = typer.Option(..., "--to", min=1, help="New track number; later tracks draw on top."),
    base_revision: int | None = _BaseRevision,
    root: Path = _Root,
    as_json: bool = _Json,
) -> None:
    """Change a track's place in the stack."""
    root = root.resolve()
    store = LocalProjectStore(root)
    media = LocalMediaStore(root)
    try:
        project = timeline_service.move_track(
            store, name, _track_id(store, name, track, base_revision), to - 1, media, base_revision=base_revision
        )
    except _EXPECTED_ERRORS as exc:
        raise _fail(exc, as_json)
    _show(store, media, name, project, as_json)


def place_cmd(
    name: str = _Name,
    clip: int = _Clip,
    from_track: int | None = typer.Option(None, "--from-track", min=1, help="Track the clip is on (default: main)."),
    start: str | None = typer.Option(None, "--start", help="New start on the timeline: seconds or [H:]MM:SS."),
    to_track: int | None = typer.Option(
        None, "--to-track", min=1, help="Move it to this other track of the same kind."
    ),
    base_revision: int | None = _BaseRevision,
    root: Path = _Root,
    as_json: bool = _Json,
) -> None:
    """Move a clip in time and/or to another track (not for the main track: use `move`)."""
    if start is None and to_track is None:
        raise typer.BadParameter("pass --start and/or --to-track")
    root = root.resolve()
    store = LocalProjectStore(root)
    media = LocalMediaStore(root)
    try:
        project = timeline_service.place_clip(
            store,
            name,
            _clip_id(store, name, clip, from_track, base_revision),
            start=None if start is None else _time(start),
            track_id=None if to_track is None else _track_id(store, name, to_track, base_revision),
            media=media,
            base_revision=base_revision,
        )
    except _EXPECTED_ERRORS as exc:
        raise _fail(exc, as_json)
    _show(store, media, name, project, as_json)


def set_cmd(
    name: str = _Name,
    clip: int = _Clip,
    track: int | None = _Track,
    gain: float | None = typer.Option(None, "--gain", help="Volume multiplier, 0..4 (1 = unchanged)."),
    mute: bool | None = typer.Option(None, "--mute/--unmute", help="Silence the clip's audio."),
    x: float | None = typer.Option(None, "--x", help="Centre, 0..1 across the frame."),
    y: float | None = typer.Option(None, "--y", help="Centre, 0..1 down the frame."),
    scale: float | None = typer.Option(
        None, "--scale", help="Overlay width as a fraction of the frame (main track: of the fitted picture), 0.05..4."
    ),
    opacity: float | None = typer.Option(None, "--opacity", help="0..1."),
    brightness: float | None = typer.Option(None, "--brightness", help="-1..1 (0 = unchanged)."),
    contrast: float | None = typer.Option(None, "--contrast", help="0..3 (1 = unchanged)."),
    saturation: float | None = typer.Option(None, "--saturation", help="0..3 (1 = unchanged, 0 = greyscale)."),
    fit: str | None = typer.Option(None, "--fit", help="letterbox, crop, or default (the export's fit)."),
    fade_in: float | None = typer.Option(None, "--fade-in", help="Seconds to fade in from black and silence, 0..10."),
    fade_out: float | None = typer.Option(None, "--fade-out", help="Seconds to fade out to black and silence, 0..10."),
    speed: float | None = typer.Option(
        None, "--speed", help="Playback speed 0.25..4 (1 = normal): the clip lasts (out - in) / speed, pitch kept."
    ),
    denoise: float | None = typer.Option(
        None, "--denoise", help="Noise reduction strength for this clip's sound, 0..1 (0 = off)."
    ),
    audio_tracks: str | None = typer.Option(
        None,
        "--audio-tracks",
        help="Audio streams of the source to play, mixed: numbers from 1 as listed by `library`, e.g. 2 or 1,3; "
        "'all' for every stream.",
    ),
    duck: float | None = typer.Option(
        None, "--duck", help="dB to lower this clip's sound by while the main track speaks, 0..18 (0 = off)."
    ),
    base_revision: int | None = _BaseRevision,
    root: Path = _Root,
    as_json: bool = _Json,
) -> None:
    """Set a clip's volume, noise reduction, audio tracks, ducking, speed, placement, colour adjustment, fades or canvas fit."""
    values = {
        "gain": gain, "muted": mute, "x": x, "y": y, "scale": scale, "opacity": opacity,
        "brightness": brightness, "contrast": contrast, "saturation": saturation, "fit": fit,
        "fade_in": fade_in, "fade_out": fade_out, "speed": speed, "denoise": denoise, "duck": duck,
    }  # fmt: skip
    changes: dict[str, Any] = {k: v for k, v in values.items() if v is not None}
    if audio_tracks is not None:
        try:
            changes["audio_tracks"] = (
                None if audio_tracks.strip().lower() == "all" else [int(n) for n in audio_tracks.split(",")]
            )
        except ValueError:
            raise _fail(TimelineError("--audio-tracks takes stream numbers like 2 or 1,3, or 'all'"), as_json)
    if not changes:
        raise typer.BadParameter("pass at least one property, e.g. --gain or --opacity")
    root = root.resolve()
    store = LocalProjectStore(root)
    media = LocalMediaStore(root)
    try:
        project = timeline_service.set_clip_properties(
            store,
            name,
            _clip_id(store, name, clip, track, base_revision),
            media=media,
            base_revision=base_revision,
            **changes,
        )
    except _EXPECTED_ERRORS as exc:
        raise _fail(exc, as_json)
    _show(store, media, name, project, as_json)


def set_canvas_cmd(
    name: str = _Name,
    ratio: str = typer.Argument(..., help="Output ratio: 16:9, 9:16 or 1:1."),
    base_revision: int | None = _BaseRevision,
    root: Path = _Root,
    as_json: bool = _Json,
) -> None:
    """Set the project's output ratio (its canvas); the clips are kept and `show` lists those that no longer fit."""
    root = root.resolve()
    store = LocalProjectStore(root)
    media = LocalMediaStore(root)
    try:
        project = timeline_service.set_canvas(store, name, ratio, media=media, base_revision=base_revision)
    except _EXPECTED_ERRORS as exc:
        raise _fail(exc, as_json)
    _show(store, media, name, project, as_json)
    if not as_json:
        console.print(f"Canvas {project.canvas_ratio} (export preset {project.canvas_preset}).")


def set_loudness_cmd(
    name: str = _Name,
    target: str = typer.Option(
        ..., "--target", help="Integrated loudness in LUFS, e.g. -16 (-14 streaming, -23 broadcast), or 'off'."
    ),
    base_revision: int | None = _BaseRevision,
    root: Path = _Root,
    as_json: bool = _Json,
) -> None:
    """Normalise the export's sound to a loudness (LUFS), or turn that off with 'off'. Saved in the project."""
    root = root.resolve()
    store = LocalProjectStore(root)
    media = LocalMediaStore(root)
    try:
        value = None if target.lower() in ("off", "none", "null") else float(target)
        project = timeline_service.set_loudness(store, name, value, media=media, base_revision=base_revision)
    except ValueError:
        raise _fail(TimelineError(f"the loudness target must be a number of LUFS or 'off', not {target!r}"), as_json)
    except _EXPECTED_ERRORS as exc:
        raise _fail(exc, as_json)
    _show(store, media, name, project, as_json)
    if not as_json:
        console.print(
            "Loudness not normalised." if project.loudness is None else f"Loudness {project.loudness:g} LUFS."
        )


def _step(step: Step, name: str, base_revision: int | None, root: Path, as_json: bool) -> None:
    root = root.resolve()
    store = LocalProjectStore(root)
    media = LocalMediaStore(root)
    try:
        project = store.step_history("timeline", name, step, base_revision)
    except _EXPECTED_ERRORS as exc:
        raise _fail(exc, as_json)
    _show(store, media, name, project, as_json)


def undo_cmd(
    name: str = _Name, base_revision: int | None = _BaseRevision, root: Path = _Root, as_json: bool = _Json
) -> None:
    """Undo the latest edit of the project (whoever made it) as a new revision; `show` says what the next undo reverts."""
    _step("undo", name, base_revision, root, as_json)


def redo_cmd(
    name: str = _Name, base_revision: int | None = _BaseRevision, root: Path = _Root, as_json: bool = _Json
) -> None:
    """Redo the edit the last undo reverted, as a new revision."""
    _step("redo", name, base_revision, root, as_json)


def crop_cmd(
    name: str = _Name,
    clip: int = _Clip,
    track: int | None = _Track,
    x: float | None = typer.Option(None, "--x", help="Left edge of the region, 0..1 of the source frame width."),
    y: float | None = typer.Option(None, "--y", help="Top edge of the region, 0..1 of the source frame height."),
    w: float | None = typer.Option(None, "--w", help="Region width, 0.02..1 of the source frame width."),
    h: float | None = typer.Option(None, "--h", help="Region height, 0.02..1 of the source frame height."),
    aspect: str | None = typer.Option(
        None, "--aspect", help="Instead of --x/--y/--w/--h: the largest region of this shape, e.g. 9:16."
    ),
    center_x: float = typer.Option(0.5, "--center-x", help="With --aspect: where to centre it, 0..1 across."),
    center_y: float = typer.Option(0.5, "--center-y", help="With --aspect: where to centre it, 0..1 down."),
    zoom: float = typer.Option(1.0, "--zoom", help="With --aspect: zoom in by this factor (1 = the largest region)."),
    clear: bool = typer.Option(False, "--clear", help="Remove the crop (show the whole frame)."),
    base_revision: int | None = _BaseRevision,
    root: Path = _Root,
    as_json: bool = _Json,
) -> None:
    """Crop a clip to a region of its source frame, e.g. a 9:16 slice of a 16:9 recording for a vertical short.

    Either explicit --x --y --w --h (fractions of the source frame, origin top-left), or --aspect 9:16 with
    optional --center-x/--center-y/--zoom, which computes the region from the clip's source size. Render the
    result at the same aspect with `render --size 1080x1920` to fill the frame."""
    explicit = [v is not None for v in (x, y, w, h)]
    if any(explicit) and not all(explicit):
        raise typer.BadParameter("give all of --x --y --w --h together")
    if sum([all(explicit), aspect is not None, clear]) != 1:
        raise typer.BadParameter("give exactly one of --x/--y/--w/--h, --aspect, or --clear")
    root = root.resolve()
    store = LocalProjectStore(root)
    media = LocalMediaStore(root)
    try:
        project = timeline_service.set_clip_crop(
            store,
            name,
            _clip_id(store, name, clip, track, base_revision),
            media=media,
            crop={"x": x, "y": y, "w": w, "h": h} if all(explicit) else None,  # type: ignore[dict-item]
            aspect=aspect,
            center_x=center_x,
            center_y=center_y,
            zoom=zoom,
            clear=clear,
            base_revision=base_revision,
        )
    except _EXPECTED_ERRORS as exc:
        raise _fail(exc, as_json)
    _show(store, media, name, project, as_json)


def add_text_cmd(
    name: str = _Name,
    text: str = typer.Argument(..., help="The words to show."),
    track: int | None = typer.Option(None, "--track", min=1, help="An overlay video track (default: the first one)."),
    start: str = typer.Option("0", "--start", help="When it appears: seconds or [H:]MM:SS."),
    duration: float = typer.Option(3.0, "--duration", help="How long it stays, in seconds."),
    size: float = typer.Option(0.08, "--size", help="Text height as a fraction of the frame height."),
    color: str = typer.Option("#ffffff", "--color", help="#rrggbb."),
    x: float = typer.Option(0.5, "--x", help="Centre, 0..1 across the frame."),
    y: float = typer.Option(0.85, "--y", help="Centre, 0..1 down the frame."),
    base_revision: int | None = _BaseRevision,
    root: Path = _Root,
    as_json: bool = _Json,
) -> None:
    """Add a text title on an overlay video track."""
    root = root.resolve()
    store = LocalProjectStore(root)
    media = LocalMediaStore(root)
    try:
        loaded = timeline_service.load_existing(store, name, media, base_revision=base_revision)
        if track is None:
            chosen = next((t for t in loaded.tracks if t.kind == "video" and not t.magnetic), None)
            if chosen is None:
                raise TimelineError("no overlay video track; add one with `compose add-track --kind video`")
            track_id = chosen.id
        else:
            track_id = timeline_service.track_at(loaded, track).id
        project = timeline_service.add_text_clip(
            store,
            name,
            track_id,
            text,
            duration,
            media=media,
            base_revision=base_revision,
            start=_time(start),
            font_size=size,
            color=color,
            x=x,
            y=y,
        )
    except _EXPECTED_ERRORS as exc:
        raise _fail(exc, as_json)
    _show(store, media, name, project, as_json)


def set_text_cmd(
    name: str = _Name,
    clip: int = _Clip,
    track: int = typer.Option(..., "--track", min=1, help="The text clip's track."),
    text: str | None = typer.Option(None, "--text", help="New words."),
    size: float | None = typer.Option(None, "--size", help="Text height as a fraction of the frame height."),
    color: str | None = typer.Option(None, "--color", help="#rrggbb."),
    base_revision: int | None = _BaseRevision,
    root: Path = _Root,
    as_json: bool = _Json,
) -> None:
    """Change a text clip's words, size or colour."""
    if text is None and size is None and color is None:
        raise typer.BadParameter("pass --text, --size and/or --color")
    root = root.resolve()
    store = LocalProjectStore(root)
    media = LocalMediaStore(root)
    try:
        project = timeline_service.set_text_properties(
            store,
            name,
            _clip_id(store, name, clip, track, base_revision),
            media=media,
            base_revision=base_revision,
            text=text,
            font_size=size,
            color=color,
        )
    except _EXPECTED_ERRORS as exc:
        raise _fail(exc, as_json)
    _show(store, media, name, project, as_json)


def assets_cmd(root: Path = _Root, as_json: bool = _Json) -> None:
    """List the assets (media files used by clips) with their ids, paths and stream info."""
    media = LocalMediaStore(root.resolve())
    with assets.open_book(media) as book:
        rows = [(a, book.present(a)) for a in book.list()]
    if as_json:
        typer.echo(json.dumps({"assets": [a.summary(ok) for a, ok in rows]}, indent=2))
        return
    if not rows:
        console.print("No assets yet. Adding a clip to a project registers its file.")
        return
    table = Table(title="Assets")
    for col in ("Asset", "Path", "Length", "Video", "Audio"):
        table.add_column(col)
    for a, ok in rows:
        video = "-" if a.width is None else f"{a.width}x{a.height}" + (f" @ {a.fps:g}" if a.fps else "")
        table.add_row(
            a.id, a.path if ok else f"{a.path} (missing)", format_timestamp(a.duration, a.duration), video,
            "yes" if a.has_audio else "no",
        )  # fmt: skip
    console.print(table)


def migrate_cmd(
    name: str = _Name, base_revision: int | None = _BaseRevision, root: Path = _Root, as_json: bool = _Json
) -> None:
    """Link a project's clips to assets and rewrite its file in the current format now."""
    root = root.resolve()
    store = LocalProjectStore(root)
    media = LocalMediaStore(root)
    try:
        project = timeline_service.migrate_project(store, media, name, base_revision=base_revision)
    except _EXPECTED_ERRORS as exc:
        raise _fail(exc, as_json)
    _show(store, media, name, project, as_json)


def render_cmd(
    name: str = _Name,
    output: str | None = typer.Option(None, "--output", help="Output filename (default: <name>-render.mp4)."),
    overwrite: bool = typer.Option(False, "--overwrite", help="Replace the output if it exists."),
    size: str | None = typer.Option(
        None, "--size", help="Output frame size WxH in pixels, e.g. 1080x1920 (even, 64..4096). Default: first clip's."
    ),
    preset: str | None = typer.Option(
        None, "--preset", help="Export preset (see `split-video presets`): sets size, frame rate and encoder."
    ),
    fit: str | None = typer.Option(
        None, "--fit", help="Aspect mismatch: letterbox (default, black bars) or crop (cover the frame)."
    ),
    captions: str | None = typer.Option(
        None,
        "--captions",
        help="Burn in captions from the transcripts, in this style (see `split-video caption-styles`).",
    ),
    caption_range: str | None = typer.Option(
        None, "--caption-range", help="Only caption this part of the timeline: START-END in seconds, e.g. 10-40."
    ),
    caption_font_size: float | None = typer.Option(
        None, "--caption-font-size", help="Caption font size as a fraction of the frame height (0.01..0.2)."
    ),
    caption_highlight: str | None = typer.Option(
        None, "--caption-highlight", help="Colour of the word being spoken, #RRGGBB."
    ),
    caption_position: str | None = typer.Option(None, "--caption-position", help="top, middle or bottom."),
    caption_tracks: str | None = typer.Option(
        None, "--caption-tracks", help="Caption these track numbers (e.g. 1,2) instead of the main video track."
    ),
    chapter_cards: str | None = typer.Option(
        None,
        "--chapter-cards",
        help="Show each chapter's title when it starts: lower_third or title_card (default: no cards).",
    ),
    root: Path = _Root,
    as_json: bool = _Json,
) -> None:
    """Render the project to an mp4 in the root. Size: --size beats the --preset's, which beats the first clip's."""
    root = root.resolve()
    store = LocalProjectStore(root)
    media = LocalMediaStore(root)
    try:
        width, height = parse_size(size)
        try:
            tracks = [int(t) for t in caption_tracks.split(",")] if caption_tracks else None
        except ValueError:
            raise CaptionError("--caption-tracks is a comma-separated list of track numbers, e.g. 1,2") from None
        caption_request = captions_module.request(
            captions,
            captions_module.parse_range(caption_range) if caption_range else None,
            caption_font_size,
            caption_highlight,
            caption_position,
            tracks,
        )
        project, filename, out_id = timeline_service.plan_render(
            store, media, name, output, overwrite, width, height, preset, fit, caption_request,
            chapter_cards_module.request(chapter_cards),
        )  # fmt: skip
        used = timeline_service.run_render(
            project, media, out_id, width=width, height=height, preset=preset, fit=fit, caption_request=caption_request
        )
    except _EXPECTED_ERRORS as exc:
        raise _fail(exc, as_json)
    if as_json:
        typer.echo(json.dumps(timeline_service.render_result(name, filename, project, used), indent=2))
    else:
        console.print(f"[green]Rendered[/green] {filename}")
        for warning in used.get("warnings", []):
            console.print(f"[yellow]Warning[/yellow] ({warning['code']}): {warning['message']}", highlight=False)
        if used.get("captions"):
            report = used["captions"]
            console.print(
                f"Captions ({report['style']}): {report['words']} words in {report['lines']} lines"
                + (f"; no transcript for {len(report['clips_without'])} clip(s)" if report["clips_without"] else "")
            )


def preview_frame_cmd(
    name: str | None = typer.Argument(None, help="Project name (no extension); with --video, the TIME instead."),
    at: str | None = typer.Argument(None, metavar="TIME", help="Seconds, mm:ss or hh:mm:ss on the timeline."),
    video: str | None = typer.Option(
        None, "--video", help="Preview this recording's own timeline (the one the editor shows) instead of a project."
    ),
    out: Path | None = typer.Option(
        None, "--out", "-o", help="Where to write the image (default: ./<name>-<time>s.jpg, or .png with --format png)."
    ),
    width: int | None = typer.Option(
        None, "--width", min=2, max=frames.MAX_DIMENSION, help="Pixels wide (default 640, never above the export's)."
    ),
    preset: str | None = typer.Option(None, "--preset", help="Export preset: sets the frame's size and aspect."),
    fit: str | None = typer.Option(None, "--fit", help="letterbox (default) or crop, as in `render`."),
    fmt: str | None = typer.Option(None, "--format", help="jpeg or png (default: from --out's suffix, else jpeg)."),
    quality: int = typer.Option(frames.DEFAULT_QUALITY, "--quality", min=1, max=100, help="JPEG quality."),
    source: str = typer.Option("auto", "--source", help="auto (proxies where there are any) or original."),
    chapter_cards: str | None = typer.Option(
        None, "--chapter-cards", help="Draw the chapter title cards: lower_third or title_card (as `render`)."
    ),
    root: Path = _Root,
) -> None:
    """Write the timeline's edited result at TIME to an image (overlays, titles, colour and crop as the export draws
    them; no captions or sound) and print what it is as JSON: project, revision, time, size, source and the `out` path."""
    if video is not None and at is None:
        name, at = None, name  # `preview-frame --video v.mp4 TIME`: the one argument is the time
    if at is None or (name is None) == (video is None):
        raise typer.BadParameter("give NAME and TIME, or --video and TIME")
    seconds = _time(at)
    root = root.resolve()
    store = LocalProjectStore(root)
    media = LocalMediaStore(root)
    try:
        if video is not None:
            name = media.resolve_user_path(video)
            if not media.is_file(name):
                raise SourceNotFoundError(f"video not found: {video}")
            project = split_project.video_timeline_with_revision(store, media, name)
        else:
            project = timeline_service.load_existing(store, name or "", media)
        if fmt is None:
            fmt = "png" if out is not None and out.suffix.lower() == ".png" else "jpeg"
        frame = preview.preview_frame(
            project, media, seconds, name=name, width=width, preset=preset, fit=fit, format=fmt, quality=quality,
            source=source, chapter_cards=chapter_cards,
        )  # fmt: skip
    except (*_EXPECTED_ERRORS, MediaOutsideRootError) as exc:
        raise _fail(exc)
    out = out or Path(f"{Path(name or '').stem}-{seconds:g}s.{'png' if frame.format == 'png' else 'jpg'}")
    out.write_bytes(frame.data)
    typer.echo(json.dumps({**frame.info(), "out": str(out)}, indent=2))


def preview_range_cmd(
    name: str | None = typer.Argument(None, help="Project name (no extension); with --video, the START instead."),
    start: str | None = typer.Argument(None, metavar="START", help="Seconds, mm:ss or hh:mm:ss on the timeline."),
    end: str | None = typer.Argument(None, metavar="END", help="The same, at most 30 s after START."),
    video: str | None = typer.Option(
        None, "--video", help="Preview this recording's own timeline (the one the editor shows) instead of a project."
    ),
    height: int | None = typer.Option(
        None,
        "--height",
        min=2,
        max=preview_range.MAX_HEIGHT,
        help="Pixels high (default 480, never above the export's).",
    ),
    preset: str | None = typer.Option(None, "--preset", help="Export preset: sets the aspect ratio and frame rate."),
    fit: str | None = typer.Option(None, "--fit", help="letterbox (default) or crop, as in `render`."),
    source: str = typer.Option("auto", "--source", help="auto (proxies where there are any) or original."),
    root: Path = _Root,
) -> None:
    """Render a low-resolution mp4 of the timeline from START to END (at most 30 s; audio mixed, no captions) and print
    what it is as JSON: project, revision, key, media, path (where the mp4 is), start, end, duration, size, source,
    bytes and `cached`. The chunk is kept in the video's `.split-video-cache/` folder, keyed by the timeline's revision:
    the same range again, before an edit, answers at once with `cached: true`."""
    if video is not None and end is None:
        name, start, end = None, name, start  # `preview-range --video v.mp4 START END`
    if start is None or end is None or (name is None) == (video is None):
        raise typer.BadParameter("give NAME START END, or --video START END")
    seconds = (_time(start), _time(end))
    root = root.resolve()
    store = LocalProjectStore(root)
    media = LocalMediaStore(root)
    try:
        if video is not None:
            name = media.resolve_user_path(video)
            if not media.is_file(name):
                raise SourceNotFoundError(f"video not found: {video}")
            project = split_project.video_timeline_with_revision(store, media, name)
            anchor = name
        else:
            project = timeline_service.load_existing(store, name or "", media)
            anchor = preview_range.anchor_of_project(name or "")
        plan = preview_range.plan_range(
            project, media, anchor, *seconds, name=name or "", height=height, preset=preset, fit=fit, source=source
        )
        result = preview_range.render_range(media, plan)
    except (*_EXPECTED_ERRORS, MediaOutsideRootError) as exc:
        raise _fail(exc)
    typer.echo(json.dumps(result, indent=2))


def render_queue_cmd(
    spec: str = typer.Argument(
        ...,
        help='JSON file, inline JSON or - for stdin: a list of render requests, or {"renders": [...]}. Each request is '
        "{project, output, overwrite, width, height, preset, fit, captions, caption_range, ...}, the options of "
        "`compose render` plus the project name.",
    ),
    concurrency: int | None = typer.Option(
        None,
        "--concurrency",
        min=1,
        max=MAX_RENDER_CONCURRENCY,
        help="Renders that run at once (default 2, or SPLIT_VIDEO_RENDER_CONCURRENCY); the rest wait.",
    ),
    root: Path = _Root,
    as_json: bool = _Json,
) -> None:
    """Render several timelines (or one timeline several ways) with limited concurrency, then report each one.

    A render that fails does not stop the others; the exit code is 1 if any failed or was cancelled. Ctrl+C cancels
    what is queued and running (partial files are deleted). The JSON is the same as the API's and the MCP tool's:
    {batch_id, concurrency, total, counts, finished, jobs: [{index, job_id, output, state, progress, error, result}]}."""
    root = root.resolve()
    try:
        renders = json.loads(cli_errors.json_input_text(spec))
    except OSError as exc:
        raise _fail(TimelineError(f"can't read {spec}: {exc.strerror or exc}"), as_json)
    except json.JSONDecodeError as exc:
        raise _fail(TimelineError(f"the render list is not valid JSON: {exc}"), as_json)
    if isinstance(renders, dict):
        renders = renders.get("renders")
    try:
        limit = render_concurrency_from_env() if concurrency is None else check_render_concurrency(concurrency)
    except ValueError as exc:
        raise _fail(TimelineError(str(exc)), as_json)
    jobs = InProcessJobQueue(max_workers=limit, kind_limits={RENDER: limit})
    status: dict[str, Any] = {}
    try:
        status = render_queue.submit_batch(jobs, LocalProjectStore(root), LocalMediaStore(root), renders)
        status = _wait_and_report(jobs, status, as_json)
    except (render_queue.RenderQueueError, *_EXPECTED_ERRORS) as exc:
        raise _fail(exc, as_json)
    finally:
        jobs.shutdown()
    _print_summary(status, as_json)


def _wait_and_report(jobs: InProcessJobQueue, status: dict[str, Any], as_json: bool) -> dict[str, Any]:
    """Wait for the batch `status` describes, printing each render as it ends; Ctrl+C cancels what is left."""
    batch_id = status["batch_id"]
    reported: set[str] = set()
    try:
        while True:
            status = render_queue.batch_status(jobs, batch_id)
            for job in status["jobs"]:
                if job["state"] in ("done", "failed", "cancelled") and job["job_id"] not in reported:
                    reported.add(job["job_id"])
                    if not as_json:
                        error = job["error"]
                        detail = f": {error['message']}" if error else ""
                        error_console.print(
                            f"[{job['index']}/{status['total']}] {job['output']}: {job['state']}{escape(detail)}",
                            highlight=False,
                            soft_wrap=True,
                        )
                        if error:  # the same code and fix the JSON carries
                            error_console.print(
                                f"    [red]{escape(error.get('code', ''))}[/red]  "
                                f"[yellow]Fix:[/yellow] {escape(error.get('fix', ''))}",
                                highlight=False,
                                soft_wrap=True,
                            )
            if status["finished"]:
                return status
            time.sleep(0.25)
    except KeyboardInterrupt:
        return render_queue.cancel_renders(jobs, batch_id=batch_id)


def _print_summary(status: dict[str, Any], as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps(status, indent=2))
    else:
        for warning in status.get("warnings") or []:
            console.print(
                f"[yellow]Warning[/yellow] {escape(warning['code'])}: {escape(warning['message'])}", highlight=False
            )
            if warning.get("fix"):
                console.print(f"    [yellow]Fix:[/yellow] {escape(warning['fix'])}", highlight=False)
        counts = status["counts"]
        console.print(
            f"{counts['done']} done, {counts['failed']} failed, {counts['cancelled']} cancelled "
            f"(concurrency {status['concurrency']})"
        )
    if status["counts"]["failed"] or status["counts"]["cancelled"]:
        raise typer.Exit(1)


def _clips_file(path: str) -> list[dict[str, Any]]:
    try:
        doc = json.loads(cli_errors.json_input_text(path))
    except OSError as exc:
        raise TimelineError(f"can't read {path}: {exc.strerror or exc}") from None
    except json.JSONDecodeError as exc:
        raise TimelineError(f"{path} is not valid JSON: {exc}") from None
    if isinstance(doc, dict):
        doc = doc.get("clips")
    if not isinstance(doc, list):
        raise TimelineError(f"{path} must hold a list of {{start, end, title}} clips (or an object with clips)")
    return doc


def _camera_option(
    region: str | None, corner: str | None, width: float | None, no_camera: bool = False
) -> dict[str, Any] | str | None:
    if no_camera:
        if region is not None or corner is not None or width is not None:
            raise ValueError("--no-camera replaces --camera-region, --camera-corner and --camera-width: give one")
        return export_modes.NO_CAMERA
    if region is not None and (corner is not None or width is not None):
        raise ValueError("--camera-region replaces --camera-corner and --camera-width: give one or the other")
    if region is not None:
        try:
            x, y, w, h = (float(v) for v in region.split(","))
        except ValueError:
            raise ValueError(
                "--camera-region must be four numbers x,y,w,h, fractions of the frame (0 to 1), not pixels, e.g. 0.7,0.6,0.3,0.4"
            ) from None
        return {"x": x, "y": y, "w": w, "h": h}
    hint = {k: v for k, v in (("corner", corner), ("width", width)) if v is not None}
    return hint or None


def export_cmd(
    mode: str = typer.Argument(
        ...,
        help="segments (each included segment of --video as its own file), timeline (the whole timeline as one video), highlights (each accepted highlight's timeline as a vertical short) or clips (each span of --clips as a vertical short of --video, named after its title).",
    ),
    video: str | None = typer.Option(
        None, "--video", help="The recording (a path in the root): for segments, and for timeline its own timeline."
    ),
    project: str | None = typer.Option(None, "--project", help="timeline: the timeline project's name."),
    timelines: str | None = typer.Option(
        None, "--timelines", help="highlights: comma-separated names of the accepted highlights' timelines."
    ),
    clips: str | None = typer.Option(
        None,
        "--clips",
        help="clips: JSON (inline, a file, or - for stdin) with the spans to render: a list of {start, end, title}, or an object "
        "with `clips`, so `clips --json` output works as it is.",
    ),
    only: str | None = typer.Option(
        None, "--only", help="segments: comma-separated segment numbers (overrides include/exclude)."
    ),
    output: str | None = typer.Option(None, "--output", help="timeline: output filename (default <project>.mp4)."),
    output_dir: str | None = typer.Option(
        None,
        "--output-dir",
        help="Folder in the root to write to (default: <video>_split for segments, else beside the video or in the root).",
    ),
    overwrite: bool = typer.Option(False, "--overwrite", help="Replace files that exist."),
    precise: bool = typer.Option(
        False, "--precise/--no-precise", help="segments without render options: re-encode for frame-accurate cuts."
    ),
    output_format: str | None = typer.Option(
        None, "--format", help="segments without render options: force a container/codec (re-encodes)."
    ),
    manifest: bool = typer.Option(False, "--manifest/--no-manifest", help="segments: also write manifest.json."),
    camera_region: str | None = typer.Option(
        None,
        "--camera-region",
        help="clips: the camera tile as x,y,w,h (fractions of the frame); default: detect it (stacked layout).",
    ),
    camera_corner: str | None = typer.Option(
        None, "--camera-corner", help="clips: where the camera tile is (hint for the detection), e.g. bottom-right."
    ),
    camera_width: float | None = typer.Option(
        None, "--camera-width", help="clips: the camera tile's width as a share of the frame (hint), e.g. 0.2."
    ),
    no_camera: bool = typer.Option(
        False, "--no-camera", help="clips: no stacked layout: skip the camera detection, centre crop, no warning."
    ),
    size: str | None = typer.Option(None, "--size", help="Frame size WxH (renders)."),
    preset: str | None = typer.Option(
        None,
        "--preset",
        help="Export preset; highlights default to vertical-1080. A project canvas is the default; original ignores it (segments: stream copy).",
    ),
    fit: str | None = typer.Option(None, "--fit", help="letterbox or crop; highlights default to crop."),
    captions: str | None = typer.Option(
        None, "--captions", help="Caption style (or off); highlights default to shorts when a transcript exists."
    ),
    concurrency: int | None = typer.Option(
        None,
        "--concurrency",
        min=1,
        max=MAX_RENDER_CONCURRENCY,
        help="Files written at once (default 2, or SPLIT_VIDEO_RENDER_CONCURRENCY).",
    ),
    root: Path = _Root,
    as_json: bool = _Json,
) -> None:
    """Export a recording or timeline: one operation with modes (segments, timeline, highlights).

    Runs on the render queue: files are written a few at a time, a file that fails does not stop the others and
    the exit code is 1 if any failed. JSON: the render queue's batch status plus `mode`."""
    root = root.resolve()
    try:
        width, height = parse_size(size)
        only_numbers = [int(n) for n in only.split(",") if n.strip()] if only else None
        camera = _camera_option(camera_region, camera_corner, camera_width, no_camera)
        limit = render_concurrency_from_env() if concurrency is None else check_render_concurrency(concurrency)
    except ValueError as exc:
        raise _fail(TimelineError(str(exc)), as_json)
    jobs = InProcessJobQueue(max_workers=limit, kind_limits={RENDER: limit})
    status: dict[str, Any] = {}
    try:
        media = LocalMediaStore(root)
        video_id = None
        if video is not None:
            video_id = media.resolve_user_path(video)
            if not media.is_file(video_id):
                raise SourceNotFoundError(f"video not found: {video}")
        status = export_modes.submit_export(
            jobs,
            LocalProjectStore(root),
            media,
            mode,
            video=video_id,
            project_name=project,
            timelines=[t.strip() for t in timelines.split(",") if t.strip()] if timelines else None,
            clips=_clips_file(clips) if clips else None,
            camera=camera,
            only=only_numbers,
            output=output,
            output_dir=output_dir,
            overwrite=overwrite,
            precise=precise,
            output_format=output_format,
            manifest=manifest,
            options=export_modes.RenderOptions(width=width, height=height, preset=preset, fit=fit, captions=captions),
        )
        decided = {k: status[k] for k in ("layout", "camera", "warnings")}
        status = {**_wait_and_report(jobs, status, as_json), "mode": mode, **decided}
    except (ProjectError, MediaOutsideRootError, *_EXPECTED_ERRORS) as exc:
        raise _fail(exc, as_json)
    finally:
        jobs.shutdown()
    _print_summary(status, as_json)


def register(app: typer.Typer) -> None:
    for command_name, fn in (
        ("list", list_cmd),
        ("new", new_cmd),
        ("show", show_cmd),
        ("add-clip", add_clip_cmd),
        ("trim", trim_cmd),
        ("move", move_cmd),
        ("remove", remove_cmd),
        ("transition", transition_cmd),
        ("add-track", add_track_cmd),
        ("remove-track", remove_track_cmd),
        ("move-track", move_track_cmd),
        ("place", place_cmd),
        ("set", set_cmd),
        ("set-canvas", set_canvas_cmd),
        ("set-loudness", set_loudness_cmd),
        ("chapters", chapters_cmd),
        ("undo", undo_cmd),
        ("redo", redo_cmd),
        ("crop", crop_cmd),
        ("add-text", add_text_cmd),
        ("set-text", set_text_cmd),
        ("assets", assets_cmd),
        ("migrate", migrate_cmd),
        ("render", render_cmd),
        ("preview-frame", preview_frame_cmd),
        ("preview-range", preview_range_cmd),
        ("render-queue", render_queue_cmd),
        ("export", export_cmd),
    ):
        compose_app.command(command_name)(fn)
    app.add_typer(compose_app, name="compose")
