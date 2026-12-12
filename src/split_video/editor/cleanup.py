"""HTTP routes for the spoken-word cleanup (see `speech_cleanup.py` and docs/cleanup.md).

`GET /assets/{id}/transcript/cleanup-candidates` lists filler words, repeats and false starts of the stored transcript
as spans to review (404 without a transcript, 422 for a bad setting); nothing is changed. `POST
/compose/projects/{name}/cleanup` applies the candidates the caller kept, plus an optional silence cut, as ONE edit
batch: one revision, one undo step, `?dry_run=true` writes nothing, `If-Match` is the base revision (409 when stale).
The answer is the `/ops` result plus `cleanup`, what was removed and the seconds saved. The CLI (`cleanup-candidates`,
`apply-cleanup`) and MCP (`find_cleanup_candidates`, `apply_cleanup`) return the same JSON.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from split_video import assets, edit_ops, speech_cleanup, transcript_search
from split_video.editor.compose import _http as http_error
from split_video.editor.context import RequestContext, make_context_dependency
from split_video.editor.errors import api_error
from split_video.editor.ops import OPS_RESPONSES, OpsResultOut, invalid_response
from split_video.editor.revisions import base_revision
from split_video.errors import RevisionConflictError
from split_video.media_store import MediaError
from split_video.store_provider import StoreProvider
from split_video.timeline import TimelineError


class CleanupCandidateOut(BaseModel):
    kind: str  # filler | repeat | false_start
    text: str
    first_word: int  # indexes into the transcript's word list (what cut_words takes)
    last_word: int
    start: float  # source seconds
    end: float
    confidence: float
    reason: str
    context_before: str
    context_after: str
    pause_before: float | None
    pause_after: float | None


class CleanupCandidatesOut(BaseModel):
    asset: str
    count: int
    counts: dict[str, int]
    candidates: list[CleanupCandidateOut]
    settings: dict[str, Any]
    notes: list[str]


class SilenceSettings(BaseModel):
    min_silence: float | None = None  # seconds; default 1.0
    keep: float | None = None  # seconds kept on each side of a cut; default 0.25


class CleanupRequest(BaseModel):
    selection: list[dict[str, Any]] = Field(
        default_factory=list,
        description="The candidates to remove, as returned by cleanup-candidates (first_word and last_word are used) "
        "or plain {start, end} source-second spans.",
    )
    silences: SilenceSettings | None = Field(
        default=None, description="Also cut silences (settings as for the cut_silences op; {} takes the defaults)."
    )
    asset: str | None = None  # whose transcript the selection is in (default: the one asset of the main track)
    track: str | None = None
    pad: float | None = None  # cut_words pad


class CleanupResultOut(OpsResultOut):
    cleanup: dict[str, Any]  # words, silences (each the op's detail), source_seconds, output_seconds_saved, ...


def make_router(provider: StoreProvider) -> APIRouter:
    router = APIRouter()
    ctx_dep = Depends(make_context_dependency(provider))

    @router.get("/assets/{asset_id}/transcript/cleanup-candidates", response_model=CleanupCandidatesOut)
    def cleanup_candidates(
        asset_id: str,
        fillers: Annotated[
            list[str] | None, Query(description="Replace the default hesitation list (repeat the key).")
        ] = None,
        contextual: Annotated[
            list[str] | None, Query(description="Replace the contextual fillers (you know, like).")
        ] = None,
        min_probability: float = speech_cleanup.DEFAULT_MIN_PROBABILITY,
        min_confidence: float = speech_cleanup.DEFAULT_MIN_CONFIDENCE,
        pause: float = speech_cleanup.DEFAULT_PAUSE,
        restart_pause: float = speech_cleanup.DEFAULT_RESTART_PAUSE,
        kinds: Annotated[list[str] | None, Query(description="Only these kinds: filler, repeat, false_start.")] = None,
        start: float | None = None,
        end: float | None = None,
        ctx: RequestContext = ctx_dep,
    ) -> CleanupCandidatesOut:
        """Filler words (um, uh, er, ah, hmm; `you know` and `like` only when set off by punctuation or pauses),
        repeated words and false starts in the asset's stored transcript, each with its kind, text, source start and
        end, `first_word` / `last_word`, a confidence and the words around it. Words under `min_probability` are
        never flagged. Whisper often drops fillers when it transcribes; `notes` says so when none are found. 404
        without a transcript, 422 for a bad setting."""
        try:
            asset = assets.get_asset(ctx.media, asset_id)
            return CleanupCandidatesOut(
                **speech_cleanup.find_candidates(
                    ctx.media,
                    asset.id,
                    fillers=fillers,
                    contextual=contextual,
                    min_probability=min_probability,
                    min_confidence=min_confidence,
                    pause=pause,
                    restart_pause=restart_pause,
                    kinds=kinds,
                    start=start,
                    end=end,
                )
            )
        except (TimelineError, MediaError) as exc:
            raise api_error(404, exc) from None
        except transcript_search.TranscriptNotFoundError as exc:
            raise api_error(404, exc) from None
        except transcript_search.TranscriptQueryError as exc:
            raise api_error(422, exc) from None

    @router.post(
        "/compose/projects/{name}/cleanup",
        response_model=CleanupResultOut,
        response_model_exclude_none=True,
        responses=OPS_RESPONSES,
    )
    def apply_cleanup(
        name: str,
        body: CleanupRequest,
        dry_run: bool = False,
        base: int | None = Depends(base_revision),
        ctx: RequestContext = ctx_dep,
    ) -> Any:
        """Apply a reviewed cleanup as ONE edit: the kept `selection` is cut with `cut_words`, then the silences with
        `cut_silences` (when `silences` is given), all or none, one revision and one undo step. With `dry_run=true`
        nothing is written and `cleanup` says what would go and how many seconds it saves. 422 carries the ops
        report, 409 a stale `If-Match` revision."""
        try:
            return speech_cleanup.apply_cleanup(
                ctx.media,
                ctx.store,
                name,
                body.selection,
                body.silences.model_dump(exclude_none=True) if body.silences is not None else None,
                asset=body.asset,
                track=body.track,
                pad=body.pad,
                dry_run=dry_run,
                base_revision=base,
            )
        except edit_ops.OpsInvalidError as exc:
            return invalid_response(exc)
        except RevisionConflictError:
            raise  # the app's handler answers it: 409 with the current revision
        except transcript_search.TranscriptQueryError as exc:
            raise api_error(422, exc) from None
        except TimelineError as exc:
            raise http_error(exc) from None

    return router
