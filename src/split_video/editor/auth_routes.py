"""HTTP routes of hosted sign-in: `/api/v1/auth/*`. Adapters over `IdentityService` and `OidcClient`; the rules live there.

Sign-in is OIDC authorization code with PKCE. `GET /auth/login` and `GET /auth/callback` are the only routes reachable
without credentials (`PUBLIC_PATHS`). The callback ends in a session cookie (`__Host-sv_session`: Secure, HttpOnly,
SameSite=Lax); the browser app then reads the CSRF token from `GET /auth/session` and sends it as `X-CSRF-Token` on every
change. In local mode, where no `HostedAuth` is configured, every route answers 501 `auth.not_configured`.
"""

from __future__ import annotations

import html
import json
import secrets
import urllib.parse
from typing import Any

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from split_video.editor.auth import UNAUTHORIZED_RESPONSES, principal_dependency
from split_video.editor.errors import api_error
from split_video.editor.identity_auth import HostedAuth
from split_video.identity import Principal
from split_video.identity_service import (
    DEFAULT_KEY_DAYS,
    DEVICE_TTL_SECONDS,
    MAX_KEY_DAYS,
    DeviceError,
    IdentityError,
)
from split_video.oidc import OidcError, new_pkce, seal, unseal

LOGIN_COOKIE = "sv_login"
LOGIN_TTL = 600.0
AUTH_PATH = "/api/v1/auth"


class AccountOut(BaseModel):
    id: str
    name: str | None = None
    email: str | None = None


class AuthConfigOut(BaseModel):
    signup: str = Field(
        description="`invite`: a new person needs an invite code (the sign-in screen asks for it); `open`: the "
        "identity provider is the only gate; `closed`: nobody new can sign up (an allow-list may still apply)."
    )


class AuthSessionOut(BaseModel):
    account: AccountOut
    admin: bool = Field(False, description="True when the account may use the `/admin` routes.")
    credential: str  # session | key
    scopes: list[str]
    csrf_token: str | None = None  # for a session: send it as `X-CSRF-Token` on every change


class LogoutOut(BaseModel):
    signed_out: bool = True


class KeyOut(BaseModel):
    id: str
    name: str
    prefix: str = Field(
        description="The first characters of the key, to tell keys apart. The rest is never shown again."
    )
    scopes: list[str]
    created_at: float
    expires_at: float
    last_used_at: float | None = None
    revoked_at: float | None = None


class KeyCreateIn(BaseModel):
    name: str = Field(description="A label for you, for example `my agent`.")
    scopes: list[str] = Field(default_factory=lambda: ["read"], description="`read`, `write` and/or `render`.")
    expires_in_days: int = Field(DEFAULT_KEY_DAYS, description=f"1 to {MAX_KEY_DAYS}; keys always expire.")


class KeyCreatedOut(KeyOut):
    secret: str = Field(
        description="The key. Shown once, here; only its hash is stored. Send it as `Authorization: Bearer <key>`."
    )


class KeyListOut(BaseModel):
    keys: list[KeyOut]


class DeviceCodeOut(BaseModel):
    device_code: str = Field(description="Secret the CLI polls with. Not for the person.")
    user_code: str = Field(description="What the person confirms in the browser, like `BCDF-GHJK`.")
    verification_uri: str
    verification_uri_complete: str
    expires_in: int
    interval: int = Field(description="Seconds to wait between polls.")


class DeviceTokenOut(BaseModel):
    access_token: str = Field(description="An API key. Shown once.")
    token_type: str = "Bearer"
    expires_in: int
    scope: str


class DeviceApproveIn(BaseModel):
    user_code: str
    approve: bool = True


class DeviceApproveOut(BaseModel):
    decided: bool = Field(description="False when the code is unknown, expired or already decided.")
    approved: bool


class _NotConfigured(Exception):
    error_code = "auth.not_configured"


def safe_return_path(value: str | None, default: str) -> str:
    """Only a path on this server: starts with one `/`, no scheme, host or backslash tricks."""
    if not value or not value.startswith("/") or value.startswith("//") or "\\" in value or "\n" in value:
        return default
    return value


async def read_params(request: Request) -> dict[str, str]:
    """A form-encoded (RFC 8628, HTML forms) or JSON request body as a dict of strings."""
    body = await request.body()
    if request.headers.get("content-type", "").startswith("application/json"):
        try:
            data = json.loads(body or b"{}")
        except ValueError:
            return {}
        return {k: str(v) for k, v in data.items()} if isinstance(data, dict) else {}
    return {k: v[0] for k, v in urllib.parse.parse_qs(body.decode("utf-8", "replace")).items()}


