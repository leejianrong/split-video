"""Admin routes: `/api/v1/admin/invites` (SPL-241), the ones the invite screen needs. Adapters over `AdminService`.

Admin-only means a signed-in browser session of an account whose `admin` flag is set; an API key never qualifies, and
the flag cannot be set over HTTP (only `split-video admin user make-admin` on the server does). Every action writes an
audit entry (`admin.py`). Anything else an operator does (suspend, purge, takedown, sweep) is CLI only.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from split_video.admin import AdminError, AdminService
from split_video.editor.auth import UNAUTHORIZED_RESPONSES, principal_dependency
from split_video.editor.errors import api_error
from split_video.editor.identity_auth import HostedAuth
from split_video.error_catalogue import REGISTRY
from split_video.identity import Principal
from split_video.identity_service import IdentityError


class InviteOut(BaseModel):
    id: str
    prefix: str = Field(description="The first characters of the code, to tell invites apart.")
    email: str | None = Field(None, description="When set, only a person with this verified email can use it.")
    note: str
    status: str = Field(description="`open`, `used`, `expired` or `revoked`.")
    created_by: str
    created_at: float
    expires_at: float
    used_at: float | None = None
    used_by: str | None = None
    revoked_at: float | None = None


class InviteCreatedOut(InviteOut):
    code: str = Field(description="The invite code. Shown once, here; only its hash is stored.")


class InviteListOut(BaseModel):
    invites: list[InviteOut]


class InviteCreateIn(BaseModel):
    email: str | None = Field(None, description="Bind the invite to this email address (optional).")
    expires_in_days: int = Field(7, description="1 to 90 days.")
    note: str = Field("", description="A reminder for you, for example who it is for (at most 200 characters).")


def make_router(hosted: HostedAuth | None) -> APIRouter:
    router = APIRouter(prefix="/admin", tags=["admin"], responses=UNAUTHORIZED_RESPONSES)

    def admin_of(request: Request, principal: Principal) -> AdminService:
        if hosted is None or hosted.invites is None or hosted.audit is None:
            raise api_error(501, IdentityError("invites are not configured on this server", "auth.not_configured"))
        account = request.state.account
        if principal.credential != "session" or not account.admin:
            raise api_error(403, IdentityError("this needs an administrator", "admin.required"))
        return AdminService(hosted.service, hosted.invites, hosted.audit, account.id, hosted.service.clock)

    def refused(exc: AdminError):
        return api_error(REGISTRY[exc.error_code].status if exc.error_code in REGISTRY else 422, exc)

    @router.post("/invites", response_model=InviteCreatedOut, status_code=201)
    async def create_invite(body: InviteCreateIn, request: Request, principal: Principal = principal_dependency) -> Any:
        """Create an invite. The code is in this response only. Admin only (a browser session)."""
        admin = admin_of(request, principal)
        try:
            return await run_in_threadpool(
                lambda: admin.create_invite(email=body.email, days=body.expires_in_days, note=body.note)
            )
        except AdminError as exc:
            raise refused(exc) from None

    @router.get("/invites", response_model=InviteListOut)
    async def list_invites(request: Request, principal: Principal = principal_dependency) -> Any:
        """Every invite, newest first, with its status. Never the codes. Admin only."""
        admin = admin_of(request, principal)
        return {"invites": await run_in_threadpool(admin.list_invites)}

    @router.delete("/invites/{invite_id}", response_model=InviteOut)
    async def revoke_invite(invite_id: str, request: Request, principal: Principal = principal_dependency) -> Any:
        """Revoke an invite at once (a used invite stays `used`). Admin only."""
        admin = admin_of(request, principal)
        try:
            return await run_in_threadpool(admin.revoke_invite, invite_id)
        except AdminError as exc:
            raise refused(exc) from None

    return router
