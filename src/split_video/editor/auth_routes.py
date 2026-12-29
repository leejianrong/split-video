"""HTTP routes of hosted sign-in: `/api/v1/auth/*`. Adapters over `IdentityService` and `OidcClient`; the rules live there.

Sign-in is OIDC authorization code with PKCE. `GET /auth/login` and `GET /auth/callback` are the only routes reachable
without credentials (`PUBLIC_PATHS`). The callback ends in a session cookie (`__Host-sv_session`: Secure, HttpOnly,
SameSite=Lax); the browser app then reads the CSRF token from `GET /auth/session` and sends it as `X-CSRF-Token` on every
change. In local mode, where no `HostedAuth` is configured, every route answers 501 `auth.not_configured`.
"""

from __future__ import annotations

import secrets
from typing import Any

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool
from starlette.responses import RedirectResponse, Response

from split_video.editor.auth import UNAUTHORIZED_RESPONSES, principal_dependency
from split_video.editor.errors import api_error
from split_video.editor.identity_auth import HostedAuth
from split_video.identity import Principal
from split_video.identity_service import IdentityError
from split_video.oidc import OidcError, new_pkce, seal, unseal

LOGIN_COOKIE = "sv_login"
LOGIN_TTL = 600.0
AUTH_PATH = "/api/v1/auth"


class AccountOut(BaseModel):
    id: str
    name: str | None = None
    email: str | None = None


class AuthSessionOut(BaseModel):
    account: AccountOut
    credential: str  # session | key
    scopes: list[str]
    csrf_token: str | None = None  # for a session: send it as `X-CSRF-Token` on every change


class LogoutOut(BaseModel):
    signed_out: bool = True


class _NotConfigured(Exception):
    error_code = "auth.not_configured"


def safe_return_path(value: str | None, default: str) -> str:
    """Only a path on this server: starts with one `/`, no scheme, host or backslash tricks."""
    if not value or not value.startswith("/") or value.startswith("//") or "\\" in value or "\n" in value:
        return default
    return value


def make_public_router(hosted: HostedAuth | None) -> APIRouter:
    router = APIRouter(prefix="/auth", tags=["auth"])

    def configured() -> HostedAuth:
        if hosted is None or hosted.oidc is None:
            raise api_error(501, _NotConfigured("sign-in is not configured on this server"))
        return hosted

    @router.get(
        "/login",
        status_code=302,
        response_class=RedirectResponse,
        responses={302: {"description": "Redirect to the identity provider."}},
    )
    def login(return_to: str | None = Query(None, description="A path on this server to open after signing in.")):
        """Start the sign-in: redirect to the identity provider (authorization code with PKCE)."""
        h = configured()
        assert h.oidc is not None
        state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        verifier, challenge = new_pkce()
        try:
            url = h.oidc.authorization_url(state, nonce, challenge)
        except OidcError as exc:
            raise api_error(502, _LoginFailed(str(exc))) from None
        flow = seal(
            h.flow_secret,
            {
                "state": state,
                "nonce": nonce,
                "verifier": verifier,
                "return_to": safe_return_path(return_to, h.default_return),
            },
            LOGIN_TTL,
        )
        response = RedirectResponse(url, status_code=302)
        response.set_cookie(
            LOGIN_COOKIE,
            flow,
            max_age=int(LOGIN_TTL),
            path=AUTH_PATH,
            secure=h.secure_cookies,
            httponly=True,
            samesite="lax",
        )
        return response

    @router.get(
        "/callback",
        status_code=302,
        response_class=RedirectResponse,
        responses={302: {"description": "Redirect into the app, with the session cookie set."}},
    )
    async def callback(
        request: Request,
        code: str | None = None,
        state: str | None = None,
        error: str | None = None,
    ):
        """The identity provider sends the browser back here: finish the sign-in and start a session."""
        h = configured()
        assert h.oidc is not None
        oidc = h.oidc
        flow = unseal(h.flow_secret, request.cookies.get(LOGIN_COOKIE, ""))
        if flow is None or error or not code or not state or not secrets.compare_digest(state, str(flow["state"])):
            raise api_error(400, _LoginFailed("the sign-in attempt is missing, expired or does not match"))

        def finish() -> tuple[str, str]:
            claims = oidc.verify_id_token(oidc.exchange_code(code, str(flow["verifier"])), str(flow["nonce"]))
            account = h.service.sign_in(claims)
            token, _ = h.service.start_session(account)
            return token, str(flow["return_to"])

        try:
            token, return_to = await run_in_threadpool(finish)
        except IdentityError as exc:
            raise api_error(403, exc) from None
        except OidcError as exc:
            raise api_error(400, _LoginFailed(str(exc))) from None
        response = RedirectResponse(safe_return_path(return_to, h.default_return), status_code=302)
        response.set_cookie(
            h.session_cookie,
            token,
            max_age=int(h.service.session_ttl),
            path="/",
            secure=h.secure_cookies,
            httponly=True,
            samesite="lax",
        )
        response.delete_cookie(LOGIN_COOKIE, path=AUTH_PATH)
        return response

    return router


class _LoginFailed(Exception):
    error_code = "auth.login_failed"


def make_router(hosted: HostedAuth | None) -> APIRouter:
    """The routes that need a signed-in caller (the app includes them with the authentication guard)."""
    router = APIRouter(prefix="/auth", tags=["auth"], responses=UNAUTHORIZED_RESPONSES)

    def configured() -> HostedAuth:
        if hosted is None:
            raise api_error(501, _NotConfigured("sign-in is not configured on this server"))
        return hosted

    @router.get("/session", response_model=AuthSessionOut)
    def get_session(request: Request, principal: Principal = principal_dependency) -> Any:
        """Who is signed in, and for a browser session the CSRF token to send with every change."""
        configured()
        account = request.state.account
        return AuthSessionOut(
            account=AccountOut(id=account.id, name=account.name, email=account.email),
            credential=principal.credential,
            scopes=sorted(principal.scopes),
            csrf_token=getattr(request.state, "csrf_token", None) if principal.credential == "session" else None,
        )

    @router.post("/logout", response_model=LogoutOut)
    def logout(request: Request, response: Response, principal: Principal = principal_dependency) -> LogoutOut:
        """End this browser session (and clear its cookie)."""
        h = configured()
        token = getattr(request.state, "session_token", None)
        if token:
            h.service.end_session(token)
        response.delete_cookie(h.session_cookie, path="/")
        return LogoutOut()

    return router
