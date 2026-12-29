"""Hosted sign-in end to end against a fake OIDC provider: login, callback, session cookie, CSRF, the sign-up gate."""

import urllib.parse

import pytest
from fake_oidc import REDIRECT, sign_in
from fastapi.testclient import TestClient

from split_video.accounts import InMemoryIdentityStore
from split_video.editor.app import create_app
from split_video.editor.auth import PUBLIC_PATHS
from split_video.editor.auth_routes import LOGIN_COOKIE
from split_video.editor.identity_auth import SECURE_COOKIE, HostedAuth
from split_video.editor.schemas import StateParams

ORIGIN = "https://sv.test"
DEFAULTS = StateParams(silence_threshold=-35.0, min_silence_duration=2.0, min_song_length=2.0, padding=0.15)


def test_login_redirects_to_the_provider_with_pkce_and_a_signed_flow_cookie(hosted_client, idp):
    response = hosted_client.get("/api/v1/auth/login")
    assert response.status_code == 302
    query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(response.headers["location"]).query))
    assert query["code_challenge_method"] == "S256" and query["scope"] == "openid email profile"
    cookie = response.headers["set-cookie"]
    assert (
        cookie.startswith(f"{LOGIN_COOKIE}=")
        and "HttpOnly" in cookie
        and "Secure" in cookie
        and "SameSite=lax" in cookie
    )
    assert (
        query["code_challenge"] not in cookie and query["state"] not in response.headers["location"].split("state=")[0]
    )


def test_the_full_flow_gives_a_secure_session_and_who_you_are(hosted_client, idp):
    callback = sign_in(hosted_client, idp)
    assert callback.status_code == 302 and callback.headers["location"] == "/app/"
    cookies = [c for c in callback.headers.get_list("set-cookie") if c.startswith(SECURE_COOKIE)]
    assert len(cookies) == 1
    for flag in ("HttpOnly", "Secure", "SameSite=lax", "Path=/"):
        assert flag in cookies[0]
    assert "Domain" not in cookies[0]
    me = hosted_client.get("/api/v1/auth/session").json()
    assert me["account"]["email"] == "ann@example.test" and me["credential"] == "session"
    assert me["scopes"] == ["read", "render", "write"] and me["csrf_token"]
    who = hosted_client.get("/api/v1/whoami").json()
    assert who["kind"] == "user" and who["id"] == me["account"]["id"] and who["auth_required"] is True


def test_no_cookie_means_401_everywhere_but_the_sign_in_routes(hosted_client):
    assert hosted_client.get("/api/v1/whoami").status_code == 401
    assert hosted_client.get("/api/v1/browse").status_code == 401
    assert hosted_client.get("/api/v1/auth/session").status_code == 401
    assert hosted_client.get("/api/v1/auth/login").status_code == 302  # public
    assert {p.rsplit("/", 1)[-1] for p in PUBLIC_PATHS} == {"login", "callback", "config", "device", "code", "token"}


def test_changes_by_cookie_need_the_csrf_token(hosted_client, idp):
    sign_in(hosted_client, idp)
    csrf = hosted_client.get("/api/v1/auth/session").json()["csrf_token"]
    refused = hosted_client.post(
        "/api/v1/segments",
        json={"silences": [], "duration": 10, "min_silence_duration": 1, "min_song_length": 1, "padding": 0},
    )
    assert refused.status_code == 403 and refused.json()["error"] == "csrf"
    wrong = hosted_client.post("/api/v1/auth/logout", headers={"X-CSRF-Token": "nope"})
    assert wrong.status_code == 403
    ok = hosted_client.post(
        "/api/v1/segments",
        headers={"X-CSRF-Token": csrf},
        json={"silences": [], "duration": 10, "min_silence_duration": 1, "min_song_length": 1, "padding": 0},
    )
    assert ok.status_code == 200
    assert hosted_client.get("/api/v1/whoami").status_code == 200  # reads need no token


def test_a_request_from_another_origin_is_refused_even_with_the_token(hosted_client, idp):
    sign_in(hosted_client, idp)
    csrf = hosted_client.get("/api/v1/auth/session").json()["csrf_token"]
    evil = hosted_client.post("/api/v1/auth/logout", headers={"X-CSRF-Token": csrf, "Origin": "https://evil.test"})
    assert evil.status_code == 403
    assert hosted_client.get("/api/v1/whoami").status_code == 200  # still signed in
    ok = hosted_client.post("/api/v1/auth/logout", headers={"X-CSRF-Token": csrf, "Origin": ORIGIN})
    assert ok.status_code == 200


