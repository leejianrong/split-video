"""`split-video not-speaker`: read or change the time ranges of a recording that are not the speaker (`not_speaker.py`).

`not-speaker TARGET` prints the tagged ranges and the revision. `--span START-END` (repeatable, e.g. `1:02-1:35`; `--label`
names them) REPLACES the list; `--add START-END` adds to what is stored; `--clear`
removes them all. `--base-revision` guards the write (a stale one exits with code 3); `--json` prints the same JSON as the
API and the MCP tools. Stored in a sidecar beside the video.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import typer
from rich.console import Console

from split_video import not_speaker
from split_video.compose_cli import _fail
from split_video.local_media_store import LocalMediaStore
from split_video.media_store import MediaError
from split_video.timefmt import parse_time
from split_video.timeline import TimelineError
from split_video.transcribe_cli import _asset_id, _Json, _Root, _Target

console = Console()


def _range(text: str) -> dict[str, Any]:
    start, sep, end = text.rpartition("-")
    if not sep or not start or not end:
        raise typer.BadParameter(f"{text!r} is not START-END (seconds, mm:ss or hh:mm:ss)")
    try:
        return {"start": parse_time(start), "end": parse_time(end)}
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from None


def not_speaker_cmd(
    target: str = _Target,
    span: list[str] = typer.Option([], "--span", help="START-END to tag; repeat it. REPLACES the stored ranges."),
    add: list[str] = typer.Option([], "--add", help="START-END to tag, added to the stored ranges."),
    label: str = typer.Option("", "--label", help="A label for the ranges given with --span / --add."),
    clear: bool = typer.Option(False, "--clear", help="Remove every tagged range."),
    base_revision: int | None = typer.Option(
        None, "--base-revision", min=0, help="The document's revision; a stale one exits with code 3."
    ),
    root: Path = _Root,
    as_json: bool = _Json,
) -> None:
    """Show or change the not-the-speaker ranges of TARGET (excluded from filler detection and highlight scoring)."""
    if sum(bool(x) for x in (span, add, clear)) > 1:
        raise typer.BadParameter("--span, --add and --clear exclude each other")
    media = LocalMediaStore(root.resolve())
    try:
        asset_id = _asset_id(media, target)
        if span or add or clear:
            new = [{**_range(t), "label": label} for t in span]
            current = not_speaker.load(media, asset_id)
            if add:
                new = [*current["spans"], *({**_range(t), "label": label} for t in add)]
            doc = not_speaker.set_spans(media, asset_id, new, base_revision=base_revision)
        else:
            doc = not_speaker.load(media, asset_id)
    except (TimelineError, MediaError) as exc:
        raise _fail(exc, as_json)
    if as_json:
        typer.echo(json.dumps(doc, indent=2))
        return
    console.print(f"[dim]revision {doc['revision']}[/dim]", highlight=False)
    if not doc["spans"]:
        console.print("no not-speaker ranges", highlight=False)
    for s in doc["spans"]:
        text = f"{s['start']:g} s - {s['end']:g} s"
        console.print(text + (f"  {s['label']}" if s["label"] else ""), highlight=False, markup=False)


def register(app: typer.Typer) -> None:
    app.command("not-speaker")(not_speaker_cmd)
