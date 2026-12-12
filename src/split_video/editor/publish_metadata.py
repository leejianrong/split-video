"""HTTP routes for the publish metadata of an asset (see `publish_metadata.py`).

`GET /assets/{id}/publish-metadata` returns the title, description, tags and optional chapters reference stored beside
the video, with the document's `revision` (0 when nothing was saved). `PUT /assets/{id}/publish-metadata` changes the
fields given (the others are kept; `chapters: null` clears the reference); `If-Match` is the revision the change is
based on. 404 for an unknown asset, 422 for a value over its limit, 409 for a stale revision. The CLI
(`publish-metadata --json`) and MCP (`get_publish_metadata`, `set_publish_metadata`) return the same JSON. Nothing here
calls a platform API.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from split_video import publish_metadata
from split_video.editor.context import RequestContext, make_context_dependency
from split_video.editor.errors import api_error
from split_video.editor.revisions import WRITE_RESPONSES, base_revision
from split_video.errors import RevisionConflictError
from split_video.media_store import MediaError
from split_video.store_provider import StoreProvider
from split_video.timeline import AssetNotFoundError, TimelineError


class ChaptersRefOut(BaseModel):
    timeline: str  # the timeline project whose chapters are published with this metadata


class PublishMetadataFieldsOut(BaseModel):
    title: str
    description: str
    tags: list[str]
    chapters: ChaptersRefOut | None


class PublishMetadataOut(BaseModel):
    """`publish_metadata.load` (version 1); documented in docs/publish-metadata.md."""

    version: int
    revision: int  # writes send it as If-Match
    asset: str
    metadata: PublishMetadataFieldsOut


class PublishMetadataIn(BaseModel):
    """The fields to change; a field left out is kept."""

    title: str | None = None
    description: str | None = None
    tags: list[str] | None = None
    chapters: ChaptersRefOut | None = None


def make_router(provider: StoreProvider) -> APIRouter:
    router = APIRouter()
    ctx_dep = Depends(make_context_dependency(provider))

    @router.get("/assets/{asset_id}/publish-metadata", response_model=PublishMetadataOut)
    def get_publish_metadata(asset_id: str, ctx: RequestContext = ctx_dep) -> dict[str, Any]:
        """The asset's publish metadata (title, description, tags, chapters reference) with its revision. Empty fields
        and revision 0 when nothing was saved. 404 for an unknown asset."""
        try:
            return publish_metadata.load(ctx.media, asset_id)
        except (TimelineError, MediaError) as exc:
            raise api_error(404, exc) from None

    @router.put("/assets/{asset_id}/publish-metadata", response_model=PublishMetadataOut, responses=WRITE_RESPONSES)
    def put_publish_metadata(
        asset_id: str,
        body: PublishMetadataIn,
        base: int | None = Depends(base_revision),
        ctx: RequestContext = ctx_dep,
    ) -> dict[str, Any]:
        """Change the fields given (`title`, `description`, `tags`, `chapters`); the others are kept and
        `chapters: null` clears the reference. `If-Match` is the `revision` of the document. 404 unknown asset, 422 a
        value over its limit, 409 stale revision."""
        try:
            return publish_metadata.set_metadata(
                ctx.media, asset_id, body.model_dump(exclude_unset=True), base_revision=base
            )
        except RevisionConflictError:
            raise
        except AssetNotFoundError as exc:
            raise api_error(404, exc) from None
        except (TimelineError, MediaError) as exc:
            raise api_error(422, exc) from None

    return router
