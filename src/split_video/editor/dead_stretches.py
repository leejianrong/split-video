"""HTTP route for the dead stretches of an asset (see `dead_stretches.py`).

`GET /assets/{id}/dead-stretches?preset=&min_seconds=&max_words_per_minute=&max_activity=&start=&end=` returns the spans
where speech is sparse and screen activity is low for at least `min_seconds`, each with the signals it was judged on
(`[{start, end, reason, signals}]`, ready for a condensed plan). It reads documents only. 404 for an unknown asset, 422
for bad parameters, 409 when neither a transcript nor scene data is stored (the message names what to run). The CLI
(`dead-stretches --json`) and MCP (`find_dead_stretches`) return the same JSON.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from split_video import assets, dead_stretches
from split_video.editor.context import RequestContext, make_context_dependency
from split_video.editor.errors import api_error
from split_video.media_store import MediaError
from split_video.store_provider import StoreProvider
from split_video.timeline import TimelineError


class DeadSignalsOut(BaseModel):
    words_per_minute: float | None  # null when no transcript is stored
    word_count: int | None
    activity_mean: float | None  # null when no scene data is stored
    activity_max: float | None
    silence_share: float | None  # null without a silence scan; information only


class DeadSpanOut(BaseModel):
    start: float
    end: float
    duration: float
    reason: str
    signals: DeadSignalsOut


class DeadStretchesOut(BaseModel):
    """`dead_stretches.find_dead_stretches` (version 1); documented in docs/analysis.md."""

    version: int
    asset: str
    preset: str
    params: dict[str, Any]
    signals: dict[str, Any]  # {available, missing, used}
    spans: list[DeadSpanOut]
    total_seconds: float
    notes: list[str]


def make_router(provider: StoreProvider) -> APIRouter:
    router = APIRouter()
    ctx_dep = Depends(make_context_dependency(provider))

    @router.get("/assets/{asset_id}/dead-stretches", response_model=DeadStretchesOut)
    def get_dead_stretches(
        asset_id: str,
        preset: str = dead_stretches.DEFAULT_PRESET,
        min_seconds: float | None = None,
        max_words_per_minute: float | None = None,
        max_activity: float | None = None,
        start: float | None = None,
        end: float | None = None,
        ctx: RequestContext = ctx_dep,
    ) -> dict[str, Any]:
        """Spans where speech is sparse (at most `max_words_per_minute`) and screen activity is low (mean at most
        `max_activity`, 0 to 1) for at least `min_seconds`, each with the signals it was judged on. `preset` is default,
        stream or lecture and sets the three thresholds unless given. Without a transcript only the screen is judged
        and without scene data only speech (see `notes`). Reads stored signals only. 404 for an unknown asset; 422 for
        bad parameters; 409 when neither signal is stored."""
        try:
            asset = assets.get_asset(ctx.media, asset_id)
        except (TimelineError, MediaError) as exc:
            raise api_error(404, exc) from None
        try:
            return dead_stretches.find_dead_stretches(
                ctx.media,
                asset.id,
                preset=preset,
                min_seconds=min_seconds,
                max_words_per_minute=max_words_per_minute,
                max_activity=max_activity,
                start=start,
                end=end,
            )
        except dead_stretches.NoSignalsError as exc:
            raise api_error(409, exc) from None
        except dead_stretches.DeadStretchError as exc:
            raise api_error(422, exc) from None

    return router
