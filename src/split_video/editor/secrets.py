"""HTTP routes for the secrets found in a recording (see `secret_scan.py`).

`GET /assets/{id}/secrets[?status=]` returns the findings stored beside the video with the document's `revision` (0
when nothing was scanned). `POST /assets/{id}/secrets/scan` scans the stored on-screen text and transcript (`sources`
limits it; `If-Match` guards the write) and returns the new document. `POST /assets/{id}/secrets/review` sets the
`status` (`flagged`, `confirmed`, `dismissed`) of the findings `ids`, all or nothing. 404 for an unknown asset, 422 for
an unknown source, status or finding, 409 for a stale revision. A finding never carries the secret itself, only a
masked preview and a fingerprint. The CLI (`secrets`, `secrets-scan`, `secrets-review` with `--json`) and MCP
(`get_secret_findings`, `scan_secrets`, `review_secrets`) return the same JSON.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from split_video import secret_scan
from split_video.editor.context import RequestContext, make_context_dependency
from split_video.editor.errors import api_error
from split_video.editor.revisions import WRITE_RESPONSES, base_revision
from split_video.errors import RevisionConflictError
from split_video.media_store import MediaError
from split_video.store_provider import StoreProvider
from split_video.timeline import AssetNotFoundError, TimelineError


class SecretFindingOut(BaseModel):
    id: str
    source: str  # "screen" or "speech"
    kind: str
    label: str
    start: float
    end: float
    earliest_start: float  # a redaction of an on-screen secret should start here
    frame_time: float | None  # the frame to show a reviewer (GET /assets/{id}/frame?time=); null for speech
    line: int | None  # the 0-based line of the frame's text; null for speech
    preview: str  # masked
    length: int
    fingerprint: str
    status: str  # flagged, confirmed or dismissed


class SecretFindingsOut(BaseModel):
    """`secret_scan.load` (version 1); documented in docs/secret-scan.md."""

    version: int
    revision: int  # writes send it as If-Match
    asset: str
    sources: dict[str, str]  # what the last scan did per source: scanned, no_ocr or no_transcript
    findings: list[SecretFindingOut]


class ScanIn(BaseModel):
    sources: list[str] | None = None  # "screen" and/or "speech"; both when left out


class ReviewIn(BaseModel):
    ids: list[str]
    status: str


def make_router(provider: StoreProvider) -> APIRouter:
    router = APIRouter()
    ctx_dep = Depends(make_context_dependency(provider))

    @router.get("/assets/{asset_id}/secrets", response_model=SecretFindingsOut)
    def get_secrets(asset_id: str, status: str | None = None, ctx: RequestContext = ctx_dep) -> dict[str, Any]:
        """The findings stored for the asset (optionally only those of `status`) with the revision. Empty and revision
        0 when nothing was scanned. 404 unknown asset, 422 unknown status."""
        try:
            return secret_scan.load(ctx.media, asset_id, status=status)
        except AssetNotFoundError as exc:
            raise api_error(404, exc) from None
        except (TimelineError, MediaError) as exc:
            raise api_error(422, exc) from None

    @router.post("/assets/{asset_id}/secrets/scan", response_model=SecretFindingsOut, responses=WRITE_RESPONSES)
    def scan_secrets(
        asset_id: str,
        body: ScanIn | None = None,
        base: int | None = Depends(base_revision),
        ctx: RequestContext = ctx_dep,
    ) -> dict[str, Any]:
        """Scan the stored on-screen text and transcript (`sources` limits it) and merge the hits into the findings;
        review decisions of findings still detected are kept. `If-Match` is the document `revision`. A source without
        stored data says so in `sources` (`no_ocr`, `no_transcript`). 404 unknown asset, 422 unknown source, 409
        stale revision."""
        try:
            return secret_scan.scan(ctx.media, asset_id, body.sources if body else None, base_revision=base)
        except RevisionConflictError:
            raise
        except AssetNotFoundError as exc:
            raise api_error(404, exc) from None
        except (TimelineError, MediaError) as exc:
            raise api_error(422, exc) from None

    @router.post("/assets/{asset_id}/secrets/review", response_model=SecretFindingsOut, responses=WRITE_RESPONSES)
    def review_secrets(
        asset_id: str,
        body: ReviewIn,
        base: int | None = Depends(base_revision),
        ctx: RequestContext = ctx_dep,
    ) -> dict[str, Any]:
        """Set the `status` of the findings `ids` (all or nothing). `If-Match` is the document `revision`. 404 unknown
        asset, 422 unknown status or finding id, 409 stale revision."""
        try:
            return secret_scan.review(ctx.media, asset_id, body.ids, body.status, base_revision=base)
        except RevisionConflictError:
            raise
        except AssetNotFoundError as exc:
            raise api_error(404, exc) from None
        except (TimelineError, MediaError) as exc:
            raise api_error(422, exc) from None

    return router
