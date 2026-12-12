"""HTTP route for the sections of an asset (see `sections.py`).

`GET /assets/{id}/sections?min_seconds=&max_seconds=&context_seconds=&min_strength=&dead_stretches=&dead_preset=`
returns minutes-long sections of a recording (topic or activity changes), each with the signals it was judged on and a
ranking score; every section is `{start, end, ...}`, so a list of them is a valid `keep` for the condensed plan. It
reads stored documents only. 404 for an unknown asset, 422 for bad parameters, 409 when no transcript, on-screen text
or scene data is stored (the message names what to run). The CLI (`sections --json`) and MCP (`find_sections`)
return the same JSON.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from split_video import assets, sections
from split_video.editor.context import RequestContext, make_context_dependency
from split_video.editor.errors import api_error
from split_video.media_store import MediaError
from split_video.store_provider import StoreProvider
from split_video.timeline import TimelineError


class SectionSignalsOut(BaseModel):
    words: int | None  # null when no transcript is stored
    words_per_minute: float | None
    activity_mean: float | None  # null when no scene data is stored
    activity_max: float | None
    silence_share: float | None  # null without a silence scan
    dead_share: float  # the share of the section inside a dead stretch
    scene_cuts: int | None


class SectionOut(BaseModel):
    index: int  # from 1, in time order
    start: float
    end: float
    duration: float
    rank: int  # 1 is the section the score likes best
    score: float
    score_parts: dict[str, float]
    title_hint: str
    key_terms: list[str]  # words said here more than in the other sections
    screen_terms: list[str]  # words on screen here more than in the other sections
    opening: str  # the first words spoken
    starts_because: list[str]
    signals: SectionSignalsOut


class SectionsOut(BaseModel):
    """`sections.find_sections` (version 1); documented in docs/analysis.md."""

    version: int
    asset: str
    params: dict[str, Any]
    signals: dict[str, Any]  # {available, missing, used}
    sections: list[SectionOut]
    total_seconds: float
    notes: list[str]


def make_router(provider: StoreProvider) -> APIRouter:
    router = APIRouter()
    ctx_dep = Depends(make_context_dependency(provider))

    @router.get("/assets/{asset_id}/sections", response_model=SectionsOut)
    def get_sections(
        asset_id: str,
        min_seconds: float | None = None,
        max_seconds: float | None = None,
        target_seconds: float | None = None,
        context_seconds: float | None = None,
        min_strength: float | None = None,
        dead_stretches: bool = True,
        dead_preset: str = "default",
        ctx: RequestContext = ctx_dep,
    ) -> dict[str, Any]:
        """Minutes-long sections of the recording (about `target_seconds` each, default 300; never under `min_seconds` 120
        or over `max_seconds` 600), cut where the topic, the on-screen text or
        the scene activity changes and never through a dead stretch, each with the signals it was judged on and a
        `score` that ranks how worth keeping it is. Reads stored signals only: without a transcript, on-screen text or
        scene data those are not judged (see `notes`). 404 for an unknown asset; 422 for bad parameters; 409 when none of
        the three is stored."""
        try:
            asset = assets.get_asset(ctx.media, asset_id)
        except (TimelineError, MediaError) as exc:
            raise api_error(404, exc) from None
        try:
            return sections.find_sections(
                ctx.media,
                asset.id,
                min_seconds=min_seconds,
                max_seconds=max_seconds,
                target_seconds=target_seconds,
                context_seconds=context_seconds,
                min_strength=min_strength,
                dead_stretches=dead_stretches,
                dead_preset=dead_preset,
            )
        except sections.NoSignalsError as exc:
            raise api_error(409, exc) from None
        except sections.SectionError as exc:
            raise api_error(422, exc) from None

    return router
