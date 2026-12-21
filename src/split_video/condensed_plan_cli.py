"""`split-video condense`: a condensed edit plan from chosen keep spans, with a dry-run report (`condensed_plan.py`).

`condense TARGET --keep 2:00-5:30 --keep 40:00-44:10 --target-length 15:00 --project reel` reports what the cut would
keep, drop and cut as dead time against the target length and writes nothing; `--apply` then creates the timeline.
`--keep-file` reads the spans from JSON (a list of `{start, end}`, or an object with `candidates` or `spans`, so a
`highlights --json` result works as it is; `-` is stdin). `--json` prints the same JSON as the API and the MCP tool.
Over or under the target is a warning (exit 0); nothing left to keep exits 1 with code `plan.empty`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.markup import escape

from split_video import cli_errors, condensed_plan, dead_stretches, edit_plan
from split_video import project as project_module
from split_video.errors import RevisionConflictError
from split_video.local_media_store import LocalMediaStore
from split_video.local_store import LocalProjectStore
from split_video.media_store import MediaError
from split_video.timefmt import format_timestamp, parse_time
from split_video.timeline import TimelineError
from split_video.transcribe_cli import _asset_id, _Json, _Root, _Target

console = Console()

_EXPECTED = (
    condensed_plan.CondensedPlanError,
    dead_stretches.DeadStretchError,
    TimelineError,
    MediaError,
    RevisionConflictError,
)


def _time(text: str, what: str) -> float:
    try:
        return parse_time(text)
    except ValueError as exc:
        raise typer.BadParameter(f"{what}: {exc}") from None


def _pair(text: str) -> dict[str, float]:
    start, sep, end = text.partition("-")
    if not sep:
        raise typer.BadParameter(f"{text!r} must look like START-END, for instance 2:00-5:30")
    return {"start": _time(start, text), "end": _time(end, text)}


def _spans_file(path: str, keys: tuple[str, ...]) -> list[dict[str, Any]]:
    try:
        doc = json.loads(cli_errors.json_input_text(path))
    except OSError as exc:
        raise typer.BadParameter(f"can't read {path}: {exc.strerror or exc}") from None
    except json.JSONDecodeError as exc:
        raise typer.BadParameter(f"{path} is not valid JSON: {exc}") from None
    if isinstance(doc, dict):
        doc = next((doc[k] for k in keys if isinstance(doc.get(k), list)), None)
    if not isinstance(doc, list):
        raise typer.BadParameter(f"{path} must hold a list of {{start, end}} spans (or an object with {keys[0]})")
    return doc


def _join(text: str) -> dict[str, Any]:
    at, _, rest = text.partition(":")
    style, _, seconds = rest.partition(":")
    if not at.isdigit() or not style:
        raise typer.BadParameter(f"{text!r} must look like SPAN:cut or SPAN:crossfade[:SECONDS], for instance 3:cut")
    try:
        return {"at": int(at), "transition": style, **({"duration": float(seconds)} if seconds else {})}
    except ValueError:
        raise typer.BadParameter(f"{text!r}: the crossfade length must be a number of seconds") from None


def condense_cmd(
    target: str = _Target,
    root: Path = _Root,
    keep: list[str] = typer.Option([], "--keep", help="A span to keep, START-END (seconds or 1:23:45). Repeatable."),
    keep_file: str | None = typer.Option(
        None, "--keep-file", help="JSON spans to keep (inline, a file, or - for stdin)."
    ),
    target_length: str = typer.Option(..., "--target-length", help="The length to aim for (seconds or 15:00)."),
    project: str | None = typer.Option(None, "--project", help="Name of the timeline project to create."),
    video: str | None = typer.Option(
        None,
        "--video",
        help="Instead of --project: replace this recording's own timeline (the one the editor shows) in one "
        "undoable edit; --base-revision is its revision (compose show --video).",
    ),
    dead: str = typer.Option("cut", "--dead", help="Dead stretches inside the kept spans: cut (default) or keep."),
    dead_file: str | None = typer.Option(
        None,
        "--dead-file",
        help="JSON dead stretches to use instead of looking them up (inline, a file, or - for stdin).",
    ),
    dead_preset: str = typer.Option(
        dead_stretches.DEFAULT_PRESET, "--dead-preset", help="Preset for the lookup: default, stream, lecture."
    ),
    order: str = typer.Option("source", "--order", help="source (sorted, merged; default) or given."),
    tolerance: float | None = typer.Option(
        None, "--tolerance", min=0, help="Seconds off target that still count as on target (5% of the target)."
    ),
    mode: str = typer.Option("create", "--mode", help="create (default) or replace."),
    base_revision: int | None = typer.Option(None, "--base-revision", min=0, help="Revision a replace is based on."),
    replace_unconditionally: bool = typer.Option(
        False, "--replace-unconditionally", help="Replace whatever is stored."
    ),
    transition: str = typer.Option("cut", "--transition", help="How the spans join: cut (default) or crossfade."),
    transition_duration: float = typer.Option(0.5, "--transition-duration", help="Crossfade seconds."),
    join: list[str] = typer.Option(
        [],
        "--join",
        help="Override one join: SPAN:cut or SPAN:crossfade[:SECONDS], the join before span SPAN of the report "
        "(from 1). Repeatable.",
    ),
    trim_silences: bool = typer.Option(
        False,
        "--trim-silences",
        help="Also trim the stored silences (as cleanup does) and report the length after trimming against the target.",
    ),
    min_silence: float | None = typer.Option(
        None, "--min-silence", help="With --trim-silences: silences this long or longer are cut (default 1.0)."
    ),
    silence_keep: float | None = typer.Option(
        None, "--silence-keep", help="With --trim-silences: seconds of a cut silence kept each side (default 0.25)."
    ),
    apply: bool = typer.Option(False, "--apply", help="Create the timeline. Without it nothing is written."),
    as_json: bool = _Json,
) -> None:
    """Build a condensed edit plan from the spans to keep and report it against a target length (a dry run)."""
    if (project is None) == (video is None):
        raise typer.BadParameter("give exactly one of --project and --video")
    if (min_silence is not None or silence_keep is not None) and not trim_silences:
        raise typer.BadParameter("--min-silence and --silence-keep need --trim-silences")
    silences = (
        {k: v for k, v in (("min_silence", min_silence), ("keep", silence_keep)) if v is not None}
        if trim_silences
        else None
    )
    media = LocalMediaStore(root.resolve())
    spans = [_pair(k) for k in keep]
    if keep_file is not None:
        spans += _spans_file(keep_file, ("candidates", "spans", "keep"))
    given = None if dead_file is None else _spans_file(dead_file, ("spans", "dead_stretches"))
    store = LocalProjectStore(root.resolve())
    try:
        ops_target = (
            None if video is None else project_module.video_ops_target(store, media, media.resolve_user_path(video))
        )
        result = condensed_plan.build_condensed_plan(
            media,
            store,
            _asset_id(media, target),
            spans,
            _time(target_length, "--target-length"),
            project,
            dead_mode=dead,
            dead_stretches=given,
            dead_preset=dead_preset,
            order=order,
            tolerance_seconds=tolerance,
            mode=mode,
            base_revision=base_revision,
            replace_unconditionally=replace_unconditionally,
            apply=apply,
            transition=transition,
            transition_duration=transition_duration,
            joins=[_join(j) for j in join],
            silences=silences,
            target=ops_target,
        )
    except edit_plan.PlanInvalidError as exc:
        raise cli_errors.fail(exc, as_json, always_json=True) from None
    except _EXPECTED as exc:
        raise cli_errors.fail(exc, as_json) from None
    if as_json:
        typer.echo(condensed_plan.dumps(result))
        return
    total = result["totals"]["asset"]
    t, tot = result["target"], result["totals"]
    for s in result["spans"]:
        a, b = format_timestamp(s["source_start"], total), format_timestamp(s["source_end"], total)
        cli_errors.say(
            f"{s['index'] + 1:>3}. {a} - {b}  {s['duration']:g}s  -> {format_timestamp(s['output_start'], total)}"
        )
    cli_errors.say(
        f"[bold]{tot['output']:g} s[/bold] against a {t['seconds']:g} s target ({t['difference']:+g} s, {t['status']}); "
        f"kept {tot['kept']:g}, cut {tot['cut']:g} (dead {tot['cut_dead']:g}, silence {tot['cut_silence']:g}), sped up {tot['sped_up']:g}"
    )
    for w in result["warnings"]:
        cli_errors.say(f"[yellow]warning:[/yellow] {escape(w['message'])}")
    if apply:
        cli_errors.say(
            f"Project {result['project']!r} {result['applied']['action']}, revision {result['applied']['revision']}"
        )
    else:
        cli_errors.say("[dim]dry run: nothing written, add --apply to create the timeline[/dim]")


def register(app: typer.Typer) -> None:
    app.command("condense")(condense_cmd)
