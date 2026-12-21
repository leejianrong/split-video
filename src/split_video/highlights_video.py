"""One call for the part of the agent workflow after the topics are chosen: plan, cleanup, chapters, render, shorts (SPL-194).

`highlights_video(media, store, jobs, asset_id, keep, target_seconds, project, ...)` wraps the steps an agent runs by
hand once it has READ the sections and chosen what to keep. It does not choose: `keep` (the spans), the chapter
titles and the clips are the agent's. Every step is the existing engine function, composed here and not
re-implemented:

1. `condensed_plan.build_condensed_plan` with the keep spans, the dead stretches and the optional `silences` trim, so
   the length reported is the length AFTER trimming;
2. `speech_cleanup.apply_cleanup` with the reviewed `cleanup` selection (filler / repeat candidates inside the spans);
3. `edit_ops.apply_ops` with one `add_chapter` per entry of `chapters` (`[{source_at, title}]`, moments of the
   recording: a chapter whose moment was cut slides to the next kept one), then `chapters.export` for YouTube's rules;
4. `render_queue.submit_batch` for the long-form file and `export_modes.submit_export` (mode `clips`) for the shorts,
   stacked screen-over-camera when a camera tile is found or given.

`dry_run` is true by default and writes and renders nothing. The whole pipeline still runs, on a scratch in-memory
store, so the report is exact: the length against the target after trimming and cleanup, the chapter list and the
problems YouTube would ignore it for, and the layout the shorts would get. With `dry_run` false the same steps run on
the real store and both renders are queued; the result carries the `batch_id` of each to poll
(`render_queue_status`, `GET /compose/render-queue/{batch_id}`).

It STOPS instead of rendering when the chapters have problems (a dry run reports the same `stopped`): nothing is written, `stopped` says why and how to fix it
and `applied` is false. Over or under the target is a warning, as for `condensed_plan`.

The result (version 1)
----------------------
    {"version": 1, "asset": "a_...", "project": "talk-cut", "dry_run": true, "applied": false,
     "stopped": null | {"code": "chapters.invalid", "message", "fix"},
     "plan": {the condensed plan report without its `plan` and `applied`: target, totals, spans, dropped, silences,
              dead_stretches, warnings},
     "duration": {"target": 600.0, "tolerance": 30.0, "planned": 612.4, "after_cleanup": 606.0,
                  "difference": 6.0, "status": "on_target"},
     "cleanup": null | {words, silences, source_seconds, output_seconds_saved, duration_before, duration_after, warnings},
     "chapters": null | {"ok", "text", "duration", "chapters": [...], "problems": [...], "dropped": [...],
                         "moments": [{"id", "title", "source_at", "start", "status"}]},
     "shorts": null | {"layout": "stacked" | "crop", "camera", "warnings", "clips": [{start, end, duration, title,
                       output, problem}]},
     "render": null | {the queue_renders batch}, "shorts_batch": null | {the export_project batch},
     "warnings": [...], "next": "what to do now"}
"""

from __future__ import annotations

import json
import math
from typing import Any

from split_video import (
    assets,
    condensed_plan,
    edit_ops,
    export_modes,
    render_queue,
    speech_cleanup,
    timeline_service,
)
from split_video import (
    chapters as chapters_module,
)
from split_video import dead_stretches as dead_module
from split_video.jobs import JobQueue
from split_video.media_store import MediaStore
from split_video.store import InMemoryProjectStore, ProjectStore
from split_video.timefmt import r3

VERSION = 1
RENDER_KEYS = frozenset(render_queue.REQUEST_KEYS - {"project"})
SHORTS_KEYS = frozenset(
    {
        "output_dir",
        "overwrite",
        "width",
        "height",
        "preset",
        "fit",
        "captions",
        "caption_range",
        "caption_font_size",
        "caption_highlight_color",
        "caption_position",
        "caption_tracks",
    }
)


class HighlightsVideoError(ValueError):
    """A bad argument. The message says what is allowed."""


def _options(name: str, value: dict[str, Any] | None, allowed: frozenset[str]) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise HighlightsVideoError(f"{name} must be an object of render options")
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise HighlightsVideoError(
            f"unknown {name} option(s): {', '.join(unknown)}; valid: {', '.join(sorted(allowed))}"
        )
    return dict(value)


