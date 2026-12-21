"""`split-video overlay-region`: propose where a webcam is baked into a recording (see `reframe.py`).

Prints the proposal; `--json` prints the same JSON as `GET /api/v1/assets/{id}/overlay-region` and the MCP tool
`find_overlay_region`. It only proposes: look at a frame (`split-video frame`) before cropping with it.
"""

from __future__ import annotations

import json
from pathlib import Path

import typer
from rich.console import Console

from split_video import cli_errors, frames, reframe
from split_video.ffmpeg import ExtractError, FfmpegNotFoundError, ProbeError
from split_video.local_media_store import LocalMediaStore
from split_video.media_store import MediaError
from split_video.timeline import TimelineError
from split_video.transcribe_cli import _asset_id

console = Console()

_EXPECTED = (TimelineError, MediaError, ExtractError, ProbeError, FfmpegNotFoundError, frames.FrameError)


def overlay_region_cmd(
    target: str = typer.Argument(..., help="A video file under --root, or an asset id (a_..., see `library list`)."),
    root: Path = typer.Option(
        Path("."), "--root", exists=True, file_okay=False, help="The workspace folder (the media root)."
    ),
    start: float | None = typer.Option(None, "--start", help="Seconds to start sampling (default: 5% in)."),
    end: float | None = typer.Option(None, "--end", help="Seconds to stop sampling (default: 95% in)."),
    samples: int = typer.Option(reframe.SAMPLES, "--samples", help="Frames to look at (2..12)."),
    hint_corner: str | None = typer.Option(
        None, "--hint-corner", help=f"Where the camera tile is: {', '.join(reframe.CORNERS)}."
    ),
    hint_width: float | None = typer.Option(
        None, "--hint-width", help="The tile's width as a share of the frame width (0.05..0.6), e.g. 0.2."
    ),
    as_json: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Propose the box of a webcam baked into TARGET and the recording without it, as crops."""
    media = LocalMediaStore(root.resolve())
    try:
        result = reframe.find_overlay_region(
            media, _asset_id(media, target), start=start, end=end, samples=samples,
            hint_corner=hint_corner, hint_width=hint_width,
        )  # fmt: skip
    except _EXPECTED as exc:
        raise cli_errors.fail(exc) from None
    if as_json:
        typer.echo(json.dumps(result, indent=2))
        return
    if not result["found"]:
        console.print(f"No overlay found (best score {result['confidence']:g}). {result['next']}.", highlight=False)
        return
    o, r = result["overlay"], result["screen_region"]
    console.print(
        f"Overlay in the {result['corner']} corner (confidence {result['confidence']:g}): "
        f"x {o['x']:g} y {o['y']:g} w {o['w']:g} h {o['h']:g}\n"
        f"Recording without it: x {r['x']:g} y {r['y']:g} w {r['w']:g} h {r['h']:g}\n{result['next']}.",
        highlight=False,
    )
