"""HTTP route for the highlights video: plan, cleanup, chapters, render and shorts in one call (see `highlights_video.py`).

`POST /assets/{id}/highlights-video` takes what the agent chose (`keep` spans, `target_seconds`, the `project` to
create, optional `silences`, `cleanup` selection, `chapters` `[{source_at, title}]`, `clips` and `camera` for shorts, the
`render` options). It is a dry run unless the body says `"dry_run": false`: the answer is the plan against the target
after trimming and cleanup, the chapter list with YouTube's problems and the shorts layout, and nothing is written. With
`dry_run` false it creates the timeline, applies cleanup and chapters, queues the render and the shorts and returns the
batch ids to poll (`GET /compose/render-queue/{batch_id}`). It stops, writing nothing, when the chapters have problems
(`stopped`). The CLI (`highlights-video`) and MCP (`highlights_video`) return the same JSON.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field

from split_video import condensed_plan, edit_ops, edit_plan, highlights_video, transcript_search
from split_video import dead_stretches as dead_module
from split_video.editor.compose import _http as http_error
from split_video.editor.context import RequestContext, make_context_dependency
from split_video.editor.errors import api_error
from split_video.editor.ops import invalid_response as ops_invalid
from split_video.editor.plan import invalid_response as plan_invalid
from split_video.editor.revisions import WRITE_RESPONSES, base_revision
from split_video.errors import ProjectError, RevisionConflictError
from split_video.ffmpeg import ProbeError
from split_video.jobs import JobQueue
from split_video.media_store import MediaError
from split_video.store_provider import StoreProvider
from split_video.timeline import TimelineError


class HighlightsVideoIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project: str  # the timeline project to create
    keep: list[dict[str, Any]] = Field(min_length=1)  # [{start, end}] of the recording
    target_seconds: float
    silences: dict[str, Any] | None = None  # {min_silence, keep}: trim stored silences, sized into the plan
    cleanup: list[dict[str, Any]] | None = None  # the find_cleanup_candidates entries you kept
    chapters: list[dict[str, Any]] | None = None  # [{source_at, title}]
    intro_title: str | None = None  # a chapter at 0:00 when the first one starts later
    clips: list[dict[str, Any]] | None = None  # [{start, end, title?}] cut as shorts
    camera: dict[str, Any] | str | None = None  # region {x, y, w, h}, hint {corner, width} or "none"
    render: dict[str, Any] | None = None  # render options of the long-form file (output, preset, captions, ...)
    shorts: dict[str, Any] | None = None  # render options of the shorts (output_dir, preset, captions, ...)
    dead_mode: str = "cut"
    dead_preset: str = dead_module.DEFAULT_PRESET
    tolerance_seconds: float | None = None
    mode: str = "create"  # create | replace
    base_revision: int | None = None
    replace_unconditionally: bool = False
    dry_run: bool = True


class HighlightsVideoOut(BaseModel):
    """`highlights_video.highlights_video` (version 1); documented in docs/agent-workflow.md."""

    version: int
    asset: str
    project: str
    dry_run: bool
    applied: bool
    stopped: dict[str, Any] | None  # {code, message, fix} when the chapters have problems
    plan: dict[str, Any]  # the condensed plan report
    duration: dict[str, Any]  # {target, tolerance, planned, after_cleanup, difference, status}
    cleanup: dict[str, Any] | None
    chapters: dict[str, Any] | None  # chapters.export plus `moments`
    shorts: dict[str, Any] | None  # {layout, camera, warnings, clips}
    render: dict[str, Any] | None  # the render batch, to poll
    shorts_batch: dict[str, Any] | None  # the shorts batch, to poll
    warnings: list[dict[str, Any]]
    next: str


def make_router(provider: StoreProvider, jobs: JobQueue) -> APIRouter:
    router = APIRouter()
    ctx_dep = Depends(make_context_dependency(provider))

    @router.post("/assets/{asset_id}/highlights-video", response_model=HighlightsVideoOut, responses=WRITE_RESPONSES)
    def post_highlights_video(
        asset_id: str,
        body: HighlightsVideoIn,
        base: int | None = Depends(base_revision),
        ctx: RequestContext = ctx_dep,
    ) -> Any:
        """Plan, clean up, chapter, render and cut shorts from the spans you chose, in one call. A dry run (nothing
        written) unless `dry_run` is false. Stops with `stopped` set, writing nothing, when the chapters break
        YouTube's rules. 404 unknown asset; 422 bad arguments or an invalid plan; 409 stale revision."""
        try:
            return highlights_video.highlights_video(
                ctx.media,
                ctx.store,
                jobs,
                asset_id,
                body.keep,
                body.target_seconds,
                body.project,
                silences=body.silences,
                cleanup=body.cleanup,
                chapters=body.chapters,
                intro_title=body.intro_title,
                clips=body.clips,
                camera=body.camera,
                render=body.render,
                shorts=body.shorts,
                dead_mode=body.dead_mode,
                dead_preset=body.dead_preset,
                tolerance_seconds=body.tolerance_seconds,
                mode=body.mode,
                base_revision=base if base is not None else body.base_revision,
                replace_unconditionally=body.replace_unconditionally,
                dry_run=body.dry_run,
                principal=ctx.principal,
            )
        except edit_plan.PlanInvalidError as exc:
            return plan_invalid(exc)
        except edit_ops.OpsInvalidError as exc:
            return ops_invalid(exc)
        except RevisionConflictError:
            raise
        except MediaError as exc:
            raise api_error(404, exc) from None
        except TimelineError as exc:
            raise http_error(exc) from None
        except (
            highlights_video.HighlightsVideoError,
            condensed_plan.CondensedPlanError,
            dead_module.DeadStretchError,
            transcript_search.TranscriptQueryError,
            ProjectError,
            ProbeError,
        ) as exc:
            raise api_error(422, exc) from None

    return router
