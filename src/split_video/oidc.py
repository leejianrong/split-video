"""A standard OpenID Connect relying party: authorization code with PKCE, discovery, id-token validation.

Provider-agnostic: everything comes from the issuer URL's discovery document, so Zitadel, Keycloak, Authentik or a
hosted provider all work with the same four settings (docs/hosted/identity.md):

    SPLIT_VIDEO_OIDC_ISSUER, SPLIT_VIDEO_OIDC_CLIENT_ID, SPLIT_VIDEO_OIDC_REDIRECT_URI, SPLIT_VIDEO_OIDC_CLIENT_SECRET

The secret is optional (a public client with PKCE needs none) and is never logged. An id token is accepted only when its
signature verifies against the provider's JWKS with an asymmetric algorithm, and `iss`, `aud`, `exp`, `iat`, `sub` and the
`nonce` of this very login all check out. PyJWT (the `hosted` extra) does the cryptography; it is imported on first use.

The login flow's own state (state, nonce, PKCE verifier, where to go afterwards) is not kept on the server: the route
sends it to the browser in a short-lived HMAC-signed cookie (`seal` / `unseal`).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from split_video.accounts import IdentityClaims

ASYMMETRIC_ALGORITHMS = ["RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"]
DISCOVERY_TTL = 3600.0
JWKS_REFETCH_MIN_INTERVAL = 30.0
HTTP_TIMEOUT = 10.0
MAX_RESPONSE_BYTES = 1_000_000

ISSUER_ENV = "SPLIT_VIDEO_OIDC_ISSUER"
CLIENT_ID_ENV = "SPLIT_VIDEO_OIDC_CLIENT_ID"
CLIENT_SECRET_ENV = "SPLIT_VIDEO_OIDC_CLIENT_SECRET"
REDIRECT_URI_ENV = "SPLIT_VIDEO_OIDC_REDIRECT_URI"
SCOPES_ENV = "SPLIT_VIDEO_OIDC_SCOPES"


class OidcError(Exception):
    """The provider or the browser sent something that does not check out."""


@dataclass(frozen=True)
class OidcConfig:
    issuer: str
    client_id: str
    redirect_uri: str
    client_secret: str | None = None
    scopes: tuple[str, ...] = ("openid", "email", "profile")
    leeway: float = 60.0

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> OidcConfig | None:
        """The configuration, or None when no issuer is set (hosted sign-in is not configured)."""
        issuer = env.get(ISSUER_ENV, "").strip().rstrip("/")
        if not issuer:
            return None
        client_id, redirect = env.get(CLIENT_ID_ENV, "").strip(), env.get(REDIRECT_URI_ENV, "").strip()
        if not client_id or not redirect:
            raise ValueError(f"{CLIENT_ID_ENV} and {REDIRECT_URI_ENV} are required with {ISSUER_ENV}")
        scopes = tuple(env.get(SCOPES_ENV, "").split()) or ("openid", "email", "profile")
        if "openid" not in scopes:
            raise ValueError(f"{SCOPES_ENV} must include openid")
        return cls(issuer, client_id, redirect, env.get(CLIENT_SECRET_ENV, "").strip() or None, scopes)


def _check_url(url: str) -> None:
    parts = urllib.parse.urlsplit(url)
    loopback = parts.hostname in ("localhost", "127.0.0.1", "::1")
    if parts.scheme != "https" and not (parts.scheme == "http" and loopback):
        raise OidcError(f"refusing a non-https provider URL: {url}")


def _read_json(response: Any) -> dict[str, Any]:
    body = response.read(MAX_RESPONSE_BYTES + 1)
    if len(body) > MAX_RESPONSE_BYTES:
        raise OidcError("the provider's answer is too large")
    try:
        data = json.loads(body)
    except ValueError:
        raise OidcError("the provider's answer is not JSON") from None
    if not isinstance(data, dict):
        raise OidcError("the provider's answer is not a JSON object")
    return data


def fetch_json(url: str) -> dict[str, Any]:
    _check_url(url)
    request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "split-video"})
    with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
        return _read_json(response)


def post_form(url: str, data: Mapping[str, str], basic_auth: tuple[str, str] | None = None) -> dict[str, Any]:
    _check_url(url)
    headers = {"Accept": "application/json", "User-Agent": "split-video"}
    if basic_auth is not None:
        token = base64.b64encode(f"{urllib.parse.quote(basic_auth[0])}:{urllib.parse.quote(basic_auth[1])}".encode())
        headers["Authorization"] = "Basic " + token.decode()
    request = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
            return _read_json(response)
    except urllib.error.HTTPError as exc:
        raise OidcError(f"the token endpoint refused the code (HTTP {exc.code})") from None


def new_pkce() -> tuple[str, str]:
    """A PKCE `(verifier, S256 challenge)` pair."""
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


class OidcClient:
    def __init__(
        self,
        config: OidcConfig,
        *,
        fetch: Callable[[str], dict[str, Any]] = fetch_json,
        post: Callable[..., dict[str, Any]] = post_form,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self._fetch, self._post, self._clock = fetch, post, clock
        self._discovery: tuple[float, dict[str, Any]] | None = None
        self._jwks: tuple[float, dict[str, Any]] | None = None

    def discovery(self) -> dict[str, Any]:
        now = self._clock()
        if self._discovery is None or now - self._discovery[0] > DISCOVERY_TTL:
            doc = self._fetch(f"{self.config.issuer}/.well-known/openid-configuration")
            if str(doc.get("issuer", "")).rstrip("/") != self.config.issuer:
                raise OidcError("the discovery document names a different issuer")
            for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
                if not isinstance(doc.get(key), str):
                    raise OidcError(f"the discovery document has no {key}")
            self._discovery = (now, doc)
        return self._discovery[1]

    def authorization_url(self, state: str, nonce: str, code_challenge: str) -> str:
        query = {
            "response_type": "code",
            "client_id": self.config.client_id,
            "redirect_uri": self.config.redirect_uri,
            "scope": " ".join(self.config.scopes),
            "state": state,
            "nonce": nonce,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        endpoint = self.discovery()["authorization_endpoint"]
        return endpoint + ("&" if "?" in endpoint else "?") + urllib.parse.urlencode(query)

    def exchange_code(self, code: str, verifier: str) -> str:
        """Trade the authorization code for tokens at the token endpoint; returns the id token."""
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.config.redirect_uri,
            "code_verifier": verifier,
        }
        auth = None
        if self.config.client_secret:
            auth = (self.config.client_id, self.config.client_secret)
        else:
            form["client_id"] = self.config.client_id
        answer = self._post(self.discovery()["token_endpoint"], form, auth)
        token = answer.get("id_token")
        if not isinstance(token, str) or not token:
            raise OidcError("the token endpoint returned no id_token")
        return token

    def _keys(self, force: bool) -> dict[str, Any]:
        now = self._clock()
        if self._jwks is None or (force and now - self._jwks[0] >= JWKS_REFETCH_MIN_INTERVAL):
            self._jwks = (now, self._fetch(self.discovery()["jwks_uri"]))
        return self._jwks[1]

    def verify_id_token(self, token: str, nonce: str) -> IdentityClaims:
        import jwt

        try:
            header = jwt.get_unverified_header(token)
            alg, kid = header.get("alg"), header.get("kid")
            if alg not in ASYMMETRIC_ALGORITHMS:
                raise OidcError("the id token is not signed with an accepted algorithm")
            key = None
            for force in (False, True):  # a key rotated in at the provider: refetch once
                for jwk in self._keys(force).get("keys", []):
                    if (kid is None or jwk.get("kid") == kid) and jwk.get("use", "sig") == "sig":
                        key = jwt.PyJWK.from_dict(jwk).key
                        break
                if key is not None:
                    break
            if key is None:
                raise OidcError("the id token is signed with a key the provider does not publish")
            claims = jwt.decode(
                token,
                key,
                algorithms=[alg],
                audience=self.config.client_id,
                issuer=self.config.issuer,
                leeway=self.config.leeway,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
        except jwt.PyJWTError as exc:
            raise OidcError(f"the id token is not valid: {exc}") from None
        aud = claims["aud"]
        if isinstance(aud, list) and len(aud) > 1 and claims.get("azp") != self.config.client_id:
            raise OidcError("the id token's authorized party is not this client")
        if not hmac.compare_digest(str(claims.get("nonce", "")), nonce):
            raise OidcError("the id token's nonce does not match this login")
        subject = claims["sub"]
        if not isinstance(subject, str) or not subject:
            raise OidcError("the id token has no subject")
        email = claims.get("email")
        name = claims.get("name") or claims.get("preferred_username")
        return IdentityClaims(
            issuer=self.config.issuer,
            subject=subject,
            email=email if isinstance(email, str) and email else None,
            email_verified=claims.get("email_verified") is True,
            name=name if isinstance(name, str) and name else None,
        )


# --- the login flow's cookie ---------------------------------------------------------------------------------------


def seal(secret: bytes, payload: dict[str, Any], ttl: float, now: float | None = None) -> str:
    """`payload` plus an expiry, signed with `secret`: `<base64url json>.<base64url hmac>`."""
    body = json.dumps({**payload, "exp": (time.time() if now is None else now) + ttl}, separators=(",", ":"))
    raw = base64.urlsafe_b64encode(body.encode()).rstrip(b"=")
    mac = base64.urlsafe_b64encode(hmac.new(secret, raw, hashlib.sha256).digest()).rstrip(b"=")
    return f"{raw.decode()}.{mac.decode()}"


def unseal(secret: bytes, sealed: str, now: float | None = None) -> dict[str, Any] | None:
    """The payload, or None if the signature is wrong, the value is malformed or it has expired."""
    raw, _, mac = sealed.partition(".")
    expected = base64.urlsafe_b64encode(hmac.new(secret, raw.encode(), hashlib.sha256).digest()).rstrip(b"=")
    if not mac or not hmac.compare_digest(mac.encode(), expected):
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    except ValueError:
        return None
    if not isinstance(payload, dict) or float(payload.get("exp", 0)) <= (time.time() if now is None else now):
        return None
    return payload