def _chapter_ops(entries: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if entries is None:
        return []
    if not isinstance(entries, list):
        raise HighlightsVideoError("chapters must be a list of {source_at, title}")
    ops = []
    for i, entry in enumerate(entries, 1):
        at = entry.get("source_at") if isinstance(entry, dict) else None
        title = entry.get("title") if isinstance(entry, dict) else None
        if isinstance(at, bool) or not isinstance(at, int | float) or not math.isfinite(at) or at < 0:
            raise HighlightsVideoError(
                f"chapter {i}: source_at must be a number of seconds in the recording, 0 or more"
            )
        if not isinstance(title, str) or not title.strip():
            raise HighlightsVideoError(f"chapter {i}: title must be a non-empty string")
        ops.append({"op": "add_chapter", "id": f"ch{i}", "title": title, "source_at": float(at)})
    return ops


def _chapters_report(project: Any, intro_title: str | None) -> dict[str, Any]:
    listing = chapters_module.export(project, intro_title)
    listing["moments"] = [
        {
            "id": r.id,
            "title": r.title,
            "source_at": r3(r.at),
            "start": None if r.start is None else r3(r.start),
            "status": r.status,
        }
        for r in chapters_module.resolve(project)
    ]
    return listing


def _shorts_preview(media: MediaStore, asset: assets.Asset, clips: list[dict[str, Any]], camera: Any) -> dict[str, Any]:
    """What `export_modes` mode `clips` would do for `clips`: the layout and the file each clip becomes."""
    if not isinstance(clips, list) or not clips or not all(isinstance(c, dict) for c in clips):
        raise HighlightsVideoError("clips must be a list of {start, end, title?} spans of the recording")
    if len(clips) > export_modes.MAX_BATCH:
        raise HighlightsVideoError(f"at most {export_modes.MAX_BATCH} clips, got {len(clips)}")
    layout, box, warnings = export_modes.clips_layout(media, asset.id, camera, media.name(asset.path))
    rows = []
    for spec, name in zip(clips, export_modes.clip_names(clips), strict=True):
        a, b = spec.get("start"), spec.get("end")
        ok = all(isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v) for v in (a, b))
        problem = None
        if not ok or a < 0 or b <= a or b > asset.duration + 1e-6:
            problem = f"start and end must satisfy 0 <= start < end <= {asset.duration:g} (the recording's duration)"
        rows.append(
            {
                "start": a,
                "end": b,
                "duration": r3(b - a) if ok else None,
                "title": spec.get("title"),
                "output": name,
                "problem": problem,
            }
        )
    return {"layout": "crop" if layout is None else "stacked", "camera": box, "warnings": warnings, "clips": rows}


