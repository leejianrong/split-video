"""OIDC relying party: PKCE, discovery, id-token validation, the sealed login cookie. Uses a fake provider (no network)."""

import time

import jwt
import pytest
from fake_oidc import CLIENT_ID, ISSUER, FakeProvider, rsa_key

from split_video.oidc import OidcClient, OidcConfig, OidcError, new_pkce, seal, unseal


@pytest.fixture
def idp():
    return FakeProvider()


def test_a_valid_token_gives_the_claims(idp):
    claims = idp.client().verify_id_token(idp.id_token("ann", nonce="n1"), "n1")
    assert (claims.issuer, claims.subject, claims.email, claims.email_verified, claims.name) == (
        ISSUER,
        "ann",
        "ann@example.test",
        True,
        "Ann",
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"aud": "someone-else"},
        {"iss": "https://evil.test"},
        {"exp": int(time.time()) - 3600},
        {"iat": None},
        {"sub": None},
        {"aud": [CLIENT_ID, "x"]},  # several audiences without `azp`
    ],
)
def test_a_token_that_does_not_check_out_is_refused(idp, overrides):
    with pytest.raises(OidcError):
        idp.client().verify_id_token(idp.id_token("ann", nonce="n1", **overrides), "n1")


def test_a_token_for_another_login_is_refused(idp):
    with pytest.raises(OidcError, match="nonce"):
        idp.client().verify_id_token(idp.id_token("ann", nonce="login-1"), "login-2")


def test_email_verified_must_be_literally_true(idp):
    claims = idp.client().verify_id_token(idp.id_token("ann", nonce="n", email_verified="true"), "n")
    assert claims.email_verified is False


def test_a_token_signed_by_another_key_is_refused(idp):
    forged = idp.sign(
        {
            "iss": ISSUER,
            "aud": CLIENT_ID,
            "sub": "x",
            "iat": int(time.time()),
            "exp": int(time.time()) + 60,
            "nonce": "n",
        },
        key=rsa_key(),
    )
    with pytest.raises(OidcError, match="not valid"):
        idp.client().verify_id_token(forged, "n")


def test_symmetric_and_unsigned_tokens_are_refused(idp):
    now = int(time.time())
    claims = {"iss": ISSUER, "aud": CLIENT_ID, "sub": "x", "iat": now, "exp": now + 60, "nonce": "n"}
    hs = jwt.encode(
        claims, "a-shared-secret-of-sufficient-length-0123456789", algorithm="HS256", headers={"kid": idp.kid}
    )
    none = jwt.encode(claims, None, algorithm="none", headers={"kid": idp.kid})
    for token in (hs, none):
        with pytest.raises(OidcError, match="algorithm"):
            idp.client().verify_id_token(token, "n")


def test_a_rotated_key_is_fetched_once_when_its_kid_is_unknown(idp):
    client = idp.client()
    client.verify_id_token(idp.id_token("ann", nonce="n"), "n")
    new_key = rsa_key()
    idp.published = [("key-2", new_key)]
    token = idp.sign(
        {
            "iss": ISSUER,
            "aud": CLIENT_ID,
            "sub": "ann",
            "iat": int(time.time()),
            "exp": int(time.time()) + 60,
            "nonce": "n",
        },
        key=new_key,
        kid="key-2",
    )
    with pytest.raises(OidcError):  # refetching is rate limited, so a burst of unknown kids cannot hammer the provider
        client.verify_id_token(token, "n")
    client._jwks = (client._jwks[0] - 3600, client._jwks[1])
    assert client.verify_id_token(token, "n").subject == "ann"


def test_discovery_must_name_the_configured_issuer(idp):
    idp.fetch_original = idp.fetch
    client = OidcClient(
        idp.config,
        fetch=lambda url: {**idp.fetch(url), "issuer": "https://other.test"} if "openid" in url else idp.fetch(url),
        post=idp.post,
    )
    with pytest.raises(OidcError, match="different issuer"):
        client.discovery()


def test_discovery_is_cached(idp):
    client = idp.client()
    client.discovery()
    client.discovery()
    assert idp.requests.count(f"{ISSUER}/.well-known/openid-configuration") == 1


def test_authorization_url_carries_pkce_state_and_nonce(idp):
    verifier, challenge = new_pkce()
    url = idp.client().authorization_url("st", "no", challenge)
    assert url.startswith(f"{ISSUER}/authorize?")
    assert "code_challenge_method=S256" in url and f"code_challenge={challenge}" in url and "state=st" in url
    assert verifier not in url


def test_pkce_pair_is_fresh_and_s3_shaped():
    (v1, c1), (v2, c2) = new_pkce(), new_pkce()
    assert v1 != v2 and c1 != c2 and len(v1) >= 43 and "=" not in c1


def test_non_https_providers_are_refused():
    from split_video.oidc import fetch_json

    with pytest.raises(OidcError, match="non-https"):
        fetch_json("http://idp.example.test/.well-known/openid-configuration")


def test_config_from_env():
    env = {
        "SPLIT_VIDEO_OIDC_ISSUER": "https://idp.test/",
        "SPLIT_VIDEO_OIDC_CLIENT_ID": "cid",
        "SPLIT_VIDEO_OIDC_REDIRECT_URI": "https://sv.test/api/v1/auth/callback",
    }
    config = OidcConfig.from_env(env)
    assert config.issuer == "https://idp.test" and config.client_secret is None and "openid" in config.scopes
    assert OidcConfig.from_env({}) is None
    with pytest.raises(ValueError):
        OidcConfig.from_env({"SPLIT_VIDEO_OIDC_ISSUER": "https://idp.test"})
    with pytest.raises(ValueError):
        OidcConfig.from_env({**env, "SPLIT_VIDEO_OIDC_SCOPES": "email"})


def test_sealed_values_verify_expire_and_resist_tampering():
    secret = b"s" * 32
    sealed = seal(secret, {"state": "x"}, ttl=60, now=1000)
    assert unseal(secret, sealed, now=1030)["state"] == "x"
    assert unseal(secret, sealed, now=1061) is None
    assert unseal(b"t" * 32, sealed, now=1030) is None
    body, _, mac = sealed.partition(".")
    assert unseal(secret, body[:-2] + "AA." + mac, now=1030) is None
    for junk in ("", ".", "a.b", "no-dot"):
        assert unseal(secret, junk) is None
