"""HTTP routes for the not-the-speaker time ranges of an asset (see `not_speaker.py`).

`GET /assets/{id}/not-speaker-spans` returns the ranges tagged as not the speaker (an AI voice, played-back audio) stored
beside the video, with the document's `revision` (0 when nothing was saved). `PUT /assets/{id}/not-speaker-spans`
replaces the whole list (`{"spans": [{"start", "end", "label"?}]}`, `[]` clears it); `If-Match` is the revision the change
is based on. Filler / repeat / false-start candidates and the highlight speech-rate signal skip the tagged ranges. 404 for
an unknown asset, 422 for a bad range, 409 for a stale revision. The CLI (`not-speaker --json`) and MCP
(`get_not_speaker_spans`, `set_not_speaker_spans`) return the same JSON.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from split_video import not_speaker
from split_video.editor.context import RequestContext, make_context_dependency
from split_video.editor.errors import api_error
from split_video.editor.revisions import WRITE_RESPONSES, base_revision
from split_video.errors import RevisionConflictError
from split_video.media_store import MediaError
from split_video.store_provider import StoreProvider
from split_video.timeline import AssetNotFoundError, TimelineError


class NotSpeakerSpanOut(BaseModel):
    start: float  # seconds into the asset
    end: float
    label: str


class NotSpeakerOut(BaseModel):
    """`not_speaker.load` (version 1); documented in docs/not-speaker.md."""

    version: int
    revision: int  # writes send it as If-Match
    asset: str
    spans: list[NotSpeakerSpanOut]


class NotSpeakerSpanIn(BaseModel):
    start: float
    end: float
    label: str = ""


class NotSpeakerIn(BaseModel):
    """The new list of ranges; it replaces the stored one."""

    spans: list[NotSpeakerSpanIn]


def make_router(provider: StoreProvider) -> APIRouter:
    router = APIRouter()
    ctx_dep = Depends(make_context_dependency(provider))

    @router.get("/assets/{asset_id}/not-speaker-spans", response_model=NotSpeakerOut)
    def get_not_speaker_spans(asset_id: str, ctx: RequestContext = ctx_dep) -> dict[str, Any]:
        """The asset's not-the-speaker ranges with their revision (none and revision 0 when nothing was saved)."""
        try:
            return not_speaker.load(ctx.media, asset_id)
        except (TimelineError, MediaError) as exc:
            raise api_error(404, exc) from None

    @router.put("/assets/{asset_id}/not-speaker-spans", response_model=NotSpeakerOut, responses=WRITE_RESPONSES)
    def put_not_speaker_spans(
        asset_id: str,
        body: NotSpeakerIn,
        base: int | None = Depends(base_revision),
        ctx: RequestContext = ctx_dep,
    ) -> dict[str, Any]:
        """Replace the ranges. Overlapping ranges are merged. `If-Match` is the document's `revision`. 404 unknown
        asset, 422 a bad range, 409 stale revision."""
        try:
            return not_speaker.set_spans(ctx.media, asset_id, [s.model_dump() for s in body.spans], base_revision=base)
        except RevisionConflictError:
            raise
        except AssetNotFoundError as exc:
            raise api_error(404, exc) from None
        except (TimelineError, MediaError) as exc:
            raise api_error(422, exc) from None

    return router
