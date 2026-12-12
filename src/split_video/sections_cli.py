"""`split-video sections`: minutes-long sections of a recording for long-form editing (`sections.py`).

`sections TARGET` lists the sections (topic or activity changes, never through a dead stretch) with the signals each was
judged on and a ranking score; `--json` prints the same JSON as the API and the MCP tool, whose sections are valid
`keep` spans for `condense`. It only reads what other commands stored and cuts nothing.
"""

from __future__ import annotations

from pathlib import Path

import typer
from rich.console import Console
from rich.markup import escape

from split_video import cli_errors, sections
from split_video.local_media_store import LocalMediaStore
from split_video.media_store import MediaError
from split_video.timefmt import format_timestamp
from split_video.timeline import TimelineError
from split_video.transcribe_cli import _asset_id, _Json, _Root, _Target

console = Console()

_EXPECTED = (sections.SectionError, TimelineError, MediaError)


def _say(text: str) -> None:
    console.print(text, highlight=False, soft_wrap=True)


def sections_cmd(
    target: str = _Target,
    root: Path = _Root,
    min_seconds: float | None = typer.Option(None, "--min-seconds", help="Shortest section (default 120)."),
    max_seconds: float | None = typer.Option(None, "--max-seconds", help="Longest section (default 600)."),
    target_seconds: float | None = typer.Option(
        None, "--target-seconds", help="Average section length to aim for (default 300); smaller gives more sections."
    ),
    context_seconds: float | None = typer.Option(
        None, "--context-seconds", help="How much either side of a boundary is compared (default 120)."
    ),
    min_strength: float | None = typer.Option(
        None, "--min-strength", help="Weakest boundary taken, 0 to 1 (default 0.35)."
    ),
    dead_stretches: bool = typer.Option(
        True, "--dead-stretches/--no-dead-stretches", help="Never run a section through a dead stretch."
    ),
    dead_preset: str = typer.Option("default", "--dead-preset", help="Preset for those: default, stream or lecture."),
    as_json: bool = _Json,
) -> None:
    """List the sections of TARGET: minutes-long parts to keep or drop, with the signals for each."""
    media = LocalMediaStore(root.resolve())
    try:
        found = sections.find_sections(
            media,
            _asset_id(media, target),
            min_seconds=min_seconds,
            max_seconds=max_seconds,
            target_seconds=target_seconds,
            context_seconds=context_seconds,
            min_strength=min_strength,
            dead_stretches=dead_stretches,
            dead_preset=dead_preset,
        )
    except _EXPECTED as exc:
        raise cli_errors.fail(exc) from None
    if as_json:
        typer.echo(sections.dumps(found))
        return
    total = found["total_seconds"]
    _say(f"[dim]signals: {', '.join(found['signals']['used'])}[/dim]")
    for s in found["sections"]:
        a, b = format_timestamp(s["start"], total), format_timestamp(s["end"], total)
        sig = s["signals"]
        _say(
            f"{s['index']:>2}  {a} - {b}  {s['duration']:g}s  rank {s['rank']}  score {s['score']:g}  "
            f"{sig['words_per_minute']} wpm  [bold]{escape(s['title_hint'])}[/bold]"
        )
    _say(f"[dim]{len(found['sections'])} sections[/dim]")
    for note in found["notes"]:
        _say(f"[yellow]note:[/yellow] {escape(note)}")
    for item in found["signals"]["missing"]:
        _say(f"[yellow]{item['signal']}:[/yellow] {escape(item['how'])}")


def register(app: typer.Typer) -> None:
    app.command("sections")(sections_cmd)