def make_public_router(hosted: HostedAuth | None) -> APIRouter:
    router = APIRouter(prefix="/auth", tags=["auth"])

    def configured() -> HostedAuth:
        if hosted is None or hosted.oidc is None:
            raise api_error(501, _NotConfigured("sign-in is not configured on this server"))
        return hosted

    def start_login(return_to: str | None, invite: str | None, status: int) -> RedirectResponse:
        h = configured()
        assert h.oidc is not None
        state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        verifier, challenge = new_pkce()
        try:
            url = h.oidc.authorization_url(state, nonce, challenge)
        except OidcError as exc:
            raise api_error(502, _LoginFailed(str(exc))) from None
        flow = {
            "state": state,
            "nonce": nonce,
            "verifier": verifier,
            "return_to": safe_return_path(return_to, h.default_return),
        }
        if invite and invite.strip():
            flow["invite"] = invite.strip()[:200]  # sealed in the login cookie only: never in a URL, a log or the state
        response = RedirectResponse(url, status_code=status)
        response.set_cookie(
            LOGIN_COOKIE,
            seal(h.flow_secret, flow, LOGIN_TTL),
            max_age=int(LOGIN_TTL),
            path=AUTH_PATH,
            secure=h.secure_cookies,
            httponly=True,
            samesite="lax",
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @router.get(
        "/login",
        status_code=302,
        response_class=RedirectResponse,
        responses={302: {"description": "Redirect to the identity provider."}},
    )
    def login(return_to: str | None = Query(None, description="A path on this server to open after signing in.")):
        """Start the sign-in: redirect to the identity provider (authorization code with PKCE). A person with an
        invite code signs in with `POST /auth/login` instead, so the code is never in a URL."""
        return start_login(return_to, None, 302)

    @router.post(
        "/login",
        status_code=303,
        response_class=RedirectResponse,
        responses={303: {"description": "Redirect to the identity provider."}},
        openapi_extra={
            "requestBody": {
                "required": False,
                "content": {
                    "application/x-www-form-urlencoded": {
                        "schema": {
                            "type": "object",
                            "properties": {
                                "invite": {"type": "string", "description": "An invite code (new accounts only)."},
                                "return_to": {"type": "string", "description": "A path on this server."},
                            },
                        }
                    }
                },
            }
        },
    )
    async def login_with_invite(request: Request):
        """Start the sign-in with an invite code, sent as a form field (`invite`, and `return_to`) so it is not in a
        URL or a log line. The code is sealed into the login cookie and spent only if the person is new and the
        provider vouches for them; an existing account signs in as always and the code stays unspent."""
        form = await read_params(request)
        return start_login(form.get("return_to"), form.get("invite"), 303)

    @router.get("/config", response_model=AuthConfigOut)
    def auth_config() -> AuthConfigOut:
        """What the sign-in screen needs before anyone is signed in: whether to ask for an invite code."""
        return AuthConfigOut(signup=configured().service.signup_mode())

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
            account = h.service.sign_in(claims, str(flow["invite"]) if flow.get("invite") else None)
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

    @router.post("/device/code", response_model=DeviceCodeOut)
    async def device_code(request: Request) -> Any:
        """RFC 8628 device authorization request, for `split-video login`. Form fields (or JSON): `scope` (space
        separated, default all of `read write render`) and `client_name` (shown when the person approves)."""
        h = configured()
        form = await read_params(request)
        try:
            code, record = h.service.start_device(form.get("client_name", ""), form.get("scope", "").split())
        except IdentityError as exc:
            raise api_error(422, exc) from None
        base = (h.origin or str(request.base_url).rstrip("/")) + f"{AUTH_PATH}/device"
        shown = f"{record.user_code[:4]}-{record.user_code[4:]}"
        return DeviceCodeOut(
            device_code=code,
            user_code=shown,
            verification_uri=base,
            verification_uri_complete=f"{base}?user_code={shown}",
            expires_in=DEVICE_TTL_SECONDS,
            interval=record.interval,
        )

    @router.post(
        "/device/token",
        response_model=DeviceTokenOut,
        responses={
            400: {
                "description": 'RFC 8628 error: `{"error": "authorization_pending" | "slow_down" | "access_denied" | "expired_token" | "invalid_grant" | "unsupported_grant_type"}`.'
            }
        },
    )
    async def device_token(request: Request) -> Any:
        """RFC 8628 token request: poll with `grant_type=urn:ietf:params:oauth:grant-type:device_code` and the
        `device_code`. Answers 400 `authorization_pending` until the person approves, then returns an API key once."""
        h = configured()
        form = await read_params(request)
        if form.get("grant_type") != DEVICE_GRANT:
            return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)
        try:
            record, secret = await run_in_threadpool(h.service.poll_device, form.get("device_code", ""))
        except DeviceError as exc:
            return JSONResponse({"error": exc.error}, status_code=400, headers={"Cache-Control": "no-store"})
        return JSONResponse(
            DeviceTokenOut(
                access_token=secret,
                expires_in=int(record.expires_at - record.created_at),
                scope=" ".join(record.scopes),
            ).model_dump(),
            headers={"Cache-Control": "no-store"},
        )

    @router.get("/device", response_class=HTMLResponse, include_in_schema=False)
    def device_page(user_code: str = "") -> HTMLResponse:
        """The page the person opens to approve a CLI sign-in. It holds no data: it asks `/auth/session` whether the
        browser is signed in, and approves with the session's CSRF token."""
        configured()
        return HTMLResponse(DEVICE_PAGE.replace("__USER_CODE__", html.escape(user_code[:20], quote=True)))

    return router


DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"

