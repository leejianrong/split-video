"""`GET /api/v1/assets/{id}/overlay-region`: propose where a webcam is baked into a recording (see `reframe.py`).

Samples a few frames (`samples`, between `start` and `end` seconds) and answers with the same JSON as the CLI's
`overlay-region --json` and the MCP tool `find_overlay_region`. It only proposes; look at a frame before using it.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from split_video import frames, reframe
from split_video.editor.context import RequestContext, make_context_dependency
from split_video.editor.errors import api_error
from split_video.ffmpeg import ExtractError
from split_video.media_store import MediaError
from split_video.store_provider import StoreProvider
from split_video.timeline import AssetNotFoundError, TimelineError


class RegionBox(BaseModel):
    x: float
    y: float
    w: float
    h: float


class CornerEvidence(BaseModel):
    corner: str
    score: float
    box: RegionBox | None = None


class RegionEvidence(BaseModel):
    corners: list[CornerEvidence]
    frames: int
    analysis_size: list[int]


class OverlayHint(BaseModel):
    corner: str | None = None
    width: float | None = None


class OverlayRegionOut(BaseModel):
    asset: str
    found: bool
    corner: str | None = None
    confidence: float
    method: str | None = None
    hint: OverlayHint | None = None
    overlay: RegionBox | None = None
    screen_region: RegionBox | None = None
    evidence: RegionEvidence
    times: list[float]
    next: str


def make_router(provider: StoreProvider) -> APIRouter:
    router = APIRouter()
    ctx_dep = Depends(make_context_dependency(provider))

    @router.get("/assets/{asset_id}/overlay-region", response_model=OverlayRegionOut)
    def overlay_region(
        asset_id: str,
        start: float | None = None,
        end: float | None = None,
        samples: int = reframe.SAMPLES,
        hint_corner: str | None = None,
        hint_width: float | None = None,
        ctx: RequestContext = ctx_dep,
    ) -> OverlayRegionOut:
        """Propose the box of a baked-in overlay (webcam) and the recording without it, as crops (fractions of
        the frame). `found: false` is a normal answer; confirm a proposal with the asset's frame first."""
        try:
            found = reframe.find_overlay_region(
                ctx.media,
                asset_id,
                start=start,
                end=end,
                samples=samples,
                hint_corner=hint_corner,
                hint_width=hint_width,
            )
        except AssetNotFoundError as exc:
            raise api_error(404, exc) from None
        except (TimelineError, MediaError, frames.FrameError, ExtractError) as exc:
            raise api_error(422, exc) from None
        return OverlayRegionOut(**found)

    return router
