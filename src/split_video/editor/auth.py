"""Request authentication for the HTTP API: who is calling, and the optional bearer token.

By default (no `SPLIT_VIDEO_TOKEN`) the server is in local mode: nothing is checked and every
request is `LOCAL_PRINCIPAL`. With a token configured every request under `/api/`
must carry `Authorization: Bearer <token>`, or it gets a 401. The check is an ASGI middleware over
those two prefixes (`AuthMiddleware`), so a route added later cannot forget it. The built
frontend, `/openapi.json` and the docs UI stay public.

In hosted mode (`identity_auth.py`) each request is a signed-in user: a browser session cookie or, for agents, an API
key. Four more rules are enforced here, before routing, so a route added later cannot forget them: the few
`PUBLIC_PATHS` (sign-in) skip authentication; a credential's `scopes` must cover the method and path
(`required_scope`); a request authenticated by cookie that changes something must carry the session's CSRF token in
`X-CSRF-Token` (bearer-authenticated requests are not exposed to CSRF and are exempt); and an `Origin` header, when
present on such a request, must be the deployment's own.

Known limitation: browsers cannot attach an Authorization header to `<video src>` or
`EventSource`, and the bundled UI sends no token, so with a token set the bundled UI cannot use
the API. Token mode is for agents, API clients and hosted deployments.

An `Authenticator` decides who a request is (`None` = not authenticated). `create_app` takes
one, so tests and hosted deployments can supply their own; `TokenAuth` maps tokens to principals
(the env-based one has a single shared token, but several named tokens fit the same class).
"""

from __future__ import annotations

import hmac
import os
import re
from collections.abc import Mapping
from dataclasses import replace
from typing import Protocol, runtime_checkable

from fastapi import Depends, Request
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from split_video.identity import LOCAL_PRINCIPAL, Principal, acting_as
from split_video.identity_service import IdentityError
from split_video.limits import Governor, LimitError

TOKEN_ENV = "SPLIT_VIDEO_TOKEN"
PROTECTED_PREFIXES = ("/api/",)
UNAUTHORIZED_ERROR = "unauthorized"
FORBIDDEN_ERROR = "forbidden"
CSRF_HEADER = "x-csrf-token"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
SHARE_PATH_PREFIX = "/api/v1/share/"

# Reachable without credentials: starting and finishing a sign-in. Everything else under /api/ authenticates first.
PUBLIC_PATHS = frozenset(
    {
        "/api/v1/auth/login",
        "/api/v1/auth/callback",
        # What the sign-in screen needs to know before anyone is signed in: whether an invite code is asked for.
        "/api/v1/auth/config",
        # The device flow (RFC 8628): the CLI has no credential yet; the approval page signs the person in itself.
        "/api/v1/auth/device",
        "/api/v1/auth/device/code",
        "/api/v1/auth/device/token",
    }
)

# Starting one of these needs the `render` scope (they run ffmpeg to produce output files); any other change needs `write`.
RENDER_PATHS = re.compile(
    r"^/api/v1/(compose/export|compose/render-queue|compose/projects/[^/]+/render|assets/[^/]+/(split|highlights-video))$"
)

SECURITY_SCHEME = "bearerAuth"
SECURITY_DESCRIPTION = (
    "`Authorization: Bearer <token>`. Required only when the server is started with SPLIT_VIDEO_TOKEN set; "
    "without it the API is open (local single-user mode) and a stray header is ignored."
)


class UnauthorizedOut(BaseModel):
    detail: str
    error: str = UNAUTHORIZED_ERROR


class Unauthorized(Exception):
    """The request is not authenticated; the app answers 401."""


def required_scope(method: str, path: str) -> str:
    if method.upper() in SAFE_METHODS or path == "/api/v1/auth/logout":  # a key may always revoke itself
        return "read"
    return "render" if RENDER_PATHS.match(path) else "write"


