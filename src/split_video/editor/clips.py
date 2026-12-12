"""HTTP route for the self-contained clips of an asset (see `clips.py`).

`GET /assets/{id}/clips?count=&min_seconds=&max_seconds=&target_seconds=&start=&end=` returns clip candidates whose
edges are sentence boundaries of the stored transcript, each with a hook, an ending, an excerpt and the reason it was
picked; every clip is `{start, end, title, ...}`, so the list is the `clips` of `POST /compose/export` (mode `clips`).
It reads stored documents only. 404 for an unknown asset, 422 for bad parameters, 409 when no transcript is stored (the
message names what to run). The CLI (`clips --json`) and MCP (`find_clips`) return the same JSON.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from split_video import assets, clips
from split_video.editor.context import RequestContext, make_context_dependency
from split_video.editor.errors import api_error
from split_video.media_store import MediaError
from split_video.store_provider import StoreProvider
from split_video.timeline import TimelineError


class ClipSentenceOut(BaseModel):
    text: str  # the first (hook) or last (ending) sentence, shortened at a word when long
    kind: str  # hook: question, phrase, short, statement, dependent; ending: sentence, question, pause


class ClipOut(BaseModel):
    rank: int  # 1 is the clip the score likes best
    start: float  # a sentence start, a little before its first word
    end: float  # a sentence end, a little after its last word
    duration: float
    score: float
    score_parts: dict[str, float]
    title: str  # the first sentence, shortened: a name for the clip and its file
    hook: ClipSentenceOut
    ending: ClipSentenceOut
    excerpt: str
    reason: str
    sentences: int
    words: int


class ClipsOut(BaseModel):
    """`clips.find_clips` (version 1); documented in docs/shorts.md."""

    version: int
    asset: str
    params: dict[str, Any]
    signals: dict[str, Any]  # {available, missing, used}
    clips: list[ClipOut]
    notes: list[str]


def make_router(provider: StoreProvider) -> APIRouter:
    router = APIRouter()
    ctx_dep = Depends(make_context_dependency(provider))

    @router.get("/assets/{asset_id}/clips", response_model=ClipsOut)
    def get_clips(
        asset_id: str,
        count: int = clips.DEFAULT_COUNT,
        min_seconds: float = clips.DEFAULT_MIN_SECONDS,
        max_seconds: float = clips.DEFAULT_MAX_SECONDS,
        target_seconds: float | None = None,
        start: float | None = None,
        end: float | None = None,
        ctx: RequestContext = ctx_dep,
    ) -> dict[str, Any]:
        """Non-overlapping clips of `min_seconds` to `max_seconds` that start and end on sentence boundaries of the
        transcript, ranked, each with its hook (first sentence), ending (last sentence), an excerpt and the reason.
        Reads stored signals only. 404 for an unknown asset; 422 for bad parameters; 409 without a transcript."""
        try:
            asset = assets.get_asset(ctx.media, asset_id)
        except (TimelineError, MediaError) as exc:
            raise api_error(404, exc) from None
        try:
            return clips.find_clips(
                ctx.media,
                asset.id,
                count=count,
                min_seconds=min_seconds,
                max_seconds=max_seconds,
                target_seconds=target_seconds,
                start=start,
                end=end,
            )
        except clips.NoSignalsError as exc:
            raise api_error(409, exc) from None
        except clips.ClipsError as exc:
            raise api_error(422, exc) from None

    return router
