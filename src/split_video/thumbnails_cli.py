"""`split-video thumbnails`: candidate thumbnail frames of a video, or of a timeline's final cut (see `thumbnails.py`).

`thumbnails TARGET` takes a file under `--root` or an asset id (`a_...`); `thumbnails --project NAME` the final cut of a
timeline project and `--video FILE` that recording's own timeline. The stills are written to `--out` (a folder,
default `./<name>-thumbnails`) as `candidate-<rank>-<time>s.jpg`; JSON (always) says what each is: rank, time, score,
sharpness, change and its `path`.
"""

from __future__ import annotations

import json
from pathlib import Path

import typer

from split_video import cli_errors, frames, thumbnails, timeline_service
from split_video import project as split_project
from split_video.errors import ProjectError
from split_video.ffmpeg import ExtractError, FfmpegNotFoundError, ProbeError
from split_video.local_media_store import LocalMediaStore
from split_video.local_store import LocalProjectStore
from split_video.media_store import MediaError, MediaOutsideRootError
from split_video.timefmt import parse_time
from split_video.timeline import SourceNotFoundError, TimelineError
from split_video.transcribe_cli import _asset_id

_EXPECTED = (
    frames.FrameError,
    TimelineError,
    MediaError,
    ExtractError,
    ProbeError,
    FfmpegNotFoundError,
    ProjectError,
)


def _time(text: str) -> float:
    try:
        return parse_time(text)
    except ValueError as exc:
        raise cli_errors.fail(exc, exit_code=2) from None


def thumbnails_cmd(
    target: str | None = typer.Argument(
        None, help="A video file under --root, or an asset id (a_..., `library list`)."
    ),
    project: str | None = typer.Option(None, "--project", help="A timeline project: look at its final cut."),
    video: str | None = typer.Option(None, "--video", help="A recording: look at its own timeline's final cut."),
    start: str = typer.Option("0", "--start", help="Seconds, mm:ss or hh:mm:ss."),
    end: str | None = typer.Option(None, "--end", help="Default: the end."),
    count: int = typer.Option(thumbnails.DEFAULT_COUNT, "--count", min=1, max=thumbnails.MAX_COUNT),
    width: int = typer.Option(thumbnails.DEFAULT_WIDTH, "--width", min=2, max=frames.MAX_DIMENSION),
    fmt: str = typer.Option("jpeg", "--format", help="jpeg or png."),
    source: str = typer.Option("auto", "--source", help="auto (proxies where there are any) or original."),
    preset: str | None = typer.Option(None, "--preset", help="Timeline only: the export preset."),
    fit: str | None = typer.Option(None, "--fit", help="Timeline only: letterbox or crop."),
    out: Path | None = typer.Option(None, "--out", "-o", help="Folder for the stills (default ./<name>-thumbnails)."),
    root: Path = typer.Option(Path("."), "--root", exists=True, file_okay=False, help="The workspace folder."),
) -> None:
    """Write up to --count candidate thumbnail stills of TARGET (or --project / --video) and print them as JSON."""
    if sum(x is not None for x in (target, project, video)) != 1:
        raise typer.BadParameter("give exactly one of TARGET, --project and --video")
    root = root.resolve()
    media = LocalMediaStore(root)
    first, last = _time(start), None if end is None else _time(end)
    try:
        if target is not None:
            asset_id = _asset_id(media, target)
            result = thumbnails.suggest_from_asset(
                media, asset_id, start=first, end=last, count=count, width=width, format=fmt, source=source
            )
            label = Path(target).stem if not target.startswith("a_") else target
        else:
            store = LocalProjectStore(root)
            if video is not None:
                name = media.resolve_user_path(video)
                if not media.is_file(name):
                    raise SourceNotFoundError(f"video not found: {video}")
                loaded = split_project.video_timeline_with_revision(store, media, name)
                label = Path(video).stem
            else:
                name = project or ""
                loaded = timeline_service.load_existing(store, name, media)
                label = name
            result = thumbnails.suggest_from_project(
                loaded, media, name=name, start=first, end=last, count=count, width=width, format=fmt,
                source=source, preset=preset, fit=fit,
            )  # fmt: skip
    except (*_EXPECTED, MediaOutsideRootError) as exc:
        raise cli_errors.fail(exc) from None
    folder = out or Path(f"{label}-thumbnails")
    folder.mkdir(parents=True, exist_ok=True)
    body = result.info()
    suffix = "png" if result.format == "png" else "jpg"
    for entry, candidate in zip(body["candidates"], result.candidates, strict=True):
        path = folder / f"candidate-{entry['rank']}-{candidate.time:g}s.{suffix}"
        path.write_bytes(candidate.data)
        entry["path"] = str(path)
    typer.echo(json.dumps(body, indent=2))