def limit_response(exc: LimitError) -> JSONResponse:
    """429 (503 for a full queue) with the catalogue's `code`, `message`, `fix` and `details`, and `Retry-After`."""
    from split_video.editor.errors import body_of
    from split_video.error_catalogue import describe

    return JSONResponse(
        status_code=exc.status_for_code(),
        content=body_of(describe(exc)),
        headers={"Retry-After": exc.retry_after_header},
    )


def identity_refusal(exc: IdentityError) -> JSONResponse:
    """403 (or the catalogue's status) with the catalogue's `code`, `message` and `fix` for an identity refusal."""
    from split_video.editor.errors import body_of
    from split_video.error_catalogue import REGISTRY, describe

    info = describe(exc)
    return JSONResponse(status_code=REGISTRY[info.code].status, content=body_of(info))


def client_address(scope: Scope, governor: Governor) -> str:
    """Who is asking, for the credential-free routes: the configured proxy header (`SPLIT_VIDEO_CLIENT_IP_HEADER`, for
    example `CF-Connecting-IP` behind a Cloudflare tunnel; only set it when a proxy you control always sets it), else
    the socket's peer."""
    header = governor.client_ip_header
    if header:
        for name, value in scope["headers"]:
            if name.decode("latin-1").lower() == header:
                return value.decode("latin-1").split(",")[0].strip() or "unknown"
    client = scope.get("client")
    return client[0] if client else "unknown"


def forbidden_response(detail: str, error: str = FORBIDDEN_ERROR) -> JSONResponse:
    return JSONResponse(status_code=403, content={"detail": detail, "error": error})


def unauthorized_response() -> JSONResponse:
    body = UnauthorizedOut(detail="Missing or invalid bearer token. Send `Authorization: Bearer <token>`.")
    return JSONResponse(status_code=401, content=body.model_dump(), headers={"WWW-Authenticate": "Bearer"})


UNAUTHORIZED_RESPONSES: dict[int | str, dict] = {
    401: {
        "model": UnauthorizedOut,
        "description": "No valid bearer token (only when the server is started with SPLIT_VIDEO_TOKEN).",
    }
}


@runtime_checkable
class Authenticator(Protocol):
    required: bool  # whether requests must authenticate (False: local mode)

    def authenticate(self, request: Request) -> Principal | None:
        """The principal making `request`, or None if it is not authenticated."""
        ...


class LocalAuth:
    """Local mode: no check; everyone is the local user."""

    required = False

    def authenticate(self, request: Request) -> Principal | None:
        return LOCAL_PRINCIPAL


def bearer_token_of(header: str | None) -> str | None:
    """The token in an `Authorization: Bearer <token>` header value, or None if absent, another scheme, or empty."""
    if not header:
        return None
    scheme, _, rest = header.strip().partition(" ")
    token = rest.strip()
    if scheme.lower() != "bearer" or not token:
        return None
    return token


def bearer_token(request: Request) -> str | None:
    """The token in the request's `Authorization: Bearer <token>`, or None."""
    return bearer_token_of(request.headers.get("authorization"))


class TokenAuth:
    """Bearer-token check: `tokens` maps each accepted token to the principal it stands for."""

    required = True

    def __init__(self, tokens: Mapping[str, Principal]) -> None:
        if not tokens or any(not t for t in tokens):
            raise ValueError("TokenAuth needs at least one non-empty token")
        self._tokens = [(t.encode("utf-8"), p) for t, p in tokens.items()]

    @classmethod
    def single(cls, token: str) -> TokenAuth:
        """One shared token; whoever presents it is the `token` principal."""
        return cls({token: Principal(id="token", name="API token", kind="token")})

    def authenticate(self, request: Request) -> Principal | None:
        presented = bearer_token(request)
        if presented is None:
            return None
        candidate = presented.encode("utf-8")
        found: Principal | None = None
        for token, principal in self._tokens:  # no early exit: the time doesn't say which one matched
            if hmac.compare_digest(candidate, token) and found is None:
                found = principal
        return found


