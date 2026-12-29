"""The invite gate end to end through the fake OIDC provider (SPL-241, SPL-242): sign-up with a code, the admin routes,
and a suspended account being refused on every route and MCP call."""

import pytest
from conftest import HOSTED_ORIGIN
from fake_oidc import sign_in
from fastapi.testclient import TestClient
from mcp_http import URL, McpWorld

from split_video.editor.app import create_app
from split_video.editor.auth_routes import LOGIN_COOKIE

API = "/api/v1"


@pytest.fixture
def app(tmp_path, hosted):
    from conftest import hosted_defaults

    return create_app(tmp_path, hosted_defaults(), identity=hosted)


def browser(app, idp, who, **kwargs):
    client = TestClient(app, base_url=HOSTED_ORIGIN, follow_redirects=False)
    response = sign_in(client, idp, who, **kwargs)
    if response.status_code == 302 and "csrf" not in client.headers:
        info = client.get(f"{API}/auth/session")
        if info.status_code == 200:
            client.account_id = info.json()["account"]["id"]
            client.headers.update({"X-CSRF-Token": info.json()["csrf_token"]})
    client.callback = response
    return client


@pytest.fixture
def admin(app, idp, hosted):
    """Ann, with the admin flag set the only way it can be: straight in the store."""
    ann = browser(app, idp, "ann")
    hosted.service.store.set_admin(ann.account_id, True)
    return ann


def test_the_sign_in_screen_is_told_that_sign_up_takes_a_code(app):
    assert TestClient(app).get(f"{API}/auth/config").json() == {"signup": "invite"}


def test_a_stranger_cannot_sign_up_but_an_invited_person_can_once(app, idp, admin):
    stranger = browser(app, idp, "dora")
    assert stranger.callback.status_code == 403 and stranger.callback.json()["code"] == "auth.signup_closed"
    made = admin.post(f"{API}/admin/invites", json={"note": "for dora"})
    assert made.status_code == 201, made.text
    code = made.json()["code"]
    assert made.json()["status"] == "open" and "token_hash" not in made.text

    dora = browser(app, idp, "dora", invite=code)
    assert dora.callback.status_code == 302 and dora.get(f"{API}/auth/session").json()["account"]["id"]
    again = browser(app, idp, "eli", invite=code)
    assert again.callback.status_code == 403 and again.callback.json()["code"] == "invite.invalid"
    listed = admin.get(f"{API}/admin/invites").json()["invites"]
    assert [i["status"] for i in listed] == ["used"] and code not in str(listed)


def test_the_code_travels_in_a_form_and_a_sealed_cookie_never_a_url(app, idp):
    client = TestClient(app, base_url=HOSTED_ORIGIN, follow_redirects=False)
    login = client.post(f"{API}/auth/login", data={"invite": "svi_secretcode123"})
    assert login.status_code == 303 and "svi_secretcode123" not in login.headers["location"]
    assert login.headers["cache-control"] == "no-store" and LOGIN_COOKIE in login.headers["set-cookie"]
    # a code in the query string of the plain GET login is simply not read
    client = TestClient(app, base_url=HOSTED_ORIGIN, follow_redirects=False)
    idp.approve("dora")
    plain = client.get(f"{API}/auth/login", params={"invite": "svi_secretcode123"})
    callback = client.get(
        idp.authorize(plain.headers["location"]).replace(idp.config.redirect_uri, f"{API}/auth/callback")
    )
    assert callback.json()["code"] == "auth.signup_closed"


def test_an_expired_revoked_or_wrong_email_code_is_refused_with_one_answer(app, idp, admin):
    revoked = admin.post(f"{API}/admin/invites", json={}).json()
    assert admin.delete(f"{API}/admin/invites/{revoked['id']}").json()["status"] == "revoked"
    bound = admin.post(f"{API}/admin/invites", json={"email": "someone@example.test"}).json()
    for code in (revoked["code"], bound["code"], "svi_nonsense"):
        refused = browser(app, idp, "fay", invite=code)
        assert refused.callback.status_code == 403 and refused.callback.json()["code"] == "invite.invalid"
    ok = browser(app, idp, "gus", invite=bound["code"], email="someone@example.test", email_verified=True)
    assert ok.callback.status_code == 302


def test_invites_are_admin_only_and_never_by_key(app, idp, admin, hosted):
    bob = browser(app, idp, "bob")
    for method, url in (("POST", "/admin/invites"), ("GET", "/admin/invites"), ("DELETE", "/admin/invites/x")):
        response = bob.request(method, API + url, json={} if method == "POST" else None)
        assert response.status_code == 403 and response.json()["code"] == "admin.required", url
    key = admin.post(f"{API}/auth/keys", json={"name": "k", "scopes": ["read", "write"]}).json()["secret"]
    with_key = TestClient(app, base_url=HOSTED_ORIGIN)
    with_key.headers["Authorization"] = f"Bearer {key}"
    assert with_key.get(f"{API}/admin/invites").status_code == 403
    assert with_key.get(f"{API}/auth/session").json()["admin"] is True  # the flag is on the account, a key still cannot
    assert admin.delete(f"{API}/admin/invites/missing").json()["code"] == "invite.not_found"


def test_there_is_no_http_way_to_become_admin(app, idp):
    bob = browser(app, idp, "bob")
    assert bob.get(f"{API}/auth/session").json()["admin"] is False
    paths = app.openapi()["paths"]
    assert [p for p in paths if "admin" in p] == [f"{API}/admin/invites", f"{API}/admin/invites/{{invite_id}}"]


def test_admin_actions_over_http_are_audited_with_the_account_as_actor(app, idp, admin, hosted):
    made = admin.post(f"{API}/admin/invites", json={}).json()
    admin.delete(f"{API}/admin/invites/{made['id']}")
    entries = hosted.audit.list(10)
    assert [(e.action, e.actor) for e in entries[:2]] == [
        ("invite.revoke", admin.account_id),
        ("invite.create", admin.account_id),
    ]


def test_a_suspended_account_gets_403_on_every_route_and_its_keys_stop(app, idp, admin, hosted):
    bob = browser(app, idp, "bob")
    key = bob.post(f"{API}/auth/keys", json={"name": "k", "scopes": ["read", "write"]}).json()["secret"]
    hosted.service.disable(bob.account_id)
    for client_headers in ({}, {"Authorization": f"Bearer {key}"}):
        client = TestClient(app, base_url=HOSTED_ORIGIN, cookies=bob.cookies if not client_headers else None)
        client.headers.update(client_headers)
        for method, url in (("GET", "/whoami"), ("GET", "/assets"), ("GET", "/usage"), ("POST", "/compose/projects")):
            response = client.request(method, API + url, json={"name": "x"} if method == "POST" else None)
            assert response.status_code == 403 and response.json()["code"] == "account.suspended", (method, url)
    signing_in = browser(app, idp, "bob")
    assert signing_in.callback.status_code == 403 and signing_in.callback.json()["code"] == "account.suspended"
    hosted.service.enable(bob.account_id)
    assert browser(app, idp, "bob").callback.status_code == 302


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_a_suspended_key_is_403_on_mcp(tmp_path, hosted, idp, anyio_backend):
    world = McpWorld(tmp_path, hosted, idp)
    key = world.key("ann")
    hosted.service.disable(world.browser("ann").account_id)
    async with world.serving(), world.raw() as http:
        response = await http.post(
            URL,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={
                "Authorization": f"Bearer {key}",
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
        )
    assert response.status_code == 403 and response.json()["code"] == "account.suspended"
