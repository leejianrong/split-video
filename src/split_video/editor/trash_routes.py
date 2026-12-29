"""Delete with undo: `DELETE /compose/projects/{name}`, `DELETE /assets/{asset_id}` and `/trash` (SPL-244). Adapters over `trash.py`.

A delete moves the project or asset to the trash for 7 days (it is hidden from lists, an asset's file still counts against
the storage quota); `POST /trash/{id}/restore` brings it back and `DELETE /trash/{id}` empties it early. Hosted
workspaces only: local files answer 501 `trash.unsupported_backend`.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from split_video import trash
from split_video.editor.context import RequestContext, make_context_dependency
from split_video.editor.errors import api_error
from split_video.error_catalogue import REGISTRY
from split_video.media_import import ImportError_
from split_video.media_store import MediaError
from split_video.store_provider import StoreProvider
from split_video.timeline import ProjectNotFoundError, TimelineError


class TrashItemOut(BaseModel):
    id: str
    kind: str = Field(description="`project` or `asset`.")
    name: str = Field(description="The project's name, or the asset's file name.")
    deleted_at: float
    expires_at: float = Field(description="When the sweep removes it for good (7 days after `deleted_at`).")
    size: int = Field(description="Bytes held in storage (assets); counted against your quota until it is purged.")


class TrashListOut(BaseModel):
    items: list[TrashItemOut]
    retention_days: int


class RestoredOut(BaseModel):
    kind: str
    name: str | None = Field(None, description="The project's name.")
    asset: str | None = Field(None, description="The asset id.")
    media_id: str | None = Field(None, description="Where the asset's file is again.")


class RestoreOut(BaseModel):
    item: TrashItemOut
    restored: RestoredOut


class PurgeOut(BaseModel):
    item: TrashItemOut
    purged: bool


def make_router(provider: StoreProvider) -> APIRouter:
    router = APIRouter(tags=["trash"])
    ctx_dep = Depends(make_context_dependency(provider))

    async def run(step: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        try:
            return await run_in_threadpool(step)
        except ImportError_ as exc:  # TrashError
            raise api_error(REGISTRY[exc.error_code].status if exc.error_code in REGISTRY else 400, exc) from None
        except ProjectNotFoundError as exc:
            raise api_error(404, exc) from None
        except TimelineError as exc:  # an unknown asset
            raise api_error(404, exc) from None
        except MediaError as exc:
            raise api_error(404, exc) from None

    @router.delete("/compose/projects/{name}", response_model=TrashItemOut)
    async def delete_project(name: str, ctx: RequestContext = ctx_dep) -> dict[str, Any]:
        """Move the project to the trash. Restore it within 7 days with `POST /trash/{id}/restore`."""
        return await run(lambda: trash.delete_project(ctx.store, name))

    @router.delete("/assets/{asset_id}", response_model=TrashItemOut)
    async def delete_asset(asset_id: str, ctx: RequestContext = ctx_dep) -> dict[str, Any]:
        """Move the asset's file to the trash and take it out of the library. Timelines that use it keep their clips
        (unlinked) until it is restored. Its bytes still count against your storage until the trash is emptied."""
        return await run(lambda: trash.delete_asset(ctx.store, ctx.media, asset_id))

    @router.get("/trash", response_model=TrashListOut)
    async def list_trash(ctx: RequestContext = ctx_dep) -> dict[str, Any]:
        """What you deleted in the last 7 days, newest first."""
        return await run(lambda: trash.list_trash(ctx.store))

    @router.post("/trash/{item_id}/restore", response_model=RestoreOut)
    async def restore_item(item_id: str, ctx: RequestContext = ctx_dep) -> dict[str, Any]:
        """Bring a deleted project or asset back. A project whose name is taken now is 409 `trash.name_taken`."""
        return await run(lambda: trash.restore(ctx.store, ctx.media, item_id))

    @router.delete("/trash/{item_id}", response_model=PurgeOut)
    async def purge_item(item_id: str, ctx: RequestContext = ctx_dep) -> dict[str, Any]:
        """Delete an item for good now, which frees its storage. This cannot be undone."""
        return await run(lambda: trash.purge(ctx.store, ctx.media, item_id))

    return router
