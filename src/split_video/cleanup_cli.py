"""`split-video cleanup-candidates` and `split-video apply-cleanup`: filler words, repeats, false starts and silences
(see `speech_cleanup.py`, docs/cleanup.md).

`cleanup-candidates TARGET` lists what could be cut from TARGET's stored transcript, as the same JSON as the API and the
MCP tool (`--json`). `apply-cleanup PROJECT --selection FILE` applies the candidates that were kept (a JSON file with the
candidates list, or the whole candidates answer) and, with `--silences`, the silences too, as ONE edit: one revision, one
undo step. `--dry-run` writes nothing and prints what would go and the seconds saved; `--base-revision N` exits with code
3 when the project has moved on.
"""

from __future__ import annotations

import json
from pathlib import Path

import typer
from rich.console import Console
from rich.markup import escape

from split_video import cli_errors, edit_ops, speech_cleanup, transcript_search
from split_video.compose_cli import _fail as compose_fail
from split_video.local_media_store import LocalMediaStore
from split_video.local_store import LocalProjectStore
from split_video.plan_cli import _read
from split_video.timefmt import format_timestamp
from split_video.timeline import TimelineError
from split_video.transcribe_cli import _asset_id

console = Console()
error_console = Console(stderr=True)

_Root = typer.Option(Path("."), "--root", exists=True, file_okay=False, help="The workspace folder (the media root).")


def cleanup_candidates_cmd(
    target: str = typer.Argument(..., help="A media file under --root, or an asset id (a_..., see `library list`)."),
    root: Path = _Root,
    filler: list[str] = typer.Option(
        [], "--filler", help="Replace the default hesitation list (um, uh, er, ah, hmm, ...); repeat for several."
    ),
    contextual: list[str] = typer.Option(
        [], "--contextual", help="Replace the contextual fillers (you know, like); repeat for several."
    ),
    kind: list[str] = typer.Option([], "--kind", help="Only this kind (filler, repeat, false_start); repeat."),
    min_probability: float = typer.Option(
        speech_cleanup.DEFAULT_MIN_PROBABILITY, "--min-probability", help="Never flag a word below this probability."
    ),
    min_confidence: float = typer.Option(
        speech_cleanup.DEFAULT_MIN_CONFIDENCE, "--min-confidence", help="Leave out candidates below this confidence."
    ),
    pause: float = typer.Option(
        speech_cleanup.DEFAULT_PAUSE, "--pause", help="Pause (s) on both sides that sets a contextual filler apart."
    ),
    restart_pause: float = typer.Option(
        speech_cleanup.DEFAULT_RESTART_PAUSE, "--restart-pause", help="Pause (s) between a false start and its restart."
    ),
    start: float | None = typer.Option(None, "--start", help="Only candidates from this second."),
    end: float | None = typer.Option(None, "--end", help="Only candidates up to this second."),
    as_json: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """List filler words, repeated words and false starts in TARGET's stored transcript. Changes nothing."""
    media = LocalMediaStore(root.resolve())
    try:
        found = speech_cleanup.find_candidates(
            media,
            _asset_id(media, target),
            fillers=filler or None,
            contextual=contextual or None,
            min_probability=min_probability,
            min_confidence=min_confidence,
            pause=pause,
            restart_pause=restart_pause,
            kinds=kind or None,
            start=start,
            end=end,
        )
    except (TimelineError, transcript_search.TranscriptNotFoundError, transcript_search.TranscriptQueryError) as exc:
        raise cli_errors.fail(exc) from None
    if as_json:
        typer.echo(json.dumps(found, indent=2))
        return
    for c in found["candidates"]:
        stamp = format_timestamp(c["start"], c["end"])
        console.print(
            f"[dim]{stamp}[/dim]  {c['kind']:<11} {c['confidence']:.2f}  {escape(c['context_before'])} "
            f"[bold]{escape(c['text'])}[/bold] {escape(c['context_after'])}",
            highlight=False,
        )
    console.print(f"[dim]{found['count']} candidates: {found['counts']}[/dim]")
    for note in found["notes"]:
        console.print(f"[yellow]note:[/yellow] {escape(note)}", highlight=False)


def apply_cleanup_cmd(
    project_name: str = typer.Argument(..., metavar="PROJECT", help="The timeline project to clean up."),
    root: Path = _Root,
    selection: str = typer.Option(
        "",
        "--selection",
        help="The candidates to remove: inline JSON, a JSON file or - for stdin holding the candidates list or the whole "
        "`cleanup-candidates --json` answer.",
    ),
    silences: bool = typer.Option(False, "--silences", help="Also cut the stored silences."),
    min_silence: float | None = typer.Option(
        None, "--min-silence", help="With --silences: shortest silence to cut (s)."
    ),
    keep: float | None = typer.Option(None, "--keep", help="With --silences: seconds kept on each side of a cut."),
    asset: str | None = typer.Option(None, "--asset", help="Whose transcript the selection is in."),
    pad: float | None = typer.Option(None, "--pad", help="Seconds added to each side of a word cut."),
    base_revision: int | None = typer.Option(
        None, "--base-revision", min=0, help="The revision the review was made against; a stale one exits with code 3."
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Describe what would go without writing anything."),
    as_json: bool = typer.Option(False, "--json", help="Print machine-readable JSON."),
) -> None:
    """Remove the reviewed fillers / false starts and (with --silences) the silences, as one undoable edit."""
    kept = None
    if selection:
        loaded = _read(selection)
        kept = loaded.get("candidates") if isinstance(loaded, dict) else loaded
        if not isinstance(kept, list):
            raise typer.BadParameter("--selection must hold a list of candidates or a candidates answer")
    settings = None
    if silences:
        settings = {k: v for k, v in (("min_silence", min_silence), ("keep", keep)) if v is not None}
    elif min_silence is not None or keep is not None:
        raise typer.BadParameter("--min-silence and --keep need --silences")
    root = root.resolve()
    media = LocalMediaStore(root)
    store = LocalProjectStore(root)
    try:
        result = speech_cleanup.apply_cleanup(
            media,
            store,
            project_name,
            kept,
            settings,
            asset=asset,
            pad=pad,
            dry_run=dry_run,
            base_revision=base_revision,
        )
    except edit_ops.OpsInvalidError as exc:
        raise cli_errors.fail(exc, as_json, always_json=True) from None
    except transcript_search.TranscriptQueryError as exc:
        raise cli_errors.fail(exc, as_json) from None
    except TimelineError as exc:
        raise compose_fail(exc, as_json)
    if as_json:
        typer.echo(json.dumps(result, indent=2))
        return
    c = result["cleanup"]
    label = "would save" if dry_run else "saved"
    console.print(
        f"Project {result['project']!r}: {label} {c['output_seconds_saved']:g}s "
        f"({c['duration_before']:g}s to {c['duration_after']:g}s), revision {result['revision']}",
        highlight=False,
    )
    for w in c["warnings"]:
        error_console.print(f"[yellow]warning:[/yellow] {escape(w['message'])}", highlight=False)


def register(app: typer.Typer) -> None:
    app.command("cleanup-candidates")(cleanup_candidates_cmd)
    app.command("apply-cleanup")(apply_cleanup_cmd)
