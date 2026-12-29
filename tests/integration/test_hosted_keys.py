"""API keys and the device flow over HTTP: minting needs a session, bearer keys carry scopes, `split-video login` works."""

import json

from fake_oidc import sign_in
from typer.testing import CliRunner

from split_video import login_cli
from split_video.cli import app as cli_app

DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
SEGMENTS = {"silences": [], "duration": 10, "min_silence_duration": 1, "min_song_length": 1, "padding": 0}


def signed_in(hosted_client, idp, subject="ann"):
    sign_in(hosted_client, idp, subject)
    return {"X-CSRF-Token": hosted_client.get("/api/v1/auth/session").json()["csrf_token"]}


def mint(hosted_client, csrf, scopes, name="agent", **extra):
    response = hosted_client.post("/api/v1/auth/keys", headers=csrf, json={"name": name, "scopes": scopes, **extra})
    assert response.status_code == 201, response.text
    return response.json()


def bearer(secret):
    return {"Authorization": f"Bearer {secret}"}


def test_a_key_works_as_a_bearer_with_exactly_its_scopes(hosted_client, idp):
    csrf = signed_in(hosted_client, idp)
    reader = mint(hosted_client, csrf, ["read"])
    writer = mint(hosted_client, csrf, ["write"], name="writer")
    assert reader["secret"].startswith("svk_") and reader["prefix"] == reader["secret"][:12]
    fresh = hosted_client.__class__(hosted_client.app, base_url="https://sv.test", follow_redirects=False)  # no cookies
    assert fresh.get("/api/v1/whoami", headers=bearer(reader["secret"])).json()["kind"] == "user"
    assert fresh.get("/api/v1/browse", headers=bearer(reader["secret"])).status_code == 200
    denied = fresh.post("/api/v1/segments", headers=bearer(reader["secret"]), json=SEGMENTS)
    assert denied.status_code == 403 and denied.json()["error"] == "insufficient_scope"
    assert fresh.post("/api/v1/segments", headers=bearer(writer["secret"]), json=SEGMENTS).status_code == 200  # no CSRF
    assert fresh.get("/api/v1/browse", headers=bearer(writer["secret"])).status_code == 403  # write is not read
    render = fresh.post("/api/v1/compose/export", headers=bearer(writer["secret"]), json={})
    assert render.status_code == 403 and "render" in render.json()["detail"]


def test_a_bad_bearer_is_a_401_and_never_falls_back_to_the_cookie(hosted_client, idp):
    signed_in(hosted_client, idp)
    assert hosted_client.get("/api/v1/whoami").status_code == 200  # the cookie works
    assert hosted_client.get("/api/v1/whoami", headers=bearer("svk_00000000_nope")).status_code == 401
    assert hosted_client.get("/api/v1/whoami", headers={"Authorization": "Basic Zm9vOmJhcg=="}).status_code == 401


def test_keys_cannot_manage_keys(hosted_client, idp):
    csrf = signed_in(hosted_client, idp)
    key = mint(hosted_client, csrf, ["read", "write", "render"])
    fresh = hosted_client.__class__(hosted_client.app, base_url="https://sv.test", follow_redirects=False)
    auth = bearer(key["secret"])
    assert (
        fresh.post("/api/v1/auth/keys", headers=auth, json={"name": "x", "scopes": ["read"]}).json()["code"]
        == "auth.session_required"
    )
    assert fresh.get("/api/v1/auth/keys", headers=auth).status_code == 403
    assert fresh.delete(f"/api/v1/auth/keys/{key['id']}", headers=auth).status_code == 403
    assert fresh.post("/api/v1/auth/device/approve", headers=auth, json={"user_code": "X"}).status_code == 403


def test_listing_shows_prefix_scopes_and_last_use_but_never_a_secret(hosted_client, idp):
    csrf = signed_in(hosted_client, idp)
    key = mint(hosted_client, csrf, ["read"], expires_in_days=7)
    fresh = hosted_client.__class__(hosted_client.app, base_url="https://sv.test", follow_redirects=False)
    fresh.get("/api/v1/whoami", headers=bearer(key["secret"]))
    listing = hosted_client.get("/api/v1/auth/keys")
    assert key["secret"] not in listing.text
    [shown] = listing.json()["keys"]
    assert shown["scopes"] == ["read"] and shown["last_used_at"] is not None and shown["revoked_at"] is None
    assert round(shown["expires_at"] - shown["created_at"]) == 7 * 86400


