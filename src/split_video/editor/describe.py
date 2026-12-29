"""HTTP routes for an asset's frame descriptions (see `describe.py`).

`POST /assets/{id}/describe` queues a `describe` job (poll `/jobs/{job_id}`; progress counts frames) and
`GET /assets/{id}/describe` returns the stored descriptions a page at a time. Without the optional packages the POST
answers 501 (`extra.describe_missing`, with the install hint) before queueing anything; an audio-only asset is a 422.
Reads answer 404 until the descriptions have been made and 422 for a bad span or limit.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from split_video import assets, describe
from split_video.editor.context import RequestContext, make_context_dependency
from split_video.editor.errors import api_error
from split_video.job_work import describe_work
from split_video.jobs import DESCRIBE, JobQueue, jobs_are_durable
from split_video.media_store import MediaError
from split_video.store_provider import StoreProvider
from split_video.timeline import TimelineError

AUDIO_ONLY = "audio-only asset: no picture to describe"


class DescribeRequest(BaseModel):
    interval: float = Field(describe.DEFAULT_INTERVAL, ge=describe.MIN_INTERVAL)  # a frame every this many seconds
    max_frames: int = Field(describe.DEFAULT_MAX_FRAMES, ge=1, le=describe.MAX_FRAMES_LIMIT)  # cap on frames described
    model: str | None = None  # a Hugging Face model id; default: SPLIT_VIDEO_DESCRIBE_MODEL, else the built-in proposal
    force: bool = False  # redo even if current descriptions made with these parameters exist


class DescribeStartResponse(BaseModel):
    job_id: str


class DescriptionOut(BaseModel):
    time: float  # seconds of the frame described
    text: str
    source_scene: bool  # the frame was chosen because of a scene change


class DescriptionsPageOut(BaseModel):
    """One page of the stored descriptions (`describe.descriptions`)."""

    asset: str
    model: str
    duration: float
    total_in_range: int
    count: int
    items: list[DescriptionOut]
    next_start: float | None  # pass back as `start` for the next page; null on the last


def make_router(provider: StoreProvider, jobs: JobQueue) -> APIRouter:
    router = APIRouter()
    ctx_dep = Depends(make_context_dependency(provider))

    def asset_of(ctx: RequestContext, asset_id: str) -> assets.Asset:
        try:
            return assets.get_asset(ctx.media, asset_id)
        except (TimelineError, MediaError) as exc:
            raise api_error(404, exc) from None

    @router.post("/assets/{asset_id}/describe", response_model=DescribeStartResponse)
    def start_describe(
        asset_id: str, request: DescribeRequest | None = None, ctx: RequestContext = ctx_dep
    ) -> DescribeStartResponse:
        """Queue describing the asset's sampled frames (a frame at each scene change when scenes exist, and every
        `interval` seconds, at most `max_frames`) with a local vision-language model. The job's result is `{asset,
        model, duration, interval, max_frames, scenes_used, capped, frames_before_cap, descriptions, scene_frames,
        made}`; read the text with `GET /assets/{id}/describe`. 501 without the optional packages; 422 for an
        audio-only asset."""
        request = request or DescribeRequest()
        asset = asset_of(ctx, asset_id)
        if not asset.has_video:
            raise HTTPException(status_code=422, detail=AUDIO_ONLY)
        try:
            if not jobs_are_durable(jobs):  # a worker checks for itself: this process may not have the packages
                describe.require_available()
        except describe.DescribeUnavailableError as exc:
            raise api_error(501, exc) from None
        job_id = jobs.submit(
            DESCRIBE,
            describe_work(
                ctx.media,
                asset.id,
                interval=request.interval,
                max_frames=request.max_frames,
                model=request.model,
                force=request.force,
            ),
            label=asset.path,
            owner=ctx.principal.id,
        )
        return DescribeStartResponse(job_id=job_id)

    @router.get("/assets/{asset_id}/describe", response_model=DescriptionsPageOut)
    def get_descriptions(
        asset_id: str,
        start: float | None = None,
        end: float | None = None,
        limit: int | None = None,
        ctx: RequestContext = ctx_dep,
    ) -> DescriptionsPageOut:
        """The stored descriptions with `start <= time < end` seconds (the whole recording by default), one page of
        `limit` (default 50, at most 100); while `next_start` is not null call again with it as `start`. 404 until a
        describe job has run, or after the file changed; 422 for a bad span or limit."""
        asset = asset_of(ctx, asset_id)
        if not asset.has_video:
            raise HTTPException(status_code=404, detail=AUDIO_ONLY)
        try:
            return DescriptionsPageOut(**describe.descriptions(ctx.media, asset.id, start, end, limit=limit))
        except describe.DescribeNotFoundError as exc:
            raise api_error(404, exc) from None
        except describe.DescribeArgumentError as exc:
            raise api_error(422, exc) from None

    return router
