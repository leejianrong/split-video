"""HTTP route for a condensed plan (see `condensed_plan.py` and docs/edit-plan.md).

`POST /assets/{id}/condensed-plan` takes the spans an agent chose to keep (`keep`: `[{start, end}]`, for instance
highlight candidates), a `target_seconds` and the `project` to build, and answers with the plan and a dry-run report
(kept, cut and sped-up time, total against target, every kept span with its source and output times). It writes
nothing unless the body says `"apply": true`, which creates (or replaces) the timeline project through the same
`apply_plan` the plan route uses. With `video` (a path in the browse root) instead of `project` the plan is made
against that recording's own timeline, the one the editor shows: the dry run reports the result and applying replaces
the timeline's clips as one undoable edit, with `If-Match` (or `base_revision`) the timeline's revision. Over or under the target is a warning. 404 for an unknown asset, 422 for bad
arguments, an empty result (`plan.empty`) or an invalid plan, 409 for a stale revision. `If-Match` carries the revision of
a replace (or `base_revision` in the body). The CLI (`condense`) and MCP (`condensed_plan`) return the same JSON.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from split_video import assets, condensed_plan, edit_plan, project
from split_video import dead_stretches as dead_module
from split_video.editor.context import RequestContext, make_context_dependency
from split_video.editor.errors import api_error
from split_video.editor.plan import invalid_response
from split_video.editor.revisions import WRITE_RESPONSES, base_revision
from split_video.errors import ProjectError, RevisionConflictError
from split_video.ffmpeg import ProbeError
from split_video.media_store import MediaError, MediaOutsideRootError
from split_video.store_provider import StoreProvider
from split_video.timeline import TimelineError


class SpanIn(BaseModel):
    model_config = ConfigDict(extra="allow")  # a highlight candidate has more fields (rank, score, ...)

    start: float
    end: float


class JoinIn(BaseModel):
    """One join that differs from the default: the one before span `at` of the report (from 1)."""

    model_config = ConfigDict(extra="forbid")

    at: int
    transition: str  # cut | crossfade
    duration: float | None = None  # crossfade seconds; default: the plan's `transition_duration`


class SilencesIn(BaseModel):
    """Trim the stored silences like `cut_silences`; leave a field out for its default."""

    model_config = ConfigDict(extra="forbid")

    min_silence: float | None = None  # silences at least this long are cut (default 1.0)
    keep: float | None = None  # seconds of a cut silence kept on each side (default 0.25)


class CondensedPlanIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project: str | None = None  # the timeline project to build; leave out with `video`
    video: str | None = None  # the recording whose own timeline (the editor's) the plan replaces
    keep: list[SpanIn] = Field(min_length=1)
    target_seconds: float
    dead_mode: str = "cut"  # cut | keep
    dead_stretches: list[SpanIn] | None = None  # instead of looking them up with find_dead_stretches
    dead_preset: str = "default"
    order: str = "source"  # source | given
    tolerance_seconds: float | None = None
    mode: str = "create"  # create | replace
    base_revision: int | None = None
    replace_unconditionally: bool = False
    apply: bool = False
    transition: str = "cut"  # how every join between spans goes: cut | crossfade
    transition_duration: float = 0.5  # crossfade seconds
    joins: list[JoinIn] | None = None  # per-join overrides
    silences: SilencesIn | None = None  # size the plan after trimming silences (`{}` = defaults)


class CondensedPlanOut(BaseModel):
    """`condensed_plan.build_condensed_plan` (version 1); documented in docs/edit-plan.md."""

    version: int
    asset: str
    project: str  # the named project, or the video's id when it targeted a video
    dry_run: bool
    order: str
    target: dict[str, Any]  # {seconds, tolerance, status, difference}
    totals: dict[str, float]  # {asset, kept, cut, cut_dead, cut_silence, sped_up, output}
    spans: list[dict[str, Any]]
    dropped: list[dict[str, Any]]
    silences: dict[str, Any] | None  # {min_silence, keep, cuts, cut_seconds, output_before, output_after}
    dead_stretches: dict[str, Any]
    warnings: list[dict[str, str]]
    plan: dict[str, Any]  # the edit plan, for apply_plan
    plan_check: dict[str, Any]
    applied: dict[str, Any] | None  # apply_plan's result when applied


def _join(join: JoinIn) -> dict[str, Any]:
    return join.model_dump(exclude_none=True)


def make_router(provider: StoreProvider) -> APIRouter:
    router = APIRouter()
    ctx_dep = Depends(make_context_dependency(provider))

    @router.post(
        "/assets/{asset_id}/condensed-plan",
        response_model=CondensedPlanOut,
        responses=WRITE_RESPONSES,
    )
    def post_condensed_plan(
        asset_id: str,
        body: CondensedPlanIn,
        base: int | None = Depends(base_revision),
        ctx: RequestContext = ctx_dep,
    ) -> Any:
        """Build an edit plan from the `keep` spans (merged and clipped to the asset, in source order), cutting the
        recording's dead stretches out of them (`dead_mode` "cut", the default, or "keep"; `dead_stretches` replaces
        the lookup), and report kept, cut and sped-up time against `target_seconds`. A dry run unless `apply` is true.
        With `silences` (`{min_silence, keep}`, `{}` for the defaults) the stored silences are trimmed out as well, and
        the target is compared with the length after trimming. Over or under the target is a warning, not an error. 404 unknown asset; 422 bad arguments, nothing left to
        keep (`plan.empty`) or an invalid plan (every problem listed, as `apply_plan` does); 409 stale revision."""
        try:
            asset = assets.get_asset(ctx.media, asset_id)
        except (TimelineError, MediaError) as exc:
            raise api_error(404, exc) from None
        revision = base if base is not None else body.base_revision
        target = None
        if body.video is not None:
            try:
                source = ctx.media.resolve(body.video)
            except MediaOutsideRootError:
                raise HTTPException(status_code=400, detail="path escapes the browse root") from None
            if not ctx.media.is_file(source):
                raise HTTPException(status_code=404, detail="file not found")
            target = project.video_ops_target(ctx.store, ctx.media, source)
        try:
            return condensed_plan.build_condensed_plan(
                ctx.media,
                ctx.store,
                asset.id,
                [s.model_dump() for s in body.keep],
                body.target_seconds,
                body.project,
                target=target,
                dead_mode=body.dead_mode,
                dead_stretches=None if body.dead_stretches is None else [s.model_dump() for s in body.dead_stretches],
                dead_preset=body.dead_preset,
                order=body.order,
                tolerance_seconds=body.tolerance_seconds,
                mode=body.mode,
                base_revision=revision,
                replace_unconditionally=body.replace_unconditionally,
                apply=body.apply,
                transition=body.transition,
                transition_duration=body.transition_duration,
                joins=None if body.joins is None else [_join(j) for j in body.joins],
                silences=None if body.silences is None else body.silences.model_dump(exclude_none=True),
            )
        except edit_plan.PlanInvalidError as exc:
            return invalid_response(exc)
        except RevisionConflictError:
            raise  # the app's handler answers it: 409 with the current revision
        except (condensed_plan.CondensedPlanError, dead_module.DeadStretchError, ProjectError, ProbeError) as exc:
            raise api_error(422, exc) from None

    return router
