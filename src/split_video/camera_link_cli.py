"""`split-video camera-link`: link a separate camera file to a recording, synced by an offset (`camera_link.py`).

`camera-link list VIDEO` shows the links of a recording; `add VIDEO CAMERA` links a camera file (a path under --root or
an asset id) with `--offset SECONDS` or `--estimate` (measured from the sound of both files; refused when too
uncertain); `estimate VIDEO CAMERA` only measures; `offset VIDEO LINK SECONDS` changes it; `remove VIDEO LINK` unlinks.
The linked track follows the main clip through every cut. `--base-revision` guards a write (a stale one exits with
code 3); `--json` prints the same JSON as the API and the MCP tools.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import typer
from rich.console import Console

from split_video import camera_link
from split_video.compose_cli import _fail
from split_video.local_media_store import LocalMediaStore
from split_video.local_store import LocalProjectStore
from split_video.media_store import MediaError
from split_video.timeline import OutsideRootError, SourceNotFoundError, TimelineError
from split_video.transcribe_cli import _asset_id, _Json, _Root

console = Console()
camera_link_app = typer.Typer(
    help="Link a separate camera file to a recording, synced by an offset.", no_args_is_help=True
)

_Video = typer.Argument(..., help="The recording (a path under --root) whose own timeline gets the camera.")
_Camera = typer.Argument(..., help="The camera file: a path under --root, or an asset id (a_..., see `library list`).")
_Base = typer.Option(None, "--base-revision", min=0, help="The timeline's revision; a stale one exits with code 3.")


def _video(media: LocalMediaStore, video: str) -> str:
    try:
        source = media.resolve_user_path(video)
    except MediaError:
        raise OutsideRootError(f"{video} is outside the root directory") from None
    if not media.is_file(source):
        raise SourceNotFoundError(f"video not found: {video}")
    return source


def _show(doc: dict[str, Any], as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps(doc, indent=2))
        return
    console.print(f"[dim]revision {doc['revision']}[/dim]", highlight=False)
    if "estimate" in doc:
        e = doc["estimate"]
        console.print(f"estimated offset {e['offset']:g} s (confidence {e['confidence']:g})", highlight=False)
    if not doc["links"]:
        console.print("no linked camera files", highlight=False)
    for link in doc["links"]:
        console.print(
            f"{link['id']}  camera {link['camera']}  offset {link['offset']:g} s  track {link['track']}",
            highlight=False,
            markup=False,
        )


@camera_link_app.command("list")
def list_cmd(video: str = _Video, root: Path = _Root, as_json: bool = _Json) -> None:
    """Show the camera files linked to VIDEO."""
    media = LocalMediaStore(root.resolve())
    try:
        doc = camera_link.list_links(LocalProjectStore(root.resolve()), media, _video(media, video))
    except (TimelineError, MediaError) as exc:
        raise _fail(exc, as_json)
    _show(doc, as_json)


@camera_link_app.command("add")
def add_cmd(
    video: str = _Video,
    camera: str = _Camera,
    offset: float | None = typer.Option(
        None, "--offset", help="Seconds the camera started after VIDEO (negative: before)."
    ),
    estimate: bool = typer.Option(False, "--estimate", help="Measure the offset from the sound of both files."),
    base_revision: int | None = _Base,
    root: Path = _Root,
    as_json: bool = _Json,
) -> None:
    """Link CAMERA to VIDEO and add its track; the offset is --offset, or --estimate, or 0."""
    media = LocalMediaStore(root.resolve())
    try:
        doc = camera_link.link_camera(
            LocalProjectStore(root.resolve()),
            media,
            _video(media, video),
            _asset_id(media, camera),
            offset=offset,
            estimate=estimate,
            base_revision=base_revision,
        )
    except (TimelineError, MediaError) as exc:
        raise _fail(exc, as_json)
    _show(doc, as_json)


@camera_link_app.command("estimate")
def estimate_cmd(video: str = _Video, camera: str = _Camera, root: Path = _Root, as_json: bool = _Json) -> None:
    """Measure how long after VIDEO the CAMERA file started, from their sound. Writes nothing."""
    media = LocalMediaStore(root.resolve())
    try:
        doc = camera_link.estimate_video_offset(media, _video(media, video), _asset_id(media, camera))
    except (TimelineError, MediaError) as exc:
        raise _fail(exc, as_json)
    if as_json:
        typer.echo(json.dumps(doc, indent=2))
        return
    console.print(f"offset {doc['offset']:g} s, confidence {doc['confidence']:g}", highlight=False)


@camera_link_app.command("offset")
def offset_cmd(
    video: str = _Video,
    link: str = typer.Argument(..., help="The link's id (see `camera-link list`)."),
    seconds: float = typer.Argument(..., help="The new offset in seconds."),
    base_revision: int | None = _Base,
    root: Path = _Root,
    as_json: bool = _Json,
) -> None:
    """Change a link's offset; its camera clips are re-synced."""
    media = LocalMediaStore(root.resolve())
    try:
        doc = camera_link.set_link_offset(
            LocalProjectStore(root.resolve()), media, _video(media, video), link, seconds, base_revision=base_revision
        )
    except (TimelineError, MediaError) as exc:
        raise _fail(exc, as_json)
    _show(doc, as_json)


@camera_link_app.command("remove")
def remove_cmd(
    video: str = _Video,
    link: str = typer.Argument(..., help="The link's id (see `camera-link list`)."),
    base_revision: int | None = _Base,
    root: Path = _Root,
    as_json: bool = _Json,
) -> None:
    """Remove a link and its camera track."""
    media = LocalMediaStore(root.resolve())
    try:
        doc = camera_link.unlink_camera(
            LocalProjectStore(root.resolve()), media, _video(media, video), link, base_revision=base_revision
        )
    except (TimelineError, MediaError) as exc:
        raise _fail(exc, as_json)
    _show(doc, as_json)


def register(app: typer.Typer) -> None:
    app.add_typer(camera_link_app, name="camera-link")