def authenticator_from_env(env: Mapping[str, str] | None = None) -> Authenticator:
    """`TokenAuth` if `SPLIT_VIDEO_TOKEN` is set to something (whitespace is stripped), else `LocalAuth`."""
    value = (os.environ if env is None else env).get(TOKEN_ENV, "").strip()
    return TokenAuth.single(value) if value else LocalAuth()


def is_protected(path: str) -> bool:
    return path.startswith(PROTECTED_PREFIXES) or path == "/api"


def is_public(path: str) -> bool:
    return path in PUBLIC_PATHS


class AuthMiddleware:
    """Authenticates every request under `/api/` before routing (401 if it fails), then checks the credential's scope
    and, for a cookie session that changes something, the CSRF token and `Origin` (403).

    On success the principal is on `request.state.principal`."""

    def __init__(self, app: ASGIApp, authenticator: Authenticator, governor: Governor | None = None) -> None:
        self.app = app
        self.authenticator = authenticator
        self.governor = governor

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and is_protected(scope["path"]) and is_public(scope["path"]) and self.governor:
            limited = await run_in_threadpool(self.governor.admit_public, client_address(scope, self.governor))
            if limited is not None:  # the credential-free routes are limited per address, tighter than the rest
                await limit_response(limited)(scope, receive, send)
                return
        if scope["type"] == "http" and is_protected(scope["path"]) and not is_public(scope["path"]):
            request = Request(scope)
            if self.authenticator.required:  # hosted: may query the database, so not on the event loop
                try:
                    principal = await run_in_threadpool(self.authenticator.authenticate, request)
                except IdentityError as exc:  # a genuine credential of a suspended account: 403, not 401
                    await identity_refusal(exc)(scope, receive, send)
                    return
            else:
                principal = self.authenticator.authenticate(request)
            if principal is None:
                await unauthorized_response()(scope, receive, send)
                return
            refusal = self._refusal(request, principal)
            if refusal is not None:
                await refusal(scope, receive, send)
                return
            if self.governor is not None:  # rate limit (and count) the credential's request, after it proved itself
                # a link holder spends the link's budget, not the owner's
                charged = replace(principal, id=f"share:{principal.share_id}") if principal.share_id else principal
                limited = await run_in_threadpool(self.governor.admit, charged)
                if limited is not None:
                    await limit_response(limited)(scope, receive, send)
                    return
            scope.setdefault("state", {})["principal"] = principal
            with acting_as(principal):
                await self.app(scope, receive, send)
            return
        await self.app(scope, receive, send)

    def _refusal(self, request: Request, principal: Principal) -> JSONResponse | None:
        if (principal.credential == "share") != request.url.path.startswith(SHARE_PATH_PREFIX):
            # a share link reaches the `/share/*` routes and nothing else; no other credential has any business there
            return forbidden_response("A share link opens only its own project.", "share_scope")
        need = required_scope(request.method, request.url.path)
        if need not in principal.scopes:
            return forbidden_response(f"This credential does not have the `{need}` scope.", "insufficient_scope")
        if principal.credential == "session" and request.method.upper() not in SAFE_METHODS:
            origin = request.headers.get("origin")
            trusted = getattr(self.authenticator, "trusted_origins", None)
            if origin is not None and trusted is not None and origin not in trusted:
                return forbidden_response("This request comes from another origin.", "csrf")
            expected = getattr(request.state, "csrf_token", None)
            presented = request.headers.get(CSRF_HEADER, "")
            if not expected or not hmac.compare_digest(presented.encode(), str(expected).encode()):
                return forbidden_response("Send the session's CSRF token in `X-CSRF-Token`.", "csrf")
        return None


def current_principal(request: Request) -> Principal:
    """Dependency: the principal making this request (fails closed with 401 if none was resolved)."""
    principal = getattr(request.state, "principal", None)
    if principal is None:
        principal = request.app.state.authenticator.authenticate(request)
        if principal is None:
            raise Unauthorized
        request.state.principal = principal
    return principal


# Use as `principal: Principal = principal_dependency` in route signatures.
principal_dependency = Depends(current_principal)
