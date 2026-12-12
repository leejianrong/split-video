"""`split-video clips`: self-contained clips for Shorts, cut on sentence boundaries (`clips.py`).

`clips TARGET` lists clip candidates (a hook at the start, an ending, never a cut mid-sentence) with an excerpt and the
reason for each; `--json` prints the same JSON as the API and the MCP tool, whose `clips` are the input of
`compose export clips`. It only reads the stored transcript and cuts nothing.
"""

from __future__ import annotations

from pathlib import Path

import typer
from rich.console import Console
from rich.markup import escape

from split_video import cli_errors, clips
from split_video.local_media_store import LocalMediaStore
from split_video.media_store import MediaError
from split_video.timefmt import format_timestamp
from split_video.timeline import TimelineError
from split_video.transcribe_cli import _asset_id, _Json, _Root, _Target

console = Console()

_EXPECTED = (clips.ClipsError, TimelineError, MediaError)


def _say(text: str) -> None:
    console.print(text, highlight=False, soft_wrap=True)


def clips_cmd(
    target: str = _Target,
    root: Path = _Root,
    count: int = typer.Option(clips.DEFAULT_COUNT, "--count", help="How many clips at most."),
    min_seconds: float = typer.Option(clips.DEFAULT_MIN_SECONDS, "--min-seconds", help="Shortest clip."),
    max_seconds: float = typer.Option(clips.DEFAULT_MAX_SECONDS, "--max-seconds", help="Longest clip."),
    target_seconds: float | None = typer.Option(None, "--target-seconds", help="Length to prefer (default 40)."),
    start: float | None = typer.Option(None, "--start", help="Only clips from this second on."),
    end: float | None = typer.Option(None, "--end", help="Only clips up to this second."),
    as_json: bool = _Json,
) -> None:
    """List self-contained clips of TARGET: sentence-boundary edges, a hook and an ending, with the reason."""
    media = LocalMediaStore(root.resolve())
    try:
        found = clips.find_clips(
            media,
            _asset_id(media, target),
            count=count,
            min_seconds=min_seconds,
            max_seconds=max_seconds,
            target_seconds=target_seconds,
            start=start,
            end=end,
        )
    except _EXPECTED as exc:
        raise cli_errors.fail(exc) from None
    if as_json:
        typer.echo(clips.dumps(found))
        return
    total = found["params"]["end"]
    for c in found["clips"]:
        a, b = format_timestamp(c["start"], total), format_timestamp(c["end"], total)
        _say(f"{c['rank']:>2}  {a} - {b}  {c['duration']:g}s  score {c['score']:g}  [bold]{escape(c['title'])}[/bold]")
        _say(f"    [dim]{escape(c['reason'])}[/dim]")
    _say(f"[dim]{len(found['clips'])} clips[/dim]")
    for note in found["notes"]:
        _say(f"[yellow]note:[/yellow] {escape(note)}")


def register(app: typer.Typer) -> None:
    app.command("clips")(clips_cmd)
