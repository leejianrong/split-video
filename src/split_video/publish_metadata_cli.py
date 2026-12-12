"""`split-video publish-metadata`: read or write the title, description and tags a recording is published with
(`publish_metadata.py`).

`publish-metadata TARGET` prints the stored metadata and its revision; with `--title`, `--description`, `--tags a,b`
and/or `--chapters-timeline NAME` (`--no-chapters` clears it) it writes those fields and keeps the rest.
`--base-revision` guards the write (a stale one exits with code 3); `--json` prints the same JSON as the API and the MCP
tools. It is stored in a sidecar beside the video and calls no platform.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.markup import escape

from split_video import publish_metadata
from split_video.compose_cli import _fail
from split_video.local_media_store import LocalMediaStore
from split_video.media_store import MediaError
from split_video.timeline import TimelineError
from split_video.transcribe_cli import _asset_id, _Json, _Root, _Target

console = Console()


def _say(text: str) -> None:
    console.print(text, highlight=False, soft_wrap=True)


def publish_metadata_cmd(
    target: str = _Target,
    title: str | None = typer.Option(None, "--title", help="Set the title."),
    description: str | None = typer.Option(None, "--description", help="Set the description."),
    tags: str | None = typer.Option(None, "--tags", help="Set the tags, comma separated ('' for none)."),
    chapters_timeline: str | None = typer.Option(
        None, "--chapters-timeline", help="Publish the chapters of this timeline project with it."
    ),
    no_chapters: bool = typer.Option(False, "--no-chapters", help="Clear the chapters reference."),
    base_revision: int | None = typer.Option(
        None, "--base-revision", min=0, help="The document's revision; a stale one exits with code 3."
    ),
    root: Path = _Root,
    as_json: bool = _Json,
) -> None:
    """Show or set the publish metadata (title, description, tags) of TARGET."""
    media = LocalMediaStore(root.resolve())
    changes: dict[str, Any] = {}
    if title is not None:
        changes["title"] = title
    if description is not None:
        changes["description"] = description
    if tags is not None:
        changes["tags"] = [t.strip() for t in tags.split(",") if t.strip()]
    if chapters_timeline is not None and no_chapters:
        raise typer.BadParameter("--chapters-timeline and --no-chapters exclude each other")
    if chapters_timeline is not None:
        changes["chapters"] = {"timeline": chapters_timeline}
    elif no_chapters:
        changes["chapters"] = None
    try:
        asset_id = _asset_id(media, target)
        if changes:
            doc = publish_metadata.set_metadata(media, asset_id, changes, base_revision=base_revision)
        else:
            doc = publish_metadata.load(media, asset_id)
    except (TimelineError, MediaError) as exc:
        raise _fail(exc, as_json)
    if as_json:
        typer.echo(json.dumps(doc, indent=2))
        return
    meta = doc["metadata"]
    _say(f"[dim]revision {doc['revision']}[/dim]")
    _say(f"title: {escape(meta['title']) or '(none)'}")
    _say(f"tags: {escape(', '.join(meta['tags'])) or '(none)'}")
    _say(f"chapters: {escape(meta['chapters']['timeline']) if meta['chapters'] else '(none)'}")
    _say(f"description:\n{escape(meta['description']) or '(none)'}")


def register(app: typer.Typer) -> None:
    app.command("publish-metadata")(publish_metadata_cmd)
