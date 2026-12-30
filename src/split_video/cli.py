"""Typer CLI: wires flags to the detect -> segment -> extract pipeline."""

from __future__ import annotations

import threading
import webbrowser
from datetime import UTC, datetime
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table
from typer.core import TyperGroup

from split_video import (
    account_cli,
    admin_cli,
    camera_link_cli,
    captions_cli,
    cleanup_cli,
    cli_errors,
    clips_cli,
    compose_cli,
    condensed_plan_cli,
    contact_sheet_cli,
    dead_stretches_cli,
    describe_cli,
    download_cli,
    frames_cli,
    highlight_review_cli,
    highlights_cli,
    highlights_video_cli,
    hosted_cli,
    hosted_db_cli,
    keys_cli,
    library_cli,
    login_cli,
    media_report_cli,
    not_speaker_cli,
    ocr_cli,
    ops_cli,
    plan_cli,
    presets_cli,
    project_cli,
    publish_metadata_cli,
    reframe_cli,
    remote_cli,
    report_cli,
    scenes_cli,
    search_cli,
    secret_scan_cli,
    sections_cli,
    thumbnails_cli,
    time_index_cli,
    transcribe_cli,
    trash_cli,
    upload_cli,
    worker_cli,
)
from split_video.editor.app import create_app
from split_video.editor.auth import TOKEN_ENV, authenticator_from_env
from split_video.editor.schemas import StateParams
from split_video.editor.serve import serve
from split_video.ffmpeg import (
    ExtractError,
    FfmpegNotFoundError,
    ProbeError,
    detect_silence,
    extract_segment,
    probe_duration,
)
from split_video.jobs import MAX_RENDER_CONCURRENCY
from split_video.naming import build_manifest, segment_filename, write_manifest
from split_video.segments import compute_segments
from split_video.timefmt import format_timestamp


class _ReportedGroup(TyperGroup):
    """The root group: a write into a read-only folder from any command is reported like every other failure. With a
    server (`--server`, `SPLIT_VIDEO_SERVER`) a command goes to its remote form (`remote_cli.py`)."""

    def resolve_command(self, ctx, args):  # type: ignore[no-untyped-def]
        chosen = remote_cli.resolve(ctx, list(args), self)
        return chosen if chosen is not None else super().resolve_command(ctx, args)

    def invoke(self, ctx):  # type: ignore[no-untyped-def]
        try:
            return super().invoke(ctx)
        except PermissionError as exc:
            raise cli_errors.fail(exc) from None


app = typer.Typer(add_completion=False, no_args_is_help=True, cls=_ReportedGroup)
console = Console()
error_console = Console(stderr=True)


@app.callback()
def _root(
    server: str | None = typer.Option(
        None,
        "--server",
        envvar=login_cli.SERVER_ENV,
        help="Run the command against this hosted server (for example https://edit.example.com) with the API key that "
        "`split-video login` stored. Only the commands that have a remote form run; see docs/cli.md.",
    ),
    json_errors: bool = typer.Option(
        False,
        "--json-errors",
        help="When a command fails, also print the error as JSON ({code, message, fix, details}) on stdout "
        "(the same as SPLIT_VIDEO_JSON_ERRORS=1; commands with --json do it already). See docs/errors.md.",
    ),
) -> None:
    cli_errors.force_json(json_errors)