def test_revoking_ends_the_key_at_once_and_only_the_owner_can(hosted_client, idp, hosted):
    csrf_ann = signed_in(hosted_client, idp, "ann")
    key = mint(hosted_client, csrf_ann, ["read"])
    bob = hosted_client.__class__(hosted_client.app, base_url="https://sv.test", follow_redirects=False)
    csrf_bob = signed_in(bob, idp, "bob")
    assert bob.delete(f"/api/v1/auth/keys/{key['id']}", headers=csrf_bob).status_code == 404  # not Bob's
    assert bob.get("/api/v1/auth/keys").json() == {"keys": []}
    assert hosted_client.get("/api/v1/whoami", headers=bearer(key["secret"])).status_code == 200
    gone = hosted_client.delete(f"/api/v1/auth/keys/{key['id']}", headers=csrf_ann)
    assert gone.status_code == 200 and gone.json()["revoked_at"] is not None
    assert bob.get("/api/v1/whoami", headers=bearer(key["secret"])).status_code == 401


def test_an_invalid_key_request_is_422_with_a_code(hosted_client, idp):
    csrf = signed_in(hosted_client, idp)
    for body in (
        {"name": "", "scopes": ["read"]},
        {"name": "k", "scopes": ["root"]},
        {"name": "k", "scopes": ["read"], "expires_in_days": 4000},
    ):
        response = hosted_client.post("/api/v1/auth/keys", headers=csrf, json=body)
        assert response.status_code == 422 and response.json()["code"] == "auth.invalid_key"
    assert (
        hosted_client.post("/api/v1/auth/keys", json={"name": "k", "scopes": ["read"]}).status_code == 403
    )  # no CSRF token


def test_logout_with_a_key_revokes_that_key_even_if_it_is_read_only(hosted_client, idp):
    csrf = signed_in(hosted_client, idp)
    key = mint(hosted_client, csrf, ["read"])
    fresh = hosted_client.__class__(hosted_client.app, base_url="https://sv.test", follow_redirects=False)
    assert fresh.post("/api/v1/auth/logout", headers=bearer(key["secret"])).status_code == 200
    assert fresh.get("/api/v1/whoami", headers=bearer(key["secret"])).status_code == 401


def cli_post(http):
    """`login_cli._post` over the test client instead of the network."""

    def post(url, form=None, bearer_token=None):
        response = http.post(
            url.replace("https://sv.test", ""), data=form, headers=bearer(bearer_token) if bearer_token else {}
        )
        return response.status_code, response.json()

    return post


def device_start(client, scope="read write"):
    return client.post(
        "/api/v1/auth/device/code",
        content=f"scope={scope.replace(' ', '+')}&client_name=my+laptop",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    ).json()


def device_poll(client, code):
    return client.post("/api/v1/auth/device/token", data={"grant_type": DEVICE_GRANT, "device_code": code})


