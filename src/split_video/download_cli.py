"""`split-video download-url MEDIA_ID`: a presigned download URL for a finished file (see `downloads.py`).

Prints the same JSON as `GET /api/v1/downloads` and the MCP `get_download_url` tool. The object store comes from the
environment (`SPLIT_VIDEO_S3_*`); on a workspace of local files the command fails with `download.unsupported_backend`
(the file is already on disk). Jobs live in the server, so the CLI takes the file's media id (a render's `output`).
"""

from __future__ import annotations

import json
from pathlib import Path

import typer

from split_video import cli_errors, downloads
from split_video.media_store import MediaError
from split_video.upload_cli import ROOT, open_media


def download_url_cmd(
    media_id: str = typer.Argument(..., help="The file in the workspace, for example a render's output name."),
    filename: str = typer.Option("", "--filename", help="The name to save it as (default: the file's own name)."),
    expires_in: int = typer.Option(
        downloads.DEFAULT_SECONDS, "--expires-in", help="Seconds the URL works (up to 3600)."
    ),
    root: Path = ROOT,
) -> None:
    """Print a short-lived presigned GET for a finished file; fetch it with any HTTP client."""
    try:
        typer.echo(json.dumps(downloads.link(open_media(root), media_id, filename or None, expires_in), indent=2))
    except (MediaError, ValueError) as exc:
        raise cli_errors.fail(exc, True) from None


def register(app: typer.Typer) -> None:
    app.command("download-url")(download_url_cmd)