@app.command()
def split(
    source: Path = typer.Argument(
        ..., exists=True, dir_okay=False, readable=True, help="Path to the input video/audio file."
    ),
    silence_threshold: str = typer.Option(
        "-35dB",
        "--silence-threshold",
        help="Audio level below which is considered silence (ffmpeg silencedetect noise syntax).",
    ),
    min_silence_duration: float = typer.Option(
        2.0,
        "--min-silence-duration",
        help="Minimum duration (seconds) of a quiet passage to count as a gap between songs.",
    ),
    min_song_length: float = typer.Option(
        30.0,
        "--min-song-length",
        help="Minimum duration (seconds) for a detected segment to be kept as its own song.",
    ),
    silence_padding: float = typer.Option(
        0.15,
        "--silence-padding",
        help="Seconds of near-silence to retain on each side of a cut, to avoid clipping a quiet attack or decay transient.",
    ),
    output_dir: Path | None = typer.Option(
        None,
        "--output-dir",
        help="Directory to write split files and manifest into. [default: '<source_basename>_split/' next to SOURCE]",
    ),
    output_format: str | None = typer.Option(
        None,
        "--format",
        help="Force output container/codec (e.g. 'mp4', 'mkv'). Implies re-encoding.",
    ),
    precise: bool = typer.Option(
        False,
        "--precise/--no-precise",
        help="Re-encode for frame-accurate cuts instead of fast stream copy.",
    ),
    overwrite: bool = typer.Option(
        False, "--overwrite", help="Allow overwriting existing files in the output directory."
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print detected segments; write no files."),
    manifest: bool = typer.Option(True, "--manifest/--no-manifest", help="Write manifest.json alongside output files."),
    verbose: bool = typer.Option(
        False, "--verbose", "-v", help="Show ffmpeg commands and raw silencedetect output for debugging."
    ),
) -> None:
    """Split a long recording of back-to-back songs into individual files by detecting silence gaps."""
    try:
        total_duration = probe_duration(source)
        silences = detect_silence(source, silence_threshold, min_silence_duration)
    except FfmpegNotFoundError as exc:
        raise cli_errors.fail(exc) from None
    except ProbeError as exc:
        raise cli_errors.fail(exc) from None

    if verbose:
        for s in silences:
            console.print(f"[dim]silence: {s.start:.2f}s - {s.end:.2f}s ({s.end - s.start:.2f}s)[/dim]")

    segments = compute_segments(silences, total_duration, min_silence_duration, min_song_length, silence_padding)

    if not silences:
        console.print(
            "[yellow]Warning:[/yellow] no silence detected — treating the whole file as one song. "
            "Try loosening --silence-threshold or --min-silence-duration."
        )

    ext = source.suffix if output_format is None else f".{output_format.lstrip('.')}"
    filenames = [segment_filename(seg.index, len(segments), source.stem, ext) for seg in segments]

    table = Table(title=f"Detected segments ({len(segments)})")
    table.add_column("#", justify="right")
    table.add_column("Start")
    table.add_column("End")
    table.add_column("Duration")
    table.add_column("File")
    for seg, filename in zip(segments, filenames):
        table.add_row(
            str(seg.index),
            format_timestamp(seg.start, total_duration),
            format_timestamp(seg.end, total_duration),
            format_timestamp(seg.duration, total_duration),
            filename,
        )
    console.print(table)

    if dry_run:
        return

    resolved_output_dir = output_dir if output_dir is not None else source.with_name(f"{source.stem}_split")
    resolved_output_dir.mkdir(parents=True, exist_ok=True)

    conflicts = [f for f in filenames if (resolved_output_dir / f).exists()]
    if conflicts and not overwrite:
        error_console.print(
            f"[red]Error:[/red] {len(conflicts)} output file(s) already exist in "
            f"'{resolved_output_dir}' (use --overwrite to replace): {', '.join(conflicts)}"
        )
        raise typer.Exit(code=1)

    for seg, filename in zip(segments, filenames):
        out_path = resolved_output_dir / filename
        if verbose:
            console.print(f"[dim]extracting {filename}: {seg.start:.2f}s -> {seg.end:.2f}s[/dim]")
        try:
            extract_segment(source, seg.start, seg.end, out_path, precise, output_format)
        except ExtractError as exc:
            raise cli_errors.fail(exc) from None

    if manifest:
        manifest_data = build_manifest(
            source_name=source.name,
            segments=segments,
            filenames=filenames,
            parameters={
                "silence_threshold": silence_threshold,
                "min_silence_duration": min_silence_duration,
                "min_song_length": min_song_length,
                "silence_padding": silence_padding,
                "precise": precise,
            },
            generated_at=datetime.now(UTC),
        )
        manifest_path = write_manifest(manifest_data, resolved_output_dir)
        console.print(f"Wrote manifest to '{manifest_path}'")

    console.print(f"[green]Done.[/green] Wrote {len(segments)} file(s) to '{resolved_output_dir}'")


@app.command()
def edit(
    source: Path = typer.Argument(
        Path("."),
        exists=True,
        readable=True,
        help=(
            "Path to a video/audio file to edit directly, or a directory to pick one from "
            "in the browser's file picker. Defaults to the current directory."
        ),
    ),
    host: str = typer.Option(
        "127.0.0.1", "--host", help="Interface to bind the local editor server to (use 0.0.0.0 in Docker)."
    ),
    port: int = typer.Option(8765, "--port", help="Port for the local editor server."),
    silence_threshold: float = typer.Option(-35.0, "--silence-threshold", help="Initial silence threshold in dB."),
    min_silence_duration: float = typer.Option(
        2.0,
        "--min-silence-duration",
        help="Initial minimum duration (seconds) of a quiet passage to count as a gap between songs.",
    ),
    min_song_length: float = typer.Option(
        120.0,
        "--min-song-length",
        help="Initial minimum duration (seconds) for a detected segment to be kept as its own song.",
    ),
    silence_padding: float = typer.Option(
        0.15,
        "--silence-padding",
        help="Initial seconds of near-silence to retain on each side of a cut.",
    ),
    no_browser: bool = typer.Option(
        False, "--no-browser", help="Don't automatically open a browser tab (required inside Docker)."
    ),
    render_concurrency: int | None = typer.Option(
        None,
        "--render-concurrency",
        min=1,
        max=MAX_RENDER_CONCURRENCY,
        help="Renders that run at once (the rest wait in the render queue). Default 2, or SPLIT_VIDEO_RENDER_CONCURRENCY.",
    ),
) -> None:
    """Launch a local browser-based editor for adjusting song split points."""
    defaults = StateParams(
        silence_threshold=silence_threshold,
        min_silence_duration=min_silence_duration,
        min_song_length=min_song_length,
        padding=silence_padding,
    )
    authenticator = authenticator_from_env()
    editor_app = create_app(source, defaults, authenticator=authenticator, render_concurrency=render_concurrency)

    url = f"http://{host}:{port}/"
    if source.is_dir():
        console.print(f"Editor running at [bold]{url}[/bold] — pick a video in the browser. Press Ctrl+C to stop.")
    else:
        console.print(f"Editor running at [bold]{url}[/bold] — press Ctrl+C to stop.")
    if authenticator.required:
        # Never the token itself.
        console.print(f"API token authentication is enabled ({TOKEN_ENV} is set): /api/ needs a bearer token.")
    if not no_browser:
        threading.Timer(1.0, webbrowser.open, args=[url]).start()

    serve(editor_app, host, port)


@app.command("mcp")
def mcp_cmd(
    root: Path = typer.Option(
        Path("."),
        "--root",
        exists=True,
        file_okay=False,
        help="Directory the MCP tools may read and write videos under. Paths outside it are refused.",
    ),
    render_concurrency: int | None = typer.Option(
        None,
        "--render-concurrency",
        min=1,
        max=MAX_RENDER_CONCURRENCY,
        help="Queued renders (queue_renders) that run at once. Default 2, or SPLIT_VIDEO_RENDER_CONCURRENCY.",
    ),
) -> None:
    """Run an MCP server over stdio so an AI agent can inspect, edit and export a video's splits."""
    from split_video.mcp_server import create_server

    create_server(root, render_concurrency=render_concurrency).run("stdio")


@app.command("agent-guide")
def agent_guide_cmd() -> None:
    """Print the agent guide (SKILL.md): how an AI agent drives split-video from a long recording to highlights and shorts."""
    from split_video.agent_guide import guide_text

    typer.echo(guide_text(), nl=False)


project_cli.register(app)
compose_cli.register(app)
app.command("presets")(presets_cli.presets_cmd)
app.command("caption-styles")(captions_cli.caption_styles_cmd)
library_cli.register(app)
transcribe_cli.register(app)
app.command("scenes")(scenes_cli.scenes_cmd)
ocr_cli.register(app)
describe_cli.register(app)
search_cli.register(app)
time_index_cli.register(app)
media_report_cli.register(app)
trash_cli.register(app)
highlights_cli.register(app)
dead_stretches_cli.register(app)
sections_cli.register(app)
clips_cli.register(app)
condensed_plan_cli.register(app)
highlights_video_cli.register(app)
highlight_review_cli.register(app)
publish_metadata_cli.register(app)
not_speaker_cli.register(app)
camera_link_cli.register(app)
secret_scan_cli.register(app)
plan_cli.register(app)
ops_cli.register(app)
cleanup_cli.register(app)
hosted_db_cli.register(app)
worker_cli.register(app)
upload_cli.register(app)
download_cli.register(app)
login_cli.register(app)
hosted_cli.register(app)
keys_cli.register(app)
admin_cli.register(app)
account_cli.register(app)
report_cli.register(app)
app.command("frame")(frames_cli.frame_cmd)
app.command("overlay-region")(reframe_cli.overlay_region_cmd)
app.command("contact-sheet")(contact_sheet_cli.contact_sheet_cmd)
app.command("thumbnails")(thumbnails_cli.thumbnails_cmd)