DEVICE_PAGE = """<!doctype html><meta charset="utf-8"><title>Sign in the split-video CLI</title>
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="referrer" content="no-referrer">
<style>body{font:16px system-ui;max-width:30rem;margin:4rem auto;padding:0 1rem}input,button{font:inherit;padding:.5rem}</style>
<h1>Sign in the split-video CLI</h1><div id="out">Checking your session...</div>
<script>
const out = document.getElementById("out");
const initial = "__USER_CODE__";
function el(tag, text) { const e = document.createElement(tag); if (text) e.textContent = text; return e; }
async function main() {
  const r = await fetch("/api/v1/auth/session", { credentials: "same-origin" });
  if (r.status !== 200) {
    const a = el("a", "Sign in to continue");
    a.href = "/api/v1/auth/login?return_to=" + encodeURIComponent(location.pathname + location.search);
    out.replaceChildren(a); return;
  }
  const s = await r.json();
  const input = el("input"); input.value = initial; input.placeholder = "BCDF-GHJK"; input.autocomplete = "off";
  const yes = el("button", "Approve"), no = el("button", "Deny");
  out.replaceChildren(el("p", "Signed in as " + (s.account.email || s.account.name || s.account.id) + ". Does the terminal show this code?"), input, yes, no);
  async function decide(approve) {
    const d = await fetch("/api/v1/auth/device/approve", { method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": s.csrf_token },
      body: JSON.stringify({ user_code: input.value, approve }) });
    const body = d.ok ? await d.json() : { decided: false };
    out.replaceChildren(el("p", body.decided ? (approve ? "Approved. You can close this tab." : "Denied.") : "That code is unknown or expired."));
  }
  yes.onclick = () => decide(true); no.onclick = () => decide(false);
}
main();
</script>"""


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
            admin=account.admin,
            credential=principal.credential,
            scopes=sorted(principal.scopes),
            csrf_token=getattr(request.state, "csrf_token", None) if principal.credential == "session" else None,
        )

    @router.post("/logout", response_model=LogoutOut)
    def logout(request: Request, response: Response, principal: Principal = principal_dependency) -> LogoutOut:
        """End this browser session (and clear its cookie), or revoke the API key the request was made with
        (`split-video logout`)."""
        h = configured()
        token = getattr(request.state, "session_token", None)
        if token:
            h.service.end_session(token)
        key_id = getattr(request.state, "key_id", None)
        if key_id:
            h.service.revoke_key(request.state.account, key_id)
        response.delete_cookie(h.session_cookie, path="/")
        return LogoutOut()

    def session_only(request: Request, principal: Principal) -> HostedAuth:
        """Keys are managed from a signed-in browser session; a key cannot mint, list or revoke keys."""
        h = configured()
        if principal.credential != "session":
            raise api_error(403, IdentityError("an API key cannot manage keys", "auth.session_required"))
        return h

    def key_out(record: Any) -> KeyOut:
        return KeyOut(
            id=record.id,
            name=record.name,
            prefix=record.prefix,
            scopes=list(record.scopes),
            created_at=record.created_at,
            expires_at=record.expires_at,
            last_used_at=record.last_used_at,
            revoked_at=record.revoked_at,
        )

    @router.post("/keys", response_model=KeyCreatedOut, status_code=201)
    def create_key(
        body: KeyCreateIn, request: Request, response: Response, principal: Principal = principal_dependency
    ) -> Any:
        """Create an API key for agents: scoped (`read`, `write`, `render`), expiring and revocable. The secret is in
        this response only. Needs a browser session."""
        h = session_only(request, principal)
        try:
            record, secret = h.service.create_key(request.state.account, body.name, body.scopes, body.expires_in_days)
        except IdentityError as exc:
            raise api_error(422, exc) from None
        response.headers["Cache-Control"] = "no-store"
        return KeyCreatedOut(**key_out(record).model_dump(), secret=secret)

    @router.get("/keys", response_model=KeyListOut)
    def list_keys(request: Request, principal: Principal = principal_dependency) -> KeyListOut:
        """Your API keys, newest first, with when each was last used. Never the secrets. Needs a browser session."""
        h = session_only(request, principal)
        return KeyListOut(keys=[key_out(k) for k in h.service.list_keys(request.state.account)])

    @router.delete("/keys/{key_id}", response_model=KeyOut)
    def revoke_key(key_id: str, request: Request, principal: Principal = principal_dependency) -> KeyOut:
        """Revoke one of your keys at once. Another account's key id is 404. Needs a browser session."""
        h = session_only(request, principal)
        try:
            return key_out(h.service.revoke_key(request.state.account, key_id))
        except IdentityError as exc:
            raise api_error(404, exc) from None

    @router.post("/device/approve", response_model=DeviceApproveOut)
    def approve_device(body: DeviceApproveIn, request: Request, principal: Principal = principal_dependency) -> Any:
        """Approve or deny a CLI sign-in (`split-video login`) by its `user_code`. Needs a browser session."""
        h = session_only(request, principal)
        decided = h.service.decide_device(request.state.account, body.user_code, body.approve)
        return DeviceApproveOut(decided=decided, approved=decided and body.approve)

    return router