def test_logout_ends_the_session(hosted_client, idp):
    sign_in(hosted_client, idp)
    csrf = hosted_client.get("/api/v1/auth/session").json()["csrf_token"]
    stale = hosted_client.cookies.get(SECURE_COOKIE)
    assert hosted_client.post("/api/v1/auth/logout", headers={"X-CSRF-Token": csrf}).status_code == 200
    hosted_client.cookies.set(SECURE_COOKIE, stale, domain="sv.test")  # a browser that kept the old cookie
    assert hosted_client.get("/api/v1/whoami").status_code == 401


def test_an_uninvited_person_is_refused_and_gets_no_session(hosted_client, idp):
    callback = sign_in(hosted_client, idp, subject="mallory")
    assert callback.status_code == 403 and callback.json()["code"] == "auth.signup_closed"
    assert SECURE_COOKIE not in callback.headers.get("set-cookie", "")
    assert hosted_client.get("/api/v1/whoami").status_code == 401


def test_a_tampered_or_missing_flow_is_a_failed_login(hosted_client, idp):
    idp.approve("ann")
    login = hosted_client.get("/api/v1/auth/login")
    callback = idp.authorize(login.headers["location"]).replace(REDIRECT, "/api/v1/auth/callback")
    wrong_state = callback.split("state=")[0] + "state=forged"
    assert hosted_client.get(wrong_state).json()["code"] == "auth.login_failed"
    hosted_client.cookies.clear()
    assert hosted_client.get(callback).json()["code"] == "auth.login_failed"  # opened in another browser
    assert hosted_client.get("/api/v1/auth/callback", params={"error": "access_denied"}).status_code == 400


def test_a_token_for_another_login_cannot_be_replayed(hosted_client, idp):
    idp.approve("ann", nonce="some-other-login")  # the provider hands back a token carrying a different nonce
    login = hosted_client.get("/api/v1/auth/login")
    callback = idp.authorize(login.headers["location"]).replace(REDIRECT, "/api/v1/auth/callback")
    assert hosted_client.get(callback).json()["code"] == "auth.login_failed"


@pytest.mark.parametrize(
    ("return_to", "expected"),
    [
        ("/app/projects", "/app/projects"),
        ("https://evil.test/", "/app/"),
        ("//evil.test/", "/app/"),
        ("/\\evil.test", "/app/"),
        ("javascript:alert(1)", "/app/"),
    ],
)
def test_return_to_never_leaves_the_server(hosted_client, idp, return_to, expected):
    assert sign_in(hosted_client, idp, return_to=return_to).headers["location"] == expected


def test_local_mode_answers_501_for_every_auth_route(tmp_path):
    local = TestClient(create_app(tmp_path, DEFAULTS), follow_redirects=False)
    assert local.get("/api/v1/auth/login").status_code == 501
    assert local.get("/api/v1/auth/callback").status_code == 501
    assert local.get("/api/v1/auth/session").json()["code"] == "auth.not_configured"
    assert local.post("/api/v1/auth/logout").status_code == 501
    assert local.get("/api/v1/whoami").json()["kind"] == "local"  # nothing else changed


def test_from_env_needs_a_real_secret_and_defaults_to_closed_signup(idp):
    env = {
        "SPLIT_VIDEO_OIDC_ISSUER": "https://idp.test",
        "SPLIT_VIDEO_OIDC_CLIENT_ID": "split-video-test",
        "SPLIT_VIDEO_OIDC_REDIRECT_URI": REDIRECT,
    }
    with pytest.raises(ValueError, match="SPLIT_VIDEO_SESSION_SECRET"):
        HostedAuth.from_env(env, InMemoryIdentityStore(), idp.client())
    built = HostedAuth.from_env({**env, "SPLIT_VIDEO_SESSION_SECRET": "z" * 32}, InMemoryIdentityStore(), idp.client())
    assert built.origin == ORIGIN and built.secure_cookies and built.session_cookie == SECURE_COOKIE
    assert type(built.service.gate).__name__ == "ClosedSignup"
    listed = HostedAuth.from_env(
        {**env, "SPLIT_VIDEO_SESSION_SECRET": "z" * 32, "SPLIT_VIDEO_SIGNUP_EMAILS": "a@x.test, b@x.test"},
        InMemoryIdentityStore(),
        idp.client(),
    )
    assert type(listed.service.gate).__name__ == "EmailAllowList"
