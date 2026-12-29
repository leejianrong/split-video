"""A fake OpenID provider for tests: an RSA key, its JWKS and signed id tokens. No network, no real provider.

`FakeProvider.client()` is an `OidcClient` whose HTTP goes to this object: discovery, the JWKS and the token endpoint
(it answers a code with an id token for whoever `approve` was called for, carrying the nonce the login started with).
"""

from __future__ import annotations

import json
import time
import urllib.parse
import uuid
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from split_video.oidc import OidcClient, OidcConfig

ISSUER = "https://idp.test"
CLIENT_ID = "split-video-test"
REDIRECT = "https://sv.test/api/v1/auth/callback"


def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


class FakeProvider:
    def __init__(self) -> None:
        self.key = rsa_key()
        self.kid = "key-1"
        self.published = [(self.kid, self.key)]
        self.requests: list[str] = []
        self._codes: dict[str, dict[str, Any]] = {}
        self._nonce_for_challenge: dict[str, str] = {}
        self.last_authorize: dict[str, str] = {}
        self.config = OidcConfig(ISSUER, CLIENT_ID, REDIRECT)

    def jwks(self) -> dict[str, Any]:
        keys = []
        for kid, key in self.published:
            jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
            keys.append({**jwk, "kid": kid, "use": "sig", "alg": "RS256"})
        return {"keys": keys}

    def sign(self, claims: dict[str, Any], *, key=None, kid: str | None = None, alg: str = "RS256") -> str:
        return jwt.encode(claims, key or self.key, algorithm=alg, headers={"kid": kid or self.kid})

    def id_token(self, subject: str = "sub-1", *, nonce: str | None = None, **overrides: Any) -> str:
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": ISSUER,
            "aud": CLIENT_ID,
            "sub": subject,
            "iat": now,
            "exp": now + 600,
            "nonce": nonce,
            "email": f"{subject}@example.test",
            "email_verified": True,
            "name": subject.title(),
        }
        claims.update(overrides)
        return self.sign({k: v for k, v in claims.items() if v is not None})

    # the "network"
    def fetch(self, url: str) -> dict[str, Any]:
        self.requests.append(url)
        if url == f"{ISSUER}/.well-known/openid-configuration":
            return {
                "issuer": ISSUER,
                "authorization_endpoint": f"{ISSUER}/authorize",
                "token_endpoint": f"{ISSUER}/token",
                "jwks_uri": f"{ISSUER}/jwks",
            }
        if url == f"{ISSUER}/jwks":
            return self.jwks()
        raise AssertionError(f"unexpected fetch {url}")

    def approve(self, subject: str, **claim_overrides: Any) -> None:
        """The next authorization the browser makes is approved for `subject`."""
        self.next_subject = (subject, claim_overrides)

    def post(self, url: str, data: dict[str, str], basic_auth=None) -> dict[str, Any]:
        assert url == f"{ISSUER}/token"
        grant = self._codes.get(data["code"])
        assert grant is not None, "unknown code"
        # PKCE: the verifier must hash to the challenge sent at authorization time.
        import base64
        import hashlib

        challenge = base64.urlsafe_b64encode(hashlib.sha256(data["code_verifier"].encode()).digest()).rstrip(b"=")
        assert challenge.decode() == grant["challenge"], "PKCE verifier does not match"
        return {"id_token": self.id_token(grant["subject"], **{"nonce": grant["nonce"], **grant["overrides"]})}

    def authorize(self, url: str) -> str:
        """What the provider does with the browser's redirect: returns the callback URL the browser is sent to."""
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        assert query["code_challenge_method"] == "S256" and query["response_type"] == "code"
        assert query["client_id"] == CLIENT_ID and query["redirect_uri"] == REDIRECT
        self.last_authorize = query
        subject, overrides = self.next_subject
        code = uuid.uuid4().hex
        self._codes[code] = {
            "subject": subject,
            "overrides": overrides,
            "nonce": query["nonce"],
            "challenge": query["code_challenge"],
        }
        return f"{REDIRECT}?{urllib.parse.urlencode({'code': code, 'state': query['state']})}"

    def client(self) -> OidcClient:
        return OidcClient(self.config, fetch=self.fetch, post=self.post)


def sign_in(client, idp, subject="ann", return_to=None, invite=None, **claims):
    """Drive the browser's whole sign-in through `idp`: login, the provider, the callback. Returns the callback response.
    With `invite` the login is the form POST (the code is never in a URL); `claims` override the id token's."""
    idp.approve(subject, **claims)
    if invite is not None:
        form = {"invite": invite, **({"return_to": return_to} if return_to else {})}
        login = client.post("/api/v1/auth/login", data=form)
        assert login.status_code == 303
    else:
        params = {"return_to": return_to} if return_to else {}
        login = client.get("/api/v1/auth/login", params=params)
        assert login.status_code == 302
    return client.get(idp.authorize(login.headers["location"]).replace(REDIRECT, "/api/v1/auth/callback"))
