"""`split-video dead-stretches`: spans of a recording with sparse speech and low screen activity (`dead_stretches.py`).

`dead-stretches TARGET` lists the spans where few words are spoken and the screen barely changes for at least
`--min-seconds`, with the signals each was judged on; `--json` prints the same JSON as the API and the MCP tool, ready to
feed a condensed plan. `--preset` picks the defaults (default, stream, lecture); `--max-wpm` and `--max-activity` override
them. It only reads what other commands stored and cuts nothing.
"""

from __future__ import annotations

from pathlib import Path

import typer
from rich.console import Console
from rich.markup import escape

from split_video import cli_errors, dead_stretches
from split_video.local_media_store import LocalMediaStore
from split_video.media_store import MediaError
from split_video.timefmt import format_timestamp, parse_time
from split_video.timeline import TimelineError
from split_video.transcribe_cli import _asset_id, _Json, _Root, _Target

console = Console()

_EXPECTED = (dead_stretches.DeadStretchError, TimelineError, MediaError)


def _say(text: str) -> None:
    console.print(text, highlight=False, soft_wrap=True)


def _seconds(text: str | None) -> float | None:
    if text is None:
        return None
    try:
        return parse_time(text)
    except ValueError as exc:
        raise cli_errors.fail(exc, exit_code=2) from None


def dead_stretches_cmd(
    target: str = _Target,
    root: Path = _Root,
    preset: str = typer.Option(
        dead_stretches.DEFAULT_PRESET,
        "--preset",
        help=f"Defaults for the kind of recording: {', '.join(dead_stretches.PRESETS)}.",
    ),
    min_seconds: float | None = typer.Option(None, "--min-seconds", help="Shortest span (the preset's if omitted)."),
    max_wpm: float | None = typer.Option(
        None, "--max-wpm", help="Most spoken words per minute in a span (the preset's if omitted)."
    ),
    max_activity: float | None = typer.Option(
        None, "--max-activity", help="Highest mean screen activity, 0 to 1 (the preset's if omitted)."
    ),
    start: str | None = typer.Option(None, "--start", help="Only look from here (seconds or 1:23:45)."),
    end: str | None = typer.Option(None, "--end", help="Only look up to here."),
    as_json: bool = _Json,
) -> None:
    """List the dead stretches of TARGET (little speech, little happening on screen) with the signals for each."""
    media = LocalMediaStore(root.resolve())
    lo, hi = _seconds(start), _seconds(end)
    try:
        found = dead_stretches.find_dead_stretches(
            media,
            _asset_id(media, target),
            preset=preset,
            min_seconds=min_seconds,
            max_words_per_minute=max_wpm,
            max_activity=max_activity,
            start=lo,
            end=hi,
        )
    except _EXPECTED as exc:
        raise cli_errors.fail(exc) from None
    if as_json:
        typer.echo(dead_stretches.dumps(found))
        return
    total = found["params"]["end"]
    _say(f"[dim]preset {found['preset']}, signals: {', '.join(found['signals']['used'])}[/dim]")
    for span in found["spans"]:
        a, b = format_timestamp(span["start"], total), format_timestamp(span["end"], total)
        _say(f"{a} - {b}  {span['duration']:g}s  {escape(span['reason'])}")
    _say(f"[dim]{len(found['spans'])} spans, {found['total_seconds']:g} s[/dim]")
    for note in found["notes"]:
        _say(f"[yellow]note:[/yellow] {escape(note)}")
    for item in found["signals"]["missing"]:
        _say(f"[yellow]{item['signal']}:[/yellow] {escape(item['how'])}")


def register(app: typer.Typer) -> None:
    app.command("dead-stretches")(dead_stretches_cmd)
