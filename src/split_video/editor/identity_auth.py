"""Hosted-mode authentication: a request is a signed-in user, by browser session cookie or API key.

`HostedAuth` bundles what the identity routes and the authenticator share (the `IdentityService`, the OIDC client, the
secret that signs the login-flow cookie, cookie settings). `IdentityAuth` is the `Authenticator` for it. Local mode never
builds either (`editor/auth.py` has `LocalAuth`).

Settings come from the environment (`HostedAuth.from_env`, docs/hosted/identity.md): the `SPLIT_VIDEO_OIDC_*` provider
settings (`oidc.py`), `SPLIT_VIDEO_SESSION_SECRET` (at least 32 characters, signs the login cookie), and who may sign
up: `SPLIT_VIDEO_SIGNUP_EMAILS` (comma-separated allow-list) or `SPLIT_VIDEO_SIGNUP=open`; with neither, no new
account can be created except with an invite (docs/hosted/invites.md) when the app is given an `InviteStore`.
"""

from __future__ import annotations

import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass

from fastapi import Request

from split_video.accounts import ClosedSignup, EmailAllowList, IdentityStore, OpenSignup, SignupGate
from split_video.audit import AuditLog, InMemoryAuditLog
from split_video.editor.auth import bearer_token
from split_video.identity import Principal
from split_video.identity_service import IdentityService, principal_of
from split_video.invites import InviteGate, InviteStore
from split_video.oidc import OidcClient, OidcConfig
from split_video.shares import SHARE_PREFIX, ShareService

SESSION_SECRET_ENV = "SPLIT_VIDEO_SESSION_SECRET"
SIGNUP_EMAILS_ENV = "SPLIT_VIDEO_SIGNUP_EMAILS"
SIGNUP_ENV = "SPLIT_VIDEO_SIGNUP"
SECURE_COOKIE = "__Host-sv_session"  # the __Host- prefix makes the browser insist on Secure, Path=/ and no Domain
PLAIN_COOKIE = "sv_session"  # only for plain-http development, where browsers refuse the prefixed one


def signup_gate_from_env(env: Mapping[str, str]) -> SignupGate:
    if env.get(SIGNUP_ENV, "").strip().lower() == "open":
        return OpenSignup()
    emails = [e for e in env.get(SIGNUP_EMAILS_ENV, "").split(",") if e.strip()]
    return EmailAllowList(emails) if emails else ClosedSignup()


@dataclass
class HostedAuth:
    service: IdentityService
    oidc: OidcClient | None
    flow_secret: bytes
    secure_cookies: bool = True
    default_return: str = "/app/"
    origin: str | None = None  # the deployment's own origin, from the OIDC redirect URI
    invites: InviteStore | None = None  # set when sign-up takes invites (the admin routes need it)
    audit: AuditLog | None = None
    shares: ShareService | None = None  # set when the app takes share links (docs/hosted/sharing.md)

    @property
    def session_cookie(self) -> str:
        return SECURE_COOKIE if self.secure_cookies else PLAIN_COOKIE

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str],
        store: IdentityStore,
        oidc: OidcClient | None = None,
        *,
        invites: InviteStore | None = None,
        audit: AuditLog | None = None,
    ) -> HostedAuth:
        secret = env.get(SESSION_SECRET_ENV, "").strip()
        if len(secret) < 32:
            raise ValueError(f"{SESSION_SECRET_ENV} must be set to a random value of at least 32 characters")
        config = OidcConfig.from_env(env)
        if oidc is None and config is not None:
            oidc = OidcClient(config)
        origin = secure = None
        if config is not None:
            parts = urllib.parse.urlsplit(config.redirect_uri)
            origin, secure = f"{parts.scheme}://{parts.netloc}", parts.scheme == "https"
        gate = signup_gate_from_env(env)
        return cls(
            IdentityService(store, InviteGate(gate, invites) if invites is not None else gate),
            oidc,
            secret.encode(),
            secure_cookies=True if secure is None else secure,
            origin=origin,
            invites=invites,
            audit=audit if audit is not None else InMemoryAuditLog() if invites is not None else None,
        )


class IdentityAuth:
    """Who is calling: a user by an `Authorization: Bearer svk_...` API key, or by their session cookie. A bearer header
    that does not name a valid key is a failure, never a fallback to the cookie."""

    required = True

    def __init__(self, hosted: HostedAuth) -> None:
        self.hosted = hosted
        self.trusted_origins = frozenset({hosted.origin}) if hosted.origin else None

    def authenticate(self, request: Request) -> Principal | None:
        service = self.hosted.service
        secret = bearer_token(request)
        if secret is not None and secret.startswith(SHARE_PREFIX):  # a share link: no account behind the caller
            return self.hosted.shares.principal_for(secret) if self.hosted.shares else None
        if secret is not None:
            key = service.resolve_key(secret)
            if key is None:
                return None
            account, record = key
            request.state.account = account
            request.state.key_id = record.id
            return principal_of(account, credential="key", scopes=frozenset(record.scopes), key_id=record.id)
        if request.headers.get("authorization"):
            return None  # some other scheme: not a session either
        token = request.cookies.get(self.hosted.session_cookie)
        if not token:
            return None
        found = service.resolve_session(token)
        if found is None:
            return None
        account, record = found
        request.state.csrf_token = record.csrf_token
        request.state.session_token = token
        request.state.account = account
        return principal_of(account, credential="session")
