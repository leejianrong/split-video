"""`POST /api/v1/reports` and `GET /api/v1/reports`: abuse reports (SPL-233). Adapters over `reports.py`.

Any signed-in caller (browser session or key) may report content, rate limited per account. A report names the content by
`sha256`, by a `media_id` in the caller's own library, or in words. The operator lists and resolves reports on the
server (`split-video admin report ...`); there is no public report route because nothing here is public (see
`docs/hosted/safety.md`).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from split_video.editor.auth import UNAUTHORIZED_RESPONSES, principal_dependency
from split_video.editor.errors import api_error
from split_video.error_catalogue import REGISTRY
from split_video.identity import Principal
from split_video.identity_service import IdentityError
from split_video.reports import ReportError, ReportService
from split_video.store_provider import StoreProvider


class ReportIn(BaseModel):
    reason: str = Field(description="`copyright`, `illegal`, `abuse` or `other`.")
    sha256: str | None = Field(None, description="The content's SHA-256 (64 hex digits), if you know it.")
    media_id: str | None = Field(None, description="A file in your own library; its hash is looked up for you.")
    details: str = Field("", description="What is wrong and where you saw it (at most 2000 characters).")


class ReportOut(BaseModel):
    id: str
    status: str = Field(description="`open`, `resolved` or `dismissed`.")
    reason: str
    details: str
    sha256: str | None
    media_id: str | None
    created_at: float


class ReportListOut(BaseModel):
    reports: list[ReportOut]


def make_router(provider: StoreProvider, reports: ReportService | None) -> APIRouter:
    router = APIRouter(prefix="/reports", tags=["reports"], responses=UNAUTHORIZED_RESPONSES)

    def configured() -> ReportService:
        if reports is None:
            raise api_error(501, IdentityError("reports exist only on a hosted server", "auth.not_configured"))
        return reports

    @router.post("", response_model=ReportOut, status_code=201)
    async def create_report(body: ReportIn, principal: Principal = principal_dependency) -> Any:
        """Report content for the operator to review. Rate limited per account (429 `rate.limited`)."""
        service = configured()
        media = provider.media_store(principal)
        try:
            return await run_in_threadpool(
                lambda: service.create(
                    principal.id,
                    media,
                    reason=body.reason,
                    details=body.details,
                    sha256=body.sha256,
                    media_id=body.media_id,
                )
            )
        except ReportError as exc:
            raise api_error(REGISTRY[exc.error_code].status, exc) from None

    @router.get("", response_model=ReportListOut)
    async def my_reports(principal: Principal = principal_dependency) -> Any:
        """The reports you made, newest first, with their status. You never see anyone else's."""
        service = configured()
        return {"reports": await run_in_threadpool(service.mine, principal.id)}

    return router
