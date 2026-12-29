"""HTTP route for importing a file from the browser: `POST /assets/upload?name=&folder=`.

A browser cannot give the server a path, so a file dropped on the editor (or chosen with its file picker) is sent as
the raw request body and written into the workspace through the `MediaStore` (`media_import.py` holds the rules):
a plain media file name, a free name in `folder` (`gig (2).mp4` if `gig.mp4` exists), probed and registered as an
asset. The answer is the asset (`GET /assets/{id}`), `201`. A name or type that is not accepted is 400 or 415 and an
unreadable file 422, a folder the editor cannot write to 403, all with the catalogue's `code` and `fix`, and nothing is left on disk. The body is streamed in
chunks, never held whole; the request is the progress (a browser reports upload progress itself). Files that are
already in the workspace need no upload: `POST /assets/register` adds them by path.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from split_video import assets, container_chapters, media_import, resumable_upload
from split_video.editor.compose import AssetOut, asset_out
from split_video.editor.context import RequestContext, make_context_dependency
from split_video.editor.errors import ApiError, api_error
from split_video.error_catalogue import REGISTRY
from split_video.media_store import MediaError, MediaOutsideRootError
from split_video.store_provider import StoreProvider


class UploadStartIn(BaseModel):
    name: str = Field(description="The file's name, for example `gig.mp4` (a media extension is required).")
    size: int = Field(description="The file's size in bytes (at most 10 GB).")
    sha256: str = Field(description="The SHA-256 of the whole file, 64 hex digits; the stored file must match it.")
    folder: str = Field("", description="The workspace folder to put it in; empty is the root.")


class UploadPartsIn(BaseModel):
    part_numbers: list[int] = Field(description="Parts to get a URL for, numbered from 1 to `part_count`.")


class UploadedPartOut(BaseModel):
    part_number: int
    size: int


class UploadLimitsOut(BaseModel):
    max_bytes: int
    max_duration_seconds: int
    max_width: int
    max_height: int
    max_fps: float


class UploadOut(BaseModel):
    upload_id: str
    status: str = Field(description="`uploading`, `complete` (use `media_id`) or `aborted`.")
    name: str
    media_id: str = Field(description="Where the file is (or will be) in the workspace.")
    size: int
    sha256: str
    part_size: int = Field(description="Every part has this size except the last.")
    part_count: int
    parts_uploaded: list[UploadedPartOut] = Field(description="The parts the store holds; send the others to resume.")
    deduplicated: bool = Field(description="True when this exact file was stored before: nothing needs sending.")
    limits: UploadLimitsOut


class UploadPartUrlOut(BaseModel):
    part_number: int
    size: int = Field(description="The part must have exactly this many bytes.")
    method: str = Field(description="`PUT`: send the part's bytes as the body, straight to `url` (not to the API).")
    url: str
    headers: dict[str, str] = Field(description="Send these headers with the request.")
    expires_in: int = Field(description="Seconds the URL stays valid; ask again after that.")


class UploadPartsOut(BaseModel):
    upload_id: str
    parts: list[UploadPartUrlOut]


class UploadRefused(Exception):
    error_code = "upload.use_resumable"


def _upload_error(exc: media_import.ImportError_) -> ApiError:
    return api_error(REGISTRY[exc.error_code].status if exc.error_code in REGISTRY else 400, exc)


def make_router(provider: StoreProvider, *, hosted: bool = False) -> APIRouter:
    router = APIRouter()
    ctx_dep = Depends(make_context_dependency(provider))

    @router.post("/assets/upload", response_model=AssetOut, status_code=201)
    async def upload_asset(
        request: Request,
        name: str = Query(..., description="The file's name, for example `gig.mp4`; folders in it are dropped."),
        folder: str = Query("", description="The workspace folder to put it in; empty is the workspace root."),
        ctx: RequestContext = ctx_dep,
    ) -> AssetOut:
        """Receive the raw body as a media file named `name` in `folder` and register it as an asset. Send the body
        as is (`Content-Type: application/octet-stream`), not as a multipart form. Hosted servers refuse it (403
        `upload.use_resumable`): files go straight to the object store with `POST /uploads`."""
        if hosted:
            raise api_error(403, UploadRefused("the raw-body upload is not available on a hosted server"))
        try:
            incoming = await run_in_threadpool(media_import.IncomingFile, ctx.media, folder, name)
        except media_import.ImportError_ as exc:
            raise api_error(415 if exc.error_code == "upload.unsupported_type" else 400, exc) from None
        except MediaOutsideRootError:
            raise api_error(400, ValueError("folder escapes the browse root")) from None
        except MediaError as exc:
            raise api_error(404, exc) from None

        def describe(asset: assets.Asset) -> AssetOut:
            with assets.open_book(ctx.media) as book:
                return asset_out(book, book.require(asset.id))

        await run_in_threadpool(incoming.__enter__)
        try:
            async for chunk in request.stream():
                if chunk:
                    await run_in_threadpool(incoming.write, chunk)
            asset = await run_in_threadpool(incoming.finish)
            if asset.has_video:  # chapters written into the file become markers (a file without any is untouched)
                await run_in_threadpool(container_chapters.import_markers, ctx.store, ctx.media, asset)
            result = await run_in_threadpool(describe, asset)
        except media_import.ImportError_ as exc:
            raise api_error(422 if exc.error_code == "media.unreadable" else 400, exc) from None
        finally:
            await run_in_threadpool(incoming.__exit__, None, None, None)
        return result

    async def resumable(ctx: RequestContext, step: Callable[..., dict[str, Any]], *args: Any) -> dict[str, Any]:
        try:
            return await run_in_threadpool(step, ctx.media, *args)
        except media_import.ImportError_ as exc:
            raise _upload_error(exc) from None
        except MediaOutsideRootError:
            raise api_error(400, ValueError("folder escapes the browse root")) from None
        except MediaError as exc:
            raise api_error(404, exc) from None

    @router.post("/uploads", response_model=UploadOut, status_code=201)
    async def start_upload(body: UploadStartIn, ctx: RequestContext = ctx_dep) -> dict[str, Any]:
        """Start a resumable upload straight to the object store. Answers `status: complete` with
        `deduplicated: true` when a file with this SHA-256 and size is already stored (nothing to send).
        Otherwise ask for part URLs and PUT each part to its `url`."""
        return await resumable(ctx, resumable_upload.start, body.name, body.size, body.sha256, body.folder)

    @router.get("/uploads/{upload_id}", response_model=UploadOut)
    async def get_upload(upload_id: str, ctx: RequestContext = ctx_dep) -> dict[str, Any]:
        """The upload's state and the parts stored so far; after a failure, send the parts not listed."""
        return await resumable(ctx, resumable_upload.status, upload_id)

    @router.post("/uploads/{upload_id}/parts", response_model=UploadPartsOut)
    async def get_upload_parts(upload_id: str, body: UploadPartsIn, ctx: RequestContext = ctx_dep) -> dict[str, Any]:
        """Presigned PUT URLs for the parts asked for. A part may be sent again; the last one stored wins."""
        return await resumable(ctx, resumable_upload.part_urls, upload_id, body.part_numbers)

    @router.post("/uploads/{upload_id}/complete", response_model=UploadOut)
    async def complete_upload(upload_id: str, ctx: RequestContext = ctx_dep) -> dict[str, Any]:
        """Join the parts and accept the file: it must be whole, match the SHA-256 given at the start and be readable
        media within the limits (10 GB, 6 h, 4096 px wide and high, 60 fps), otherwise it is deleted. Calling it again returns
        the same answer. Register the result as an asset with `POST /assets/register` (`path`: the `media_id`)."""
        return await resumable(ctx, resumable_upload.complete, upload_id)

    @router.delete("/uploads/{upload_id}", response_model=UploadOut)
    async def abort_upload(upload_id: str, ctx: RequestContext = ctx_dep) -> dict[str, Any]:
        """Drop an unfinished upload and the parts stored for it."""
        return await resumable(ctx, resumable_upload.abort, upload_id)

    return router