def test_device_flow_over_http(hosted_client, idp, hosted, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(hosted.service, "clock", lambda: clock[0])
    csrf = signed_in(hosted_client, idp)
    cli = hosted_client.__class__(hosted_client.app, base_url="https://sv.test", follow_redirects=False)  # the terminal
    start = device_start(cli)
    assert start["verification_uri"] == "https://sv.test/api/v1/auth/device" and start["interval"] == 5
    assert start["user_code"][4] == "-" and start["verification_uri_complete"].endswith(start["user_code"])
    pending = device_poll(cli, start["device_code"])
    assert pending.status_code == 400 and pending.json() == {"error": "authorization_pending"}
    page = cli.get(f"/api/v1/auth/device?user_code={start['user_code']}")  # public HTML page
    assert page.status_code == 200 and start["user_code"] in page.text and "text/html" in page.headers["content-type"]
    evil = cli.get('/api/v1/auth/device?user_code="><script>alert(1)</script>')
    assert "<script>alert(1)" not in evil.text
    approve = hosted_client.post("/api/v1/auth/device/approve", headers=csrf, json={"user_code": start["user_code"]})
    assert approve.json() == {"decided": True, "approved": True}
    clock[0] += 6
    done = device_poll(cli, start["device_code"])
    assert done.status_code == 200 and done.json()["token_type"] == "Bearer" and done.json()["scope"] == "read write"
    assert done.headers["cache-control"] == "no-store"
    secret = done.json()["access_token"]
    assert cli.get("/api/v1/whoami", headers=bearer(secret)).json()["kind"] == "user"
    assert cli.post("/api/v1/segments", headers=bearer(secret), json=SEGMENTS).status_code == 200
    clock[0] += 6
    assert device_poll(cli, start["device_code"]).json() == {"error": "invalid_grant"}
    keys = hosted_client.get("/api/v1/auth/keys").json()["keys"]
    assert [k["name"] for k in keys] == ["CLI: my laptop"]


def test_device_token_rejects_other_grants_and_garbage(hosted_client):
    assert hosted_client.post("/api/v1/auth/device/token", data={"grant_type": "password"}).json() == {
        "error": "unsupported_grant_type"
    }
    assert device_poll(hosted_client, "nope").json() == {"error": "invalid_grant"}
    assert hosted_client.post("/api/v1/auth/device/code", json={"scope": "root"}).status_code == 422
    assert (
        hosted_client.post(
            "/api/v1/auth/device/code", content="{not json", headers={"Content-Type": "application/json"}
        ).status_code
        == 200
    )


def test_approving_needs_a_session_and_an_unknown_code_is_not_decided(hosted_client, idp):
    assert hosted_client.post("/api/v1/auth/device/approve", json={"user_code": "x"}).status_code == 401
    csrf = signed_in(hosted_client, idp)
    answer = hosted_client.post("/api/v1/auth/device/approve", headers=csrf, json={"user_code": "ZZZZ-ZZZZ"})
    assert answer.json() == {"decided": False, "approved": False}


def test_split_video_login_and_logout(hosted_client, idp, hosted, monkeypatch, tmp_path):
    csrf = signed_in(hosted_client, idp)
    cli_http = hosted_client.__class__(hosted_client.app, base_url="https://sv.test", follow_redirects=False)
    clock = [1000.0]
    monkeypatch.setattr(hosted.service, "clock", lambda: clock[0])
    monkeypatch.setenv("SPLIT_VIDEO_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(login_cli.webbrowser, "open", lambda url: True)

    def approve_then_wait(seconds):  # the person approves while the CLI sleeps
        clock[0] += seconds
        for _ in range(1):
            code = hosted.service.store._devices
            user_code = next(iter(code.values())).user_code
            hosted_client.post("/api/v1/auth/device/approve", headers=csrf, json={"user_code": user_code})

    monkeypatch.setattr(login_cli, "_post", cli_post(cli_http))
    monkeypatch.setattr(login_cli, "_sleep", approve_then_wait)
    runner = CliRunner()
    result = runner.invoke(cli_app, ["login", "--server", "https://sv.test/", "--scope", "read write"])
    assert result.exit_code == 0, result.output
    summary = json.loads(result.stdout)
    assert summary["server"] == "https://sv.test" and summary["scope"] == "read write"
    stored = login_cli.credentials_path()
    assert oct(stored.stat().st_mode & 0o777) == "0o600"
    token = login_cli.stored_token("https://sv.test")
    assert token and token not in result.output  # never printed
    assert cli_http.get("/api/v1/whoami", headers=bearer(token)).status_code == 200
    out = runner.invoke(cli_app, ["logout", "--server", "https://sv.test"])
    assert json.loads(out.stdout) == {"server": "https://sv.test", "signed_out": True, "revoked_on_server": True}
    assert login_cli.stored_token("https://sv.test") is None
    assert cli_http.get("/api/v1/whoami", headers=bearer(token)).status_code == 401


def test_login_gives_up_when_the_code_is_denied(hosted_client, idp, hosted, monkeypatch, tmp_path):
    csrf = signed_in(hosted_client, idp)
    cli_http = hosted_client.__class__(hosted_client.app, base_url="https://sv.test", follow_redirects=False)
    clock = [1000.0]
    monkeypatch.setattr(hosted.service, "clock", lambda: clock[0])
    monkeypatch.setenv("SPLIT_VIDEO_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setattr(login_cli.webbrowser, "open", lambda url: True)
    monkeypatch.setattr(login_cli, "_post", cli_post(cli_http))

    def deny(seconds):
        clock[0] += seconds
        user_code = next(iter(hosted.service.store._devices.values())).user_code
        hosted_client.post("/api/v1/auth/device/approve", headers=csrf, json={"user_code": user_code, "approve": False})

    monkeypatch.setattr(login_cli, "_sleep", deny)
    result = CliRunner().invoke(cli_app, ["login", "--server", "https://sv.test"])
    assert result.exit_code == 1 and "access_denied" in result.output
    assert login_cli.stored_token("https://sv.test") is None
