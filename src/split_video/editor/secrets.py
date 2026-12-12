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
from pydantic import BaseModel, Field

from split_video import edit_ops, redact_secrets, redactions, secret_scan
from split_video.editor.compose import _http as http_error
from split_video.editor.context import RequestContext, make_context_dependency
from split_video.editor.errors import api_error
from split_video.editor.ops import OPS_RESPONSES, OpsResultOut, invalid_response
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


class RedactSecretsRequest(BaseModel):
    asset: str = Field(description="The library asset whose confirmed findings are redacted.")
    pad: float = Field(default=redactions.DEFAULT_PAD, description="Seconds added each side of a finding.")
    region: dict[str, float] | None = Field(
        default=None, description="{x, y, w, h} fractions of the frame for picture redactions; default the whole frame."
    )
    screen_kind: str = "blur"  # blur or box
    spoken: str = "mute"  # mute or bleep


class RedactSecretsResultOut(OpsResultOut):
    redacted: dict[str, Any]  # asset, count, by_kind, pad, finding_revision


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

    @router.post(
        "/compose/projects/{name}/redact-secrets",
        response_model=RedactSecretsResultOut,
        response_model_exclude_none=True,
        responses=OPS_RESPONSES,
    )
    def redact_secrets_route(
        name: str,
        body: RedactSecretsRequest,
        dry_run: bool = False,
        base: int | None = Depends(base_revision),
        ctx: RequestContext = ctx_dep,
    ) -> Any:
        """Redact the CONFIRMED findings of `asset` in the project as ONE edit (one revision, one undo step): picture
        findings become a blur or box, spoken ones a mute or bleep, each widened by `pad`. Flagged and dismissed
        findings are left alone. `dry_run=true` writes nothing. 422 carries the ops report, 409 a stale `If-Match`."""
        try:
            return redact_secrets.apply_confirmed(
                ctx.media,
                ctx.store,
                name,
                body.asset,
                pad=body.pad,
                region=body.region,
                screen_kind=body.screen_kind,
                spoken=body.spoken,
                dry_run=dry_run,
                base_revision=base,
            )
        except edit_ops.OpsInvalidError as exc:
            return invalid_response(exc)
        except RevisionConflictError:
            raise
        except (redactions.RuleViolation, secret_scan.SecretScanError, MediaError) as exc:
            raise api_error(422, exc) from None
        except TimelineError as exc:
            raise http_error(exc) from None

    return router
