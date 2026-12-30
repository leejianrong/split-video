"""`split-video describe` and `describe-text`: plain-language descriptions of sampled frames (see `describe.py`).

`describe` takes a video file under `--root` (default: the current directory) or an asset id, describes a frame at each
scene change (if `scenes` has run) and every `--interval` seconds with a local vision-language model and stores the
text next to the media; current descriptions made with the same parameters are reused. Without the optional packages
(`pip install 'split-video[describe]'`) it prints the install hint and exits with code 4. `--json` prints the counts
(the same JSON as the API job result and the MCP tool). `describe-text` prints one page of the stored descriptions.
"""

from __future__ import annotations

import json
from pathlib import Path

import typer
from rich.console import Console

from split_video import cli_errors, describe
from split_video.ffmpeg import ExtractError, FfmpegNotFoundError, ProbeError
from split_video.jobs import JobCancelledError
from split_video.local_media_store import LocalMediaStore
from split_video.media_store import MediaError
from split_video.timefmt import format_timestamp
from split_video.timeline import TimelineError
from split_video.transcribe_cli import _asset_id, _Json, _Root, _Target

console = Console()
error_console = Console(stderr=True)

_EXPECTED = (
    describe.DescribeUnavailableError,
    describe.DescribeModelMissingError,
    describe.DescribeNotFoundError,
    describe.DescribeArgumentError,
    TimelineError,
    MediaError,
    ExtractError,
    ProbeError,
    FfmpegNotFoundError,
)


def describe_cmd(
    target: str = _Target,
    root: Path = _Root,
    interval: float = typer.Option(
        describe.DEFAULT_INTERVAL,
        "--interval",
        min=describe.MIN_INTERVAL,
        help="Describe a frame every this many seconds.",
    ),
    max_frames: int = typer.Option(
        describe.DEFAULT_MAX_FRAMES,
        "--max-frames",
        min=1,
        max=describe.MAX_FRAMES_LIMIT,
        help="Describe at most this many frames.",
    ),
    model: str | None = typer.Option(
        None,
        "--model",
        help=f"A Hugging Face model id (default: ${describe.MODEL_ENV}, else {describe.DEFAULT_MODEL}).",
    ),
    force: bool = typer.Option(
        False, "--force", help="Redo it even if current descriptions made with these settings exist."
    ),
    as_json: bool = _Json,
) -> None:
    """Describe TARGET's sampled frames with a local vision-language model and store them next to it."""
    media = LocalMediaStore(root.resolve())
    try:
        asset_id = _asset_id(media, target)
        describe.require_available()  # before any frame is decoded
        with error_console.status(f"Describing {target}...") as status:

            def on_progress(done: int, total: int) -> None:
                status.update(f"Describing {target}: frame {done} of {total}...")

            result = describe.describe(
                media,
                asset_id,
                interval=interval,
                max_frames=max_frames,
                model=model,
                force=force,
                on_progress=on_progress,
            )
    except _EXPECTED as exc:
        raise cli_errors.fail(exc) from None
    except JobCancelledError:
        raise typer.Exit(code=130) from None
    if as_json:
        typer.echo(json.dumps(result, indent=2))
        return
    if "skipped" in result:
        console.print(f"Skipped {result['asset']}: {result['skipped']} (no picture to describe).")
        return
    verb = "Described" if result["made"] else "Already described"
    console.print(
        f"{verb} {result['asset']}: {result['descriptions']} frame(s), {result['scene_frames']} from scene changes, "
        f"over {format_timestamp(result['duration'], result['duration'])} ({result['model']})."
    )
    console.print(f"Read them with `split-video describe-text {result['asset']} --root {root}`.")


def describe_text_cmd(
    target: str = _Target,
    root: Path = _Root,
    start: float | None = typer.Option(None, "--start", help="Only descriptions at or after this second."),
    end: float | None = typer.Option(None, "--end", help="Only descriptions before this second."),
    limit: int | None = typer.Option(None, "--limit", help="Descriptions per page (default 50, max 100)."),
    as_json: bool = _Json,
) -> None:
    """Print one page of TARGET's stored frame descriptions. Never runs the model."""
    media = LocalMediaStore(root.resolve())
    try:
        page = describe.descriptions(media, _asset_id(media, target), start, end, limit=limit)
    except _EXPECTED as exc:
        raise cli_errors.fail(exc) from None
    if as_json:
        typer.echo(json.dumps(page, indent=2))
        return
    for item in page["items"]:
        console.print(
            f"{format_timestamp(item['time'], page['duration'])}  {item['text']}", markup=False, highlight=False
        )
    if page["next_start"] is not None:
        console.print(f"More: pass --start {page['next_start']:g}.", markup=False)


def register(app: typer.Typer) -> None:
    app.command("describe")(describe_cmd)
    app.command("describe-text")(describe_text_cmd)
