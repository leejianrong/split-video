"""HTTP routes for candidate thumbnail frames (see `thumbnails.py`).

`GET /assets/{id}/thumbnail-candidates?start=&end=&count=&width=&format=&source=` looks at a library asset;
`GET /compose/projects/{name}/thumbnail-candidates` (and `GET /project/thumbnail-candidates?path=` for a video's own
timeline) at the final cut of a timeline, with the export's `preset` and `fit`. Each answers with JSON: the candidates
best first, each with its `time`, `score`, `sharpness`, `change` and a `frame_url`, the existing image route
(`/assets/{id}/frame` or the timeline's `/preview-frame`) at that time, `width` and `format`: fetch it to get the still,
the same bytes `get_frame` / `preview_frame` return. The search takes a few seconds (a few dozen small frames), no job.
Errors: 404 unknown asset, timeline or missing source, 400 for a bad count, width, format or source, 422 for a bad
range, an audio-only asset or a timeline the export would refuse too.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from split_video import frames, presets, thumbnails, timeline_service
from split_video import project as project_service
from split_video.editor.context import RequestContext, make_context_dependency
from split_video.editor.errors import api_error
from split_video.editor.video_timeline import PATH_DESCRIPTION
from split_video.errors import ProjectError
from split_video.ffmpeg import ExtractError, ProbeError
from split_video.media_store import MediaError, MediaOutsideRootError
from split_video.store_provider import StoreProvider
from split_video.timeline import (
    AssetNotFoundError,
    ProjectNotFoundError,
    SourceNotFoundError,
    TimelineError,
)


def _fail(exc: Exception) -> HTTPException:
    if isinstance(exc, frames.FrameArgumentError):
        return api_error(400, exc)
    if isinstance(exc, ProjectNotFoundError | SourceNotFoundError | AssetNotFoundError | MediaError):
        return api_error(404, exc)
    return api_error(422, exc)


def _with_urls(result: thumbnails.Suggestions, base: str, extra: dict[str, Any], width: int) -> dict[str, Any]:
    body = result.info()
    for entry in body["candidates"]:
        query = {**extra, "time": f"{entry['time']:g}", "width": width, "format": result.format}
        entry["frame_url"] = f"{base}{'&' if '?' in base else '?'}{urlencode(query)}"
    return body


def make_router(provider: StoreProvider) -> APIRouter:
    router = APIRouter()
    ctx_dep = Depends(make_context_dependency(provider))

    @router.get("/assets/{asset_id}/thumbnail-candidates")
    def get_thumbnail_candidates(
        asset_id: str,
        request: Request,
        start: float = 0.0,
        end: float | None = None,
        count: int = thumbnails.DEFAULT_COUNT,
        width: int = thumbnails.DEFAULT_WIDTH,
        format: str = "jpeg",
        source: str = "auto",
        ctx: RequestContext = ctx_dep,
    ) -> dict[str, Any]:
        """Up to `count` (1..12) times of the asset worth using as a thumbnail, best first: sharp frames away from
        scene cuts, with visible change. Each has a `frame_url` for its still at `width` pixels."""
        try:
            result = thumbnails.suggest_from_asset(
                ctx.media, asset_id, start=start, end=end, count=count, width=width, format=format, source=source
            )
        except (TimelineError, MediaError, ExtractError, frames.FrameError) as exc:
            raise _fail(exc) from None
        base = request.app.url_path_for("get_frame", asset_id=result.target)
        return _with_urls(result, base, {"source": source}, width)

    def respond(
        project, name, base, extra, ctx, start, end, count, width, format, source, preset, fit
    ) -> dict[str, Any]:
        try:
            presets.resolve_export(preset, None, None, fit)
            result = thumbnails.suggest_from_project(
                project, ctx.media, name=name, start=start, end=end, count=count, width=width, format=format,
                source=source, preset=preset, fit=fit,
            )  # fmt: skip
        except (TimelineError, MediaError, ExtractError, frames.FrameError) as exc:
            raise _fail(exc) from None
        keep = {k: v for k, v in {"source": source, "preset": preset, "fit": fit}.items() if v is not None}
        return _with_urls(result, base, {**extra, **keep}, width)

    @router.get("/compose/projects/{name}/thumbnail-candidates")
    def get_project_thumbnail_candidates(
        name: str,
        request: Request,
        start: float = 0.0,
        end: float | None = None,
        count: int = thumbnails.DEFAULT_COUNT,
        width: int = thumbnails.DEFAULT_WIDTH,
        format: str = "jpeg",
        source: str = "auto",
        preset: str | None = None,
        fit: str | None = None,
        ctx: RequestContext = ctx_dep,
    ) -> dict[str, Any]:
        """The same for the final cut of timeline project `name` (times are timeline seconds, the stills are
        `preview-frame` pictures)."""
        try:
            project = timeline_service.load_existing(ctx.store, name, ctx.media)
        except TimelineError as exc:
            raise api_error(404 if isinstance(exc, ProjectNotFoundError) else 422, exc) from None
        base = request.app.url_path_for("get_preview_frame", name=name)
        return respond(project, name, base, {}, ctx, start, end, count, width, format, source, preset, fit)

    @router.get("/project/thumbnail-candidates")
    def get_video_thumbnail_candidates(
        request: Request,
        path: str = Query(..., description=PATH_DESCRIPTION),
        start: float = 0.0,
        end: float | None = None,
        count: int = thumbnails.DEFAULT_COUNT,
        width: int = thumbnails.DEFAULT_WIDTH,
        format: str = "jpeg",
        source: str = "auto",
        preset: str | None = None,
        fit: str | None = None,
        ctx: RequestContext = ctx_dep,
    ) -> dict[str, Any]:
        """The same for the video's own timeline, addressed by the video's `path`."""
        try:
            video = ctx.media.resolve(path)
        except MediaOutsideRootError:
            raise HTTPException(status_code=400, detail="path escapes the browse root") from None
        if not ctx.media.is_file(video):
            raise HTTPException(status_code=404, detail="file not found")
        try:
            project = project_service.video_timeline_with_revision(ctx.store, ctx.media, video)
        except (TimelineError, MediaError, ProbeError, ProjectError) as exc:
            raise api_error(422, exc) from None
        base = request.app.url_path_for("get_video_preview_frame")
        return respond(project, path, base, {"path": path}, ctx, start, end, count, width, format, source, preset, fit)

    return router
