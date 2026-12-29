"""HTTP route for fetching a finished file: `GET /downloads?job_id=` or `?media_id=` (SPL-226, `downloads.py`).

The answer is a short-lived presigned GET for the object store, so the bytes never pass through the API. Read scope:
looking up a URL changes nothing. Another user's job or file is a 404 like any unknown id.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from split_video import downloads
from split_video.editor.context import RequestContext, make_context_dependency
from split_video.editor.errors import api_error
from split_video.editor.job_routes import job_of_kind
from split_video.error_catalogue import REGISTRY
from split_video.jobs import JobQueue
from split_video.media_store import MediaError, MediaOutsideRootError
from split_video.store_provider import StoreProvider


class DownloadOut(BaseModel):
    media_id: str
    filename: str = Field(description="The name to save the file as (the URL also sends it as `Content-Disposition`).")
    size: int = Field(description="Bytes.")
    content_type: str
    method: str = Field(description="`GET`: fetch `url` with an ordinary HTTP client; `Range` is honoured.")
    url: str
    headers: dict[str, str] = Field(description="Send these headers with the request (usually none).")
    expires_in: int = Field(description="Seconds the URL stays valid; ask again after that.")
    expires_at: float = Field(description="The same moment as a Unix time.")


def make_router(provider: StoreProvider, jobs: JobQueue) -> APIRouter:
    router = APIRouter()
    ctx_dep = Depends(make_context_dependency(provider))

    @router.get("/downloads", response_model=DownloadOut)
    def get_download(
        media_id: str | None = Query(None, description="A file in the workspace, for example a render's `output`."),
        job_id: str | None = Query(None, description="A finished render or export job: its output file."),
        filename: str | None = Query(None, description="The name to save as; default the file's own name."),
        expires_in: int = Query(downloads.DEFAULT_SECONDS, ge=1, le=downloads.MAX_SECONDS),
        ctx: RequestContext = ctx_dep,
    ) -> dict[str, Any]:
        """A presigned download URL for a finished file, straight from the object store (nothing is streamed through
        the API). Give exactly one of `job_id` (the render or export job) and `media_id`. On local files this is 501
        `download.unsupported_backend`: the file is already on disk."""
        if (media_id is None) == (job_id is None):
            raise api_error(422, ValueError("give exactly one of media_id and job_id"))
        try:
            if job_id is not None:
                media_id = downloads.media_id_of_job(ctx.media, job_of_kind(jobs, job_id, None, ctx.principal))
            assert media_id is not None
            return downloads.link(ctx.media, media_id, filename, expires_in)
        except downloads.DownloadError as exc:
            raise api_error(REGISTRY[exc.error_code].status, exc) from None
        except MediaOutsideRootError:
            raise api_error(400, ValueError("media_id escapes the workspace")) from None
        except MediaError as exc:
            raise api_error(404, exc) from None

    return router
