"""Share links (SPL-223, docs/hosted/sharing.md). Adapters over `shares.py`.

Owner routes (a session or key of the account that owns the project): `POST` and `GET /compose/projects/{name}/shares`,
`DELETE /compose/projects/{name}/shares/{share_id}`. The token is in the creation answer only.

Link-holder routes, `/share/*`: the caller presents `Authorization: Bearer svs_...` and sees the one project the link was
made for, nothing else. `AuthMiddleware` keeps a link on these paths and keeps every other credential off them; a `view`
link has only the `read` scope, so `POST /share/ops` is refused for it before it gets here. Writes carry `If-Match` and
answer 409 on a stale revision like every other write.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from split_video import assets, edit_ops, proxy, shares
from split_video.editor.auth import UNAUTHORIZED_RESPONSES, principal_dependency
from split_video.editor.compose import ProjectOut, project_out
from split_video.editor.errors import api_error
from split_video.editor.ops import OPS_RESPONSES, OpsResultOut, invalid_response
from split_video.editor.proxies import PlaybackUrlOut
from split_video.editor.revisions import base_revision
from split_video.error_catalogue import REGISTRY
from split_video.errors import RevisionConflictError
from split_video.identity import Principal
from split_video.identity_service import IdentityError
from split_video.media_store import MediaError
from split_video.shares import ShareError, ShareService
from split_video.store_provider import StoreProvider
from split_video.timeline import TimelineError


class ShareIn(BaseModel):
    role: str = Field("view", description="`view` (look only) or `edit` (the project's revisioned writes).")
    expires_in_days: int = Field(shares.DEFAULT_SHARE_DAYS, description=f"1 to {shares.MAX_SHARE_DAYS}.")


class ShareOut(BaseModel):
    id: str
    project: str
    role: str
    prefix: str = Field(description="The first characters of the token, to tell links apart.")
    status: str = Field(description="`active`, `expired` or `revoked`.")
    created_at: float
    expires_at: float
    revoked_at: float | None


class ShareCreatedOut(ShareOut):
    token: str = Field(description="Shown once. Give it to the person as `/app/#/s/<token>`.")


class ShareListOut(BaseModel):
    shares: list[ShareOut]


class SharedProjectOut(BaseModel):
    role: str
    project: ProjectOut


def make_router(provider: StoreProvider, hosted: Any | None) -> APIRouter:
    router = APIRouter(tags=["shares"], responses=UNAUTHORIZED_RESPONSES)

    def service() -> ShareService:
        found = getattr(hosted, "shares", None)
        if found is None:
            raise api_error(501, IdentityError("share links exist only on a hosted server", "auth.not_configured"))
        return found

    async def run(step: Any) -> Any:
        try:
            return await run_in_threadpool(step)
        except ShareError as exc:
            raise api_error(REGISTRY[exc.error_code].status, exc) from None
        except RevisionConflictError:
            raise  # the app's handler answers it: 409 with the current revision
        except TimelineError as exc:  # no such project
            raise api_error(404, exc) from None

    # --- the owner ----------------------------------------------------------------------------------------

    @router.post("/compose/projects/{name}/shares", response_model=ShareCreatedOut, status_code=201)
    async def create_share(name: str, body: ShareIn, principal: Principal = principal_dependency) -> Any:
        """A link to this project for people without an account. The token is in this answer only."""
        projects = provider.project_store(principal)
        return await run(lambda: service().create(principal.id, projects, name, body.role, body.expires_in_days))

    @router.get("/compose/projects/{name}/shares", response_model=ShareListOut)
    async def list_shares(name: str, principal: Principal = principal_dependency) -> Any:
        """The project's links, newest first, without their tokens."""
        projects = provider.project_store(principal)
        return await run(lambda: service().list(principal.id, projects, name))

    @router.delete("/compose/projects/{name}/shares/{share_id}", response_model=ShareOut)
    async def revoke_share(name: str, share_id: str, principal: Principal = principal_dependency) -> Any:
        """Stop a link working now (idempotent)."""
        projects = provider.project_store(principal)
        return await run(lambda: service().revoke(principal.id, projects, name, share_id))

    # --- the link holder ----------------------------------------------------------------------------------

    def holder(principal: Principal = principal_dependency) -> Principal:
        if principal.credential != "share":
            raise HTTPException(status_code=403, detail="this route is for share links")
        return principal

    holder_dep = Depends(holder)

    @router.get("/share/project", response_model=SharedProjectOut)
    async def shared_project(principal: Principal = holder_dep) -> Any:
        """The shared project's timeline and the link's role."""
        store, media = provider.project_store(principal), provider.media_store(principal)

        def step() -> dict[str, Any]:
            project = store.load_existing_timeline(principal.share_project)
            view = project_out(
                media, principal.share_project, project, store.history_state("timeline", principal.share_project)
            )
            return {"role": "edit" if "write" in principal.scopes else "view", "project": view}

        return await run(step)

    @router.post(
        "/share/ops",
        response_model=OpsResultOut,
        response_model_exclude_none=True,
        responses=OPS_RESPONSES,
    )
    async def shared_ops(
        ops: Annotated[Any, Body(description="An ops document, as `POST /compose/projects/{name}/ops`.")],
        base: int | None = Depends(base_revision),
        principal: Principal = holder_dep,
    ) -> Any:
        """Edit links only: apply a batch of timeline edits to the shared project (`add_clip` is refused: a link does not
        reach the owner's other recordings). 409 on a stale `If-Match`."""
        store, media = provider.project_store(principal), provider.media_store(principal)

        def step() -> Any:
            shares.refuse_ops_outside_project(ops)
            try:
                return edit_ops.apply_ops(
                    media, store, edit_ops.with_project(ops, principal.share_project), base_revision=base
                )
            except edit_ops.OpsInvalidError as exc:
                return invalid_response(exc)

        return await run(step)  # a stale `If-Match` is the app's 409 handler's

    @router.get("/share/assets/{asset_id}/proxy/url", response_model=PlaybackUrlOut)
    async def shared_proxy_url(asset_id: str, request: Request, principal: Principal = holder_dep) -> Any:
        """Where to play a recording the shared project uses (a presigned URL on the object store). 404 for any other asset."""
        store, media = provider.project_store(principal), provider.media_store(principal)

        def step() -> dict[str, Any]:
            if asset_id not in shares.asset_ids_of(store.load_existing_timeline(principal.share_project)):
                raise ShareError("this link does not open that recording", "share.not_found")
            try:
                asset = assets.get_asset(media, asset_id)
            except (TimelineError, MediaError) as exc:
                raise ShareError(str(exc), "share.not_found") from None
            found = proxy.playback_url(media, asset, "") if asset.has_video else None
            if found is None or not found["direct"]:
                raise ShareError("no preview is ready for that recording", "share.not_found")
            return found

        return await run(step)

    return router
