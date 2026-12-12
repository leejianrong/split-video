"""`split-video secrets`, `secrets-scan` and `secrets-review`: find and review secrets in a recording
(`secret_scan.py`).

`secrets TARGET` lists the stored findings (`--status flagged|confirmed|dismissed` filters). `secrets-scan TARGET`
scans the stored on-screen text (`ocr`, whose `--interval` is the sampling rate) and transcript (`--source screen`
and/or `--source speech` limit it). `secrets-review TARGET ID... --status confirmed|dismissed|flagged` records a
decision. `--base-revision` guards a write (a stale one exits with code 3); `--json` prints the same JSON as the API and
the MCP tools. No output shows a secret, only a masked preview. This lowers the risk of publishing a secret; it does
not remove it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.markup import escape

from split_video import secret_scan
from split_video.compose_cli import _fail
from split_video.local_media_store import LocalMediaStore
from split_video.media_store import MediaError
from split_video.timeline import TimelineError
from split_video.transcribe_cli import _asset_id, _Json, _Root, _Target

console = Console()
_Base = typer.Option(None, "--base-revision", min=0, help="The document's revision; a stale one exits with code 3.")


def _show(doc: dict[str, Any], as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps(doc, indent=2))
        return
    console.print(f"[dim]revision {doc['revision']}[/dim]", highlight=False)
    for source, state in doc["sources"].items():
        console.print(f"{source}: {state}", highlight=False)
    for f in doc["findings"]:
        console.print(
            f"{f['id']}  {f['status']:<9} {f['source']:<6} {f['start']:.1f}-{f['end']:.1f}s  "
            f"{escape(f['label'])}  {escape(f['preview'])}",
            highlight=False,
            soft_wrap=True,
        )
    if not doc["findings"]:
        console.print("no findings", highlight=False)


def secrets_cmd(
    target: str = _Target,
    status: str | None = typer.Option(None, "--status", help="Only findings with this status."),
    root: Path = _Root,
    as_json: bool = _Json,
) -> None:
    """List the secrets found in TARGET (masked)."""
    media = LocalMediaStore(root.resolve())
    try:
        doc = secret_scan.load(media, _asset_id(media, target), status=status)
    except (TimelineError, MediaError) as exc:
        raise _fail(exc, as_json)
    _show(doc, as_json)


def secrets_scan_cmd(
    target: str = _Target,
    source: list[str] | None = typer.Option(None, "--source", help="screen or speech (repeatable); both by default."),
    base_revision: int | None = _Base,
    root: Path = _Root,
    as_json: bool = _Json,
) -> None:
    """Scan the stored on-screen text and transcript of TARGET for secrets."""
    media = LocalMediaStore(root.resolve())
    try:
        doc = secret_scan.scan(media, _asset_id(media, target), source or None, base_revision=base_revision)
    except (TimelineError, MediaError) as exc:
        raise _fail(exc, as_json)
    _show(doc, as_json)


def secrets_review_cmd(
    target: str = _Target,
    ids: list[str] = typer.Argument(..., help="Finding ids (from `secrets`)."),
    status: str = typer.Option(..., "--status", help="flagged, confirmed or dismissed."),
    base_revision: int | None = _Base,
    root: Path = _Root,
    as_json: bool = _Json,
) -> None:
    """Confirm, dismiss or re-flag findings of TARGET."""
    media = LocalMediaStore(root.resolve())
    try:
        doc = secret_scan.review(media, _asset_id(media, target), ids, status, base_revision=base_revision)
    except (TimelineError, MediaError) as exc:
        raise _fail(exc, as_json)
    _show(doc, as_json)


def register(app: typer.Typer) -> None:
    app.command("secrets")(secrets_cmd)
    app.command("secrets-scan")(secrets_scan_cmd)
    app.command("secrets-review")(secrets_review_cmd)
