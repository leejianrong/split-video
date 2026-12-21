"""`split-video highlights-video`: plan, cleanup, chapters, render and shorts from the spans you chose, in one command
(`highlights_video.py`).

`highlights-video TARGET --project talk-cut --keep 2:00-5:30 --keep 40:00-44:10 --target-length 15:00 --chapter
0:00=Intro --chapter 2:00=Setup` prints the plan against the target after trimming and cleanup, the chapter list with
YouTube's problems and the shorts layout, and writes and renders nothing. `--apply` creates the timeline, applies the
cleanup and chapters, renders the long-form file and the shorts and waits for them. It stops (exit 1, nothing written)
when the chapters have problems. `--json` prints the same JSON as the API and the MCP tool; there the render batches
are the finished ones, where the API and MCP return their ids to poll.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import typer
from rich.markup import escape

from split_video import cli_errors, condensed_plan, dead_stretches, edit_ops, edit_plan, highlights_video, render_queue
from split_video.compose_cli import _camera_option, _wait_and_report
from split_video.condensed_plan_cli import _pair, _spans_file, _time
from split_video.errors import ProjectError, RevisionConflictError
from split_video.jobs import (
    RENDER,
    InProcessJobQueue,
    check_render_concurrency,
    render_concurrency_from_env,
)
from split_video.local_media_store import LocalMediaStore
from split_video.local_store import LocalProjectStore
from split_video.media_store import MediaError
from split_video.timefmt import format_timestamp
from split_video.timeline import TimelineError
from split_video.transcribe_cli import _asset_id, _Json, _Root, _Target

_EXPECTED = (
    highlights_video.HighlightsVideoError,
    condensed_plan.CondensedPlanError,
    dead_stretches.DeadStretchError,
    TimelineError,
    ProjectError,
    MediaError,
    RevisionConflictError,
    render_queue.RenderQueueError,
)


def _json_option(value: str | None, what: str) -> Any:
    if value is None:
        return None
    try:
        return json.loads(cli_errors.json_input_text(value))
    except OSError as exc:
        raise typer.BadParameter(f"can't read {value}: {exc.strerror or exc}") from None
    except json.JSONDecodeError as exc:
        raise typer.BadParameter(f"{what} is not valid JSON: {exc}") from None


def _chapter(text: str) -> dict[str, Any]:
    at, sep, title = text.partition("=")
    if not sep or not title.strip():
        raise typer.BadParameter(f"{text!r} must look like TIME=TITLE, for instance 12:30=Setting up")
    return {"source_at": _time(at, text), "title": title.strip()}


def highlights_video_cmd(
    target: str = _Target,
    root: Path = _Root,
    project: str = typer.Option(..., "--project", help="Name of the timeline project to create."),
    keep: list[str] = typer.Option([], "--keep", help="A span to keep, START-END (seconds or 1:23:45). Repeatable."),
    keep_file: str | None = typer.Option(None, "--keep-file", help="JSON spans to keep (inline, a file, or -)."),
    target_length: str = typer.Option(..., "--target-length", help="The length to aim for (seconds or 15:00)."),
    trim_silences: bool = typer.Option(False, "--trim-silences", help="Trim the stored silences, sized into the plan."),
    min_silence: float | None = typer.Option(None, "--min-silence", help="With --trim-silences: default 1.0."),
    silence_keep: float | None = typer.Option(None, "--silence-keep", help="With --trim-silences: default 0.25."),
    cleanup_file: str | None = typer.Option(
        None, "--cleanup", help="JSON cleanup candidates you kept (find_cleanup_candidates entries)."
    ),
    chapter: list[str] = typer.Option(
        [], "--chapter", help="A chapter, TIME=TITLE, TIME a moment of the recording. Repeatable."
    ),
    chapters_file: str | None = typer.Option(None, "--chapters", help="JSON chapters [{source_at, title}]."),
    intro_title: str | None = typer.Option(None, "--intro-title", help="Title for a chapter at 0:00 if none is."),
    clips_file: str | None = typer.Option(None, "--clips", help="JSON shorts [{start, end, title}] (find_clips)."),
    camera_region: str | None = typer.Option(None, "--camera-region", help="Shorts: the camera tile, x,y,w,h."),
    camera_corner: str | None = typer.Option(None, "--camera-corner", help="Shorts: hint for the detection."),
    camera_width: float | None = typer.Option(None, "--camera-width", help="Shorts: hint, share of the frame."),
    no_camera: bool = typer.Option(False, "--no-camera", help="Shorts: centre crop, no camera detection."),
    render: str | None = typer.Option(
        None, "--render", help="JSON render options of the long-form file (output, preset, captions, ...)."
    ),
    shorts: str | None = typer.Option(
        None, "--shorts", help="JSON render options of the shorts (output_dir, preset, captions, ...)."
    ),
    dead: str = typer.Option("cut", "--dead", help="Dead stretches inside the kept spans: cut or keep."),
    dead_preset: str = typer.Option(dead_stretches.DEFAULT_PRESET, "--dead-preset", help="default, stream, lecture."),
    tolerance: float | None = typer.Option(None, "--tolerance", min=0, help="Seconds off target that count as on."),
    mode: str = typer.Option("create", "--mode", help="create (default) or replace."),
    base_revision: int | None = typer.Option(None, "--base-revision", min=0, help="Revision a replace is based on."),
    replace_unconditionally: bool = typer.Option(False, "--replace-unconditionally", help="Replace what is stored."),
    apply: bool = typer.Option(
        False, "--apply", help="Create the timeline, render and cut the shorts. Without it nothing is written."
    ),
    concurrency: int | None = typer.Option(None, "--concurrency", help="Renders at once (default 2)."),
    as_json: bool = _Json,
) -> None:
    """Plan, clean up, chapter, render and cut shorts from the spans you chose (a dry run unless --apply)."""
    if (min_silence is not None or silence_keep is not None) and not trim_silences:
        raise typer.BadParameter("--min-silence and --silence-keep need --trim-silences")
    try:
        camera = _camera_option(camera_region, camera_corner, camera_width, no_camera)
        limit = render_concurrency_from_env() if concurrency is None else check_render_concurrency(concurrency)
    except ValueError as exc:
        raise cli_errors.fail(TimelineError(str(exc)), as_json) from None
    silences = (
        {k: v for k, v in (("min_silence", min_silence), ("keep", silence_keep)) if v is not None}
        if trim_silences
        else None
    )
    spans = [_pair(k) for k in keep]
    if keep_file is not None:
        spans += _spans_file(keep_file, ("candidates", "spans", "keep"))
    chapters = [_chapter(c) for c in chapter]
    if chapters_file is not None:
        chapters += _json_option(chapters_file, "--chapters")
    cleanup = _json_option(cleanup_file, "--cleanup")
    if isinstance(cleanup, dict):
        cleanup = cleanup.get("candidates", cleanup.get("selection"))
    clips = _json_option(clips_file, "--clips")
    if isinstance(clips, dict):
        clips = clips.get("clips")
    root = root.resolve()
    jobs = InProcessJobQueue(max_workers=limit, kind_limits={RENDER: limit})
    try:
        media = LocalMediaStore(root)
        result = highlights_video.highlights_video(
            media,
            LocalProjectStore(root),
            jobs,
            _asset_id(media, target),
            spans,
            _time(target_length, "--target-length"),
            project,
            silences=silences,
            cleanup=cleanup,
            chapters=chapters or None,
            intro_title=intro_title,
            clips=clips,
            camera=camera,
            render=_json_option(render, "--render"),
            shorts=_json_option(shorts, "--shorts"),
            dead_mode=dead,
            dead_preset=dead_preset,
            tolerance_seconds=tolerance,
            mode=mode,
            base_revision=base_revision,
            replace_unconditionally=replace_unconditionally,
            dry_run=not apply,
        )
        for key in ("render", "shorts_batch"):  # the CLI waits, so what it prints is the finished batch
            if result[key] is not None:
                result[key] = {**result[key], **_wait_and_report(jobs, result[key], as_json)}
    except edit_plan.PlanInvalidError as exc:
        raise cli_errors.fail(exc, as_json, always_json=True) from None
    except edit_ops.OpsInvalidError as exc:
        raise cli_errors.fail(exc, as_json, always_json=True) from None
    except _EXPECTED as exc:
        raise cli_errors.fail(exc, as_json) from None
    finally:
        jobs.shutdown()
    if as_json:
        typer.echo(highlights_video.dumps(result))
    else:
        _print(result)
    if result["stopped"] is not None and apply:  # a dry run only reports that applying would stop
        raise typer.Exit(code=1)


def _print(result: dict[str, Any]) -> None:
    d, total = result["duration"], result["plan"]["totals"]["asset"]
    for s in result["plan"]["spans"]:
        a, b = format_timestamp(s["source_start"], total), format_timestamp(s["source_end"], total)
        cli_errors.say(f"{s['index'] + 1:>3}. {a} - {b}  {s['duration']:g}s")
    cli_errors.say(
        f"[bold]{d['after_cleanup']:g} s[/bold] against a {d['target']:g} s target "
        f"({d['difference']:+g} s, {d['status']}); planned {d['planned']:g} s before cleanup"
    )
    if result["cleanup"]:
        cli_errors.say(f"cleanup saves {result['cleanup']['output_seconds_saved']:g} s")
    if result["chapters"]:
        cli_errors.say(escape(result["chapters"]["text"]))
        for p in result["chapters"]["problems"]:
            cli_errors.say(f"[red]chapter problem:[/red] {escape(p['message'])}")
    if result["shorts"]:
        cli_errors.say(f"shorts: {len(result['shorts']['clips'])} clips, layout {result['shorts']['layout']}")
    for w in result["warnings"] + (result["shorts"] or {}).get("warnings", []):
        cli_errors.say(f"[yellow]warning:[/yellow] {escape(w['message'])}")
    if result["stopped"]:
        cli_errors.say(f"[red]stopped:[/red] {escape(result['stopped']['message'])}")
        cli_errors.say(f"[yellow]Fix:[/yellow] {escape(result['stopped']['fix'])}")
    else:
        cli_errors.say(f"[dim]{escape(result['next'])}[/dim]")
    for key in ("render", "shorts_batch"):
        batch = result[key]
        if batch:
            states = ", ".join(f"{j['output']}: {j['state']}" for j in batch["jobs"])
            cli_errors.say(f"{key}: {states}")


def register(app: typer.Typer) -> None:
    app.command("highlights-video")(highlights_video_cmd)
