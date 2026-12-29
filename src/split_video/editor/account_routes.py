"""The caller's own account: `GET /account/export` and `POST /account/close` (SPL-215). Adapters over `lifecycle.py`.

Export is the way out: the account's projects in the sidecar format and a presigned link for every original and render.
Closing ends the account's sessions and keys at once and schedules its data for deletion 30 days later (the retention
sweep; an operator can reopen it before then). Closing needs a browser session: a key cannot close the account.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from split_video import lifecycle
from split_video.editor.auth import UNAUTHORIZED_RESPONSES, principal_dependency
from split_video.editor.errors import api_error
from split_video.editor.identity_auth import HostedAuth
from split_video.identity import Principal
from split_video.identity_service import IdentityError
from split_video.store_provider import StoreProvider


class ExportProjectOut(BaseModel):
    kind: str
    project_id: str
    filename: str = Field(description="The sidecar file name this project is stored under in the public format.")
    document: dict[str, Any] = Field(description="The sidecar file's JSON, unchanged.")
    history: dict[str, Any] | None = Field(None, description="The undo log, if there is one.")


class ExportMediaOut(BaseModel):
    media_id: str
    size: int
    modified: float
    url: str | None = Field(None, description="A presigned download link (it expires; ask again).")


class ExportOut(BaseModel):
    account: str
    generated_at: float
    expires_in: int
    projects: list[ExportProjectOut]
    media: list[ExportMediaOut]
    media_bytes: int
    note: str


class CloseIn(BaseModel):
    confirm: str = Field(description="Your account id (`GET /auth/session`): closing cannot be done by accident.")


class CloseOut(BaseModel):
    closed: bool = True
    delete_after_days: int = lifecycle.CLOSED_DAYS


def make_router(provider: StoreProvider, hosted: HostedAuth | None) -> APIRouter:
    router = APIRouter(prefix="/account", tags=["account"], responses=UNAUTHORIZED_RESPONSES)

    def configured() -> HostedAuth:
        if hosted is None:
            raise api_error(501, IdentityError("accounts exist only on a hosted server", "auth.not_configured"))
        return hosted

    @router.get("/export", response_model=ExportOut)
    async def export_account(
        principal: Principal = principal_dependency,
        expires_in: int = Query(
            lifecycle.EXPORT_LINK_SECONDS, ge=1, le=lifecycle.EXPORT_LINK_SECONDS, description="Seconds the links work."
        ),
    ) -> Any:
        """Everything you have here: your projects in the sidecar format (unchanged) and a download link for each
        original and render. Derived files (proxies, thumbnails) are left out: they are rebuilt from the originals."""
        configured()
        store, media = provider.project_store(principal), provider.media_store(principal)
        documents = getattr(store, "export_documents", None)
        return await run_in_threadpool(
            lambda: lifecycle.export_manifest(media, principal.id, documents() if documents else [], expires_in)
        )

    @router.post("/close", response_model=CloseOut)
    def close_account(body: CloseIn, request: Request, principal: Principal = principal_dependency) -> Any:
        """Close your account: sessions and keys end now, and your data is deleted 30 days later unless an operator
        reopens it. Export first. Needs a browser session."""
        h = configured()
        if principal.credential != "session":
            raise api_error(403, IdentityError("an API key cannot close the account", "auth.session_required"))
        account = request.state.account
        if body.confirm != account.id:
            raise api_error(422, ValueError("confirm must be your account id"))
        h.service.close_account(account)
        return CloseOut()

    return router
