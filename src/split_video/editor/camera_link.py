"""HTTP routes for camera files linked to a recording's own timeline (see `camera_link.py`, docs/camera-link.md).

`GET /project/camera-links?path=` lists the links of the video and the timeline `revision`. `POST` links a camera asset
(`{"camera": "a_...", "offset"?: seconds, "estimate"?: true}`: the offset is given, or measured from the sound of both
files, or 0) and adds the linked track; `PATCH /project/camera-links/{id}` changes the offset and `DELETE` removes the
link and its track. `POST /project/camera-offset` only measures: `{"offset", "confidence", ...}`, writing nothing.
Writes take `If-Match` (the timeline's revision; 409 when stale). Cutting, trimming, moving or removing the primary clip
does the same to its camera clip. 404 for an unknown asset or link, 422 for a refused link or estimate. The CLI
(`camera-link`) and MCP (`link_camera`, `estimate_camera_offset`, ...) return the same JSON.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from split_video import camera_link
from split_video.editor.context import RequestContext, make_context_dependency
from split_video.editor.errors import api_error
from split_video.editor.revisions import WRITE_RESPONSES, base_revision
from split_video.errors import ProjectError, RevisionConflictError
from split_video.ffmpeg import ProbeError
from split_video.media_store import MediaError, MediaOutsideRootError
from split_video.store_provider import StoreProvider
from split_video.timeline import AssetNotFoundError, SourceNotFoundError, TimelineError

PATH_DESCRIPTION = "The video's path relative to the browse root (the project id the editor opens)."


class CameraLinkOut(BaseModel):
    id: str
    primary: str  # asset id of the primary recording
    camera: str  # asset id of the camera file
    offset: float  # seconds the camera started after the primary; primary time t is camera time t - offset
    camera_duration: float
    track: str  # the id of the linked track in the timeline


class CameraEstimateOut(BaseModel):
    primary: str
    camera: str
    offset: float
    confidence: float  # 0 to 1
    analysed_seconds: float


class CameraLinksOut(BaseModel):
    """`camera_link.list_links`; documented in docs/camera-link.md."""

    video: str
    revision: int
    links: list[CameraLinkOut]
    link: CameraLinkOut | None = None  # the new link, in the answer to a POST
    estimate: CameraEstimateOut | None = None  # what the offset was measured as, when asked for


class CameraLinkIn(BaseModel):
    camera: str  # an asset id from GET /assets
    offset: float | None = None
    estimate: bool = False


class CameraOffsetIn(BaseModel):
    camera: str


class OffsetIn(BaseModel):
    offset: float


def make_router(provider: StoreProvider) -> APIRouter:
    router = APIRouter()
    ctx_dep = Depends(make_context_dependency(provider))

    def source_of(ctx: RequestContext, path: str) -> str:
        try:
            source = ctx.media.resolve(path)
        except MediaOutsideRootError:
            raise HTTPException(status_code=400, detail="path escapes the browse root") from None
        if not ctx.media.is_file(source):
            raise HTTPException(status_code=404, detail="file not found")
        return source

    def failed(exc: Exception) -> Exception:
        missing = (
            isinstance(exc, AssetNotFoundError | SourceNotFoundError) or getattr(exc, "reason", "") == "link_not_found"
        )
        return api_error(404 if missing else 422, exc)

    @router.get("/project/camera-links", response_model=CameraLinksOut, response_model_exclude_none=True)
    def get_camera_links(path: str = Query(..., description=PATH_DESCRIPTION), ctx: RequestContext = ctx_dep):
        """The camera files linked to the video, and the timeline's revision."""
        source = source_of(ctx, path)
        try:
            return camera_link.list_links(ctx.store, ctx.media, source)
        except (TimelineError, MediaError, ProbeError, ProjectError) as exc:
            raise failed(exc) from None

    @router.post(
        "/project/camera-links",
        response_model=CameraLinksOut,
        response_model_exclude_none=True,
        responses=WRITE_RESPONSES,
    )
    def link_camera(
        body: CameraLinkIn,
        path: str = Query(..., description=PATH_DESCRIPTION),
        base: int | None = Depends(base_revision),
        ctx: RequestContext = ctx_dep,
    ):
        """Link the camera asset to the video with an `offset`, or `estimate: true` to measure it from the sound
        (422 when the match is too uncertain)."""
        source = source_of(ctx, path)
        try:
            return camera_link.link_camera(
                ctx.store,
                ctx.media,
                source,
                body.camera,
                offset=body.offset,
                estimate=body.estimate,
                base_revision=base,
            )
        except RevisionConflictError:
            raise  # the app's handler answers it: 409 with the current revision
        except (TimelineError, MediaError, ProbeError, ProjectError) as exc:
            raise failed(exc) from None

    @router.patch(
        "/project/camera-links/{link_id}",
        response_model=CameraLinksOut,
        response_model_exclude_none=True,
        responses=WRITE_RESPONSES,
    )
    def set_camera_offset(
        link_id: str,
        body: OffsetIn,
        path: str = Query(..., description=PATH_DESCRIPTION),
        base: int | None = Depends(base_revision),
        ctx: RequestContext = ctx_dep,
    ):
        """Change the link's offset; its camera clips are re-synced."""
        source = source_of(ctx, path)
        try:
            return camera_link.set_link_offset(ctx.store, ctx.media, source, link_id, body.offset, base_revision=base)
        except RevisionConflictError:
            raise
        except (TimelineError, MediaError, ProbeError, ProjectError) as exc:
            raise failed(exc) from None

    @router.delete(
        "/project/camera-links/{link_id}",
        response_model=CameraLinksOut,
        response_model_exclude_none=True,
        responses=WRITE_RESPONSES,
    )
    def unlink_camera(
        link_id: str,
        path: str = Query(..., description=PATH_DESCRIPTION),
        base: int | None = Depends(base_revision),
        ctx: RequestContext = ctx_dep,
    ):
        """Remove the link and its camera track."""
        source = source_of(ctx, path)
        try:
            return camera_link.unlink_camera(ctx.store, ctx.media, source, link_id, base_revision=base)
        except RevisionConflictError:
            raise
        except (TimelineError, MediaError, ProbeError, ProjectError) as exc:
            raise failed(exc) from None

    @router.post("/project/camera-offset", response_model=CameraEstimateOut)
    def estimate_camera_offset(
        body: CameraOffsetIn, path: str = Query(..., description=PATH_DESCRIPTION), ctx: RequestContext = ctx_dep
    ) -> dict[str, Any]:
        """Measure how long after the video the camera asset started, from the sound of both files (the first ten
        minutes of each). Writes nothing."""
        source = source_of(ctx, path)
        try:
            return camera_link.estimate_video_offset(ctx.media, source, body.camera)
        except (TimelineError, MediaError, ProbeError, ProjectError) as exc:
            raise failed(exc) from None

    return router