def highlights_video(
    media: MediaStore,
    store: ProjectStore,
    jobs: JobQueue,
    asset_id: str,
    keep: list[dict[str, Any]],
    target_seconds: float,
    project: str,
    *,
    silences: dict[str, Any] | None = None,
    cleanup: list[dict[str, Any]] | None = None,
    chapters: list[dict[str, Any]] | None = None,
    intro_title: str | None = None,
    clips: list[dict[str, Any]] | None = None,
    camera: dict[str, Any] | str | None = None,
    render: dict[str, Any] | None = None,
    shorts: dict[str, Any] | None = None,
    dead_mode: str = "cut",
    dead_preset: str = dead_module.DEFAULT_PRESET,
    tolerance_seconds: float | None = None,
    mode: str = "create",
    base_revision: int | None = None,
    replace_unconditionally: bool = False,
    dry_run: bool = True,
    principal: Any = None,
) -> dict[str, Any]:
    """Plan, clean up, chapter, and (unless `dry_run`) render a highlights video and its shorts (see the module
    docstring). `HighlightsVideoError` for bad arguments, and whatever the composed functions raise
    (`CondensedPlanError`, `EmptyPlanError`, `PlanInvalidError`, `OpsInvalidError`, `RevisionConflictError`,
    `ExportError`, `RenderQueueError`) before anything is written."""
    if not isinstance(project, str) or not project.strip():
        raise HighlightsVideoError("project must be the name of the timeline project to create")
    render_options = _options("render", render, RENDER_KEYS)
    short_options = _options("shorts", shorts, SHORTS_KEYS)
    chapter_ops = _chapter_ops(chapters)
    if (camera is not None or shorts) and not clips:
        raise HighlightsVideoError("camera and shorts options need clips: the spans to cut as shorts")
    asset = assets.get_asset(media, asset_id)
    shared: dict[str, Any] = {
        "dead_mode": dead_mode,
        "dead_preset": dead_preset,
        "tolerance_seconds": tolerance_seconds,
        "silences": silences,
    }

    # The plan as it would be made on the real store (this is where a name collision shows), then the whole pipeline
    # on a scratch store so the report, the chapters and the stop are exact without writing anything.
    report = condensed_plan.build_condensed_plan(
        media, store, asset.id, keep, target_seconds, project,
        mode=mode, base_revision=base_revision, replace_unconditionally=replace_unconditionally, **shared,
    )  # fmt: skip
    scratch = InMemoryProjectStore()
    condensed_plan.build_condensed_plan(media, scratch, asset.id, keep, target_seconds, project, apply=True, **shared)
    cleanup_report = None
    if cleanup:
        cleanup_report = speech_cleanup.apply_cleanup(media, scratch, project, cleanup, None)["cleanup"]
    if chapter_ops:
        edit_ops.apply_ops(media, scratch, {"schema_version": 1, "project": project, "ops": chapter_ops})
    finished = timeline_service.load_existing(scratch, project, media)
    listing = _chapters_report(finished, intro_title) if chapter_ops else None
    short_preview = None if not clips else _shorts_preview(media, asset, clips, camera)

    planned = report["totals"]["output"]
    final = finished.duration
    target = report["target"]
    difference = r3(final - target["seconds"])
    status = (
        "on_target" if abs(difference) <= target["tolerance"] else "over_target" if difference > 0 else "under_target"
    )
    warnings = list(report["warnings"])
    if cleanup_report:
        warnings += [{"code": "cleanup.warning", "message": str(w)} for w in cleanup_report.get("warnings", [])]
    if short_preview:
        bad = [c for c in short_preview["clips"] if c["problem"]]
        warnings += [{"code": "shorts.bad_clip", "message": f"{c['output']}: {c['problem']}"} for c in bad]

    stopped = None
    if listing is not None and not listing["ok"]:
        stopped = {
            "code": "chapters.invalid",
            "message": "the chapters break YouTube's rules, so nothing was written or rendered: "
            + "; ".join(p["message"] for p in listing["problems"]),
            "fix": "Change the chapter titles or `source_at` moments, the `keep` spans or `intro_title` (a chapter "
            "at 0:00), then call again; the problems are in `chapters.problems`.",
        }

    result: dict[str, Any] = {
        "version": VERSION,
        "asset": asset.id,
        "project": project,
        "dry_run": dry_run,
        "applied": False,
        "stopped": stopped,
        "plan": {k: v for k, v in report.items() if k not in ("plan", "plan_check", "applied", "dry_run")},
        "duration": {
            "target": target["seconds"],
            "tolerance": target["tolerance"],
            "planned": planned,
            "after_cleanup": r3(final),
            "difference": difference,
            "status": status,
        },
        "cleanup": cleanup_report,
        "chapters": listing,
        "shorts": short_preview,
        "render": None,
        "shorts_batch": None,
        "warnings": warnings,
    }
    if stopped is not None:
        result["next"] = stopped["fix"]
        return result
    if dry_run:
        result["next"] = "Read the plan, the chapters and the shorts layout, then call again with dry_run false."
        return result

    # The same steps on the real store; the scratch run above already proved they are valid.
    condensed_plan.build_condensed_plan(
        media, store, asset.id, keep, target_seconds, project, apply=True,
        mode=mode, base_revision=base_revision, replace_unconditionally=replace_unconditionally, **shared,
    )  # fmt: skip
    if cleanup:
        speech_cleanup.apply_cleanup(media, store, project, cleanup, None)
    if chapter_ops:
        edit_ops.apply_ops(media, store, {"schema_version": 1, "project": project, "ops": chapter_ops})
    result["applied"] = True
    result["render"] = render_queue.submit_batch(
        jobs, store, media, [{"project": project, **render_options}], principal=principal
    )
    if clips:
        options = export_modes.RenderOptions(
            **{k: v for k, v in short_options.items() if k in export_modes.RenderOptions.__dataclass_fields__}
        )
        result["shorts_batch"] = export_modes.submit_export(
            jobs, store, media, "clips",
            video=asset.path, clips=clips, camera=camera, output_dir=short_options.get("output_dir"),
            overwrite=bool(short_options.get("overwrite", False)), options=options, principal=principal,
        )  # fmt: skip
    result["next"] = "Poll render and shorts_batch with render_queue_status until finished."
    return result


def dumps(doc: dict[str, Any]) -> str:
    """The document as the CLI's `--json` prints it: compact JSON."""
    return json.dumps(doc, separators=(",", ":"), ensure_ascii=False)
