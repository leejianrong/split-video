"""`split-video upload`: resumable upload to the object store, from the command line (see `resumable_upload.py`).

Every command prints the same JSON as `POST /api/v1/uploads...` and the MCP `*_upload` tools. `start`, `status`,
`parts`, `complete` and `abort` are the steps for a caller that sends the bytes itself; `put FILE` does all of them for
a local file, sending only the parts the store does not have yet, so running it again resumes an interrupted upload.

The object store comes from the environment (`SPLIT_VIDEO_S3_*`, docs/hosted/storage-backends.md); on a workspace of
local files these commands fail with `upload.unsupported_backend`.
"""

from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import typer

from split_video import cli_errors, resumable_upload
from split_video.local_media_store import LocalMediaStore
from split_video.media_import import ImportError_
from split_video.media_store import MediaStore

upload_app = typer.Typer(help="Resumable upload straight to the object store (hosted workspaces).")

ROOT = typer.Option(Path("."), "--root", help="The workspace folder (only used when no object store is configured).")
SEND_ATTEMPTS = 3
SEND_TIMEOUT_SECONDS = 600


def open_media(root: Path) -> MediaStore:
    """The object store named by `SPLIT_VIDEO_S3_BUCKET` and friends, else local files under `root`."""
    import os

    if os.environ.get("SPLIT_VIDEO_S3_BUCKET"):
        from split_video.s3_media_store import S3Config, S3MediaStore

        return S3MediaStore.from_config(S3Config.from_env())
    return LocalMediaStore(root.resolve())


def _show(payload: dict[str, Any]) -> None:
    typer.echo(json.dumps(payload, indent=2))


def _run(root: Path, step, *args: Any) -> dict[str, Any]:
    try:
        return step(open_media(root), *args)
    except ImportError_ as exc:
        raise cli_errors.fail(exc, True) from None


@upload_app.command("start")
def start_cmd(
    name: str = typer.Argument(..., help="The file name, for example gig.mp4."),
    size: int = typer.Option(..., "--size", help="The file's size in bytes."),
    sha256: str = typer.Option(..., "--sha256", help="The SHA-256 of the whole file (64 hex digits)."),
    folder: str = typer.Option("", "--folder", help="The workspace folder to put it in."),
    root: Path = ROOT,
) -> None:
    """Start an upload (or learn that this exact file is already stored)."""
    _show(_run(root, resumable_upload.start, name, size, sha256, folder))


@upload_app.command("status")
def status_cmd(upload_id: str = typer.Argument(...), root: Path = ROOT) -> None:
    """Show an upload's state and the parts already stored."""
    _show(_run(root, resumable_upload.status, upload_id))


@upload_app.command("parts")
def parts_cmd(
    upload_id: str = typer.Argument(...),
    part: list[int] = typer.Option(..., "--part", help="A part number to get a URL for (repeat for several)."),
    root: Path = ROOT,
) -> None:
    """Print presigned PUT requests for some parts."""
    _show(_run(root, resumable_upload.part_urls, upload_id, part))


@upload_app.command("complete")
def complete_cmd(upload_id: str = typer.Argument(...), root: Path = ROOT) -> None:
    """Join the parts and accept the file (size, SHA-256 and limits are checked)."""
    _show(_run(root, resumable_upload.complete, upload_id))


@upload_app.command("abort")
def abort_cmd(upload_id: str = typer.Argument(...), root: Path = ROOT) -> None:
    """Drop an unfinished upload and its stored parts."""
    _show(_run(root, resumable_upload.abort, upload_id))


def _sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(8 * 1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _send(path: Path, offset: int, part: dict[str, Any]) -> None:
    """PUT one part's bytes to its presigned URL, retrying a failed attempt."""
    with path.open("rb") as f:
        f.seek(offset)
        body = f.read(part["size"])
    last: Exception | None = None
    for _ in range(SEND_ATTEMPTS):
        request = urllib.request.Request(
            part["url"],
            data=body,
            method=part["method"],
            headers={"Content-Type": "application/octet-stream", **part["headers"]},
        )
        try:
            with urllib.request.urlopen(request, timeout=SEND_TIMEOUT_SECONDS):
                return
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            last = exc
    raise typer.BadParameter(f"part {part['part_number']} could not be sent: {last}")


@upload_app.command("put")
def put_cmd(
    file: Path = typer.Argument(..., exists=True, dir_okay=False, help="The file to upload."),
    folder: str = typer.Option("", "--folder", help="The workspace folder to put it in."),
    resume: str = typer.Option("", "--resume", help="Continue this upload id instead of starting one."),
    root: Path = ROOT,
) -> None:
    """Upload FILE: start (or resume), send the missing parts straight to the store, complete. Prints the final state."""
    media = open_media(root)
    try:
        if resume:
            state = resumable_upload.status(media, resume)
        else:
            state = resumable_upload.start(media, file.name, file.stat().st_size, _sha256_of(file), folder)
        if state["status"] == "uploading":
            have = {p["part_number"] for p in state["parts_uploaded"]}
            todo = [n for n in range(1, state["part_count"] + 1) if n not in have]
            for number in todo:  # one batch of URLs at a time so none expires before it is used
                issued = resumable_upload.part_urls(media, state["upload_id"], [number])["parts"][0]
                _send(file, (number - 1) * state["part_size"], issued)
            state = resumable_upload.complete(media, state["upload_id"])
    except ImportError_ as exc:
        raise cli_errors.fail(exc, True) from None
    _show(state)


def register(app: typer.Typer) -> None:
    app.add_typer(upload_app, name="upload")
