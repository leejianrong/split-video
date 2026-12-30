"""Per-user isolation (SPL-221): every route under /api/v1 is classified, and every tenant route is probed across users.

The classification table below must list exactly the routes the app has: a new route that is in no list fails
`test_every_route_is_classified`, so adding one forces the author to say whether it is public, about the account, static
data, a stream or tenant data (and tenant routes are then probed here with another user's ids). The app is built with
`TenantStoreProvider` (a separate in-memory project store and media store per account id), real sessions, API keys and CSRF,
through the fake OIDC provider. Postgres- and S3-backed isolation is in `test_tenant_isolation_backends.py`.
"""

import re

import pytest
from conftest import HOSTED_ORIGIN, hosted_defaults
from fake_oidc import sign_in
from fastapi.testclient import TestClient

from split_video.editor.app import create_app
from split_video.editor.auth import PUBLIC_PATHS
from split_video.ffmpeg import MediaInfo
from split_video.jobs import InProcessJobQueue
from split_video.media_store import InMemoryMediaStore
from split_video.store import InMemoryProjectStore
from split_video.store_provider import TenantStoreProvider

API = "/api/v1"

# Reachable without credentials: exactly the middleware's PUBLIC_PATHS (plus the HTML page, not in the schema).
PUBLIC = {
    "/auth/config",
    "/auth/login",
    "/auth/callback",
    "/auth/device",
    "/auth/device/code",
    "/auth/device/token",
}
# Admin only (SPL-241): a browser session of an account with the admin flag, never a key; probed below with a non-admin.
ADMIN = {"/admin/invites", "/admin/invites/{invite_id}"}
# About the caller's own account or credential (keys, the session, who am I); scoped by the credential itself.
ACCOUNT = {
    "/account/close",
    "/account/export",
    "/reports",
    "/auth/device/approve",
    "/auth/keys",
    "/auth/keys/{key_id}",
    "/auth/logout",
    "/auth/session",
    "/usage",
    "/whoami",
}
# Static or pure: no user data (schemas, presets, a computation on the request's own body, the server's default file).
# `/queue` is counts per job kind for the whole service (an autoscaler's input): no ids, labels or owners.
META = {"/caption-styles", "/presets", "/queue", "/schemas/edit-ops", "/schemas/edit-plan", "/segments", "/session"}
# Share-link holders (SPL-223): a bearer `svs_` token, only ever on these paths; probed in test_share_links.py.
SHARE = {"/share/ops", "/share/project", "/share/assets/{asset_id}/proxy/url"}
# Server-sent events: owner-filtered by the bus (`test_sse_job_events_are_filtered_by_owner` in test_auth_api.py).
STREAM = {"/events"}
# Everything else reads or changes a user's projects, media, uploads or jobs.
TENANT = {
    "/compose/projects/{name}/shares",
    "/compose/projects/{name}/shares/{share_id}",
    "/trash",
    "/trash/{item_id}",
    "/trash/{item_id}/restore",
    "/analyze",
    "/analyze/{job_id}",
    "/analyze/{job_id}/cancel",
    "/assets",
    "/assets/register",
    "/assets/upload",
    "/assets/{asset_id}",
    "/assets/{asset_id}/at",
    "/assets/{asset_id}/clips",
    "/assets/{asset_id}/condensed-plan",
    "/assets/{asset_id}/contact-sheet",
    "/assets/{asset_id}/contact-sheet/info",
    "/assets/{asset_id}/dead-stretches",
    "/assets/{asset_id}/frame",
    "/assets/{asset_id}/describe",
    "/assets/{asset_id}/highlight-reviews",
    "/assets/{asset_id}/highlight-reviews/{key}",
    "/assets/{asset_id}/highlights",
    "/assets/{asset_id}/highlights-video",
    "/assets/{asset_id}/not-speaker-spans",
    "/assets/{asset_id}/ocr",
    "/assets/{asset_id}/ocr/search",
    "/assets/{asset_id}/overlay-region",
    "/assets/{asset_id}/proxy",
    "/assets/{asset_id}/proxy/url",
    "/assets/{asset_id}/publish-metadata",
    "/assets/{asset_id}/reframe",
    "/assets/{asset_id}/report",
    "/assets/{asset_id}/report/prepare",
    "/assets/{asset_id}/scenes",
    "/assets/{asset_id}/search",
    "/assets/{asset_id}/search/visual",
    "/assets/{asset_id}/secrets",
    "/assets/{asset_id}/secrets/review",
    "/assets/{asset_id}/secrets/scan",
    "/assets/{asset_id}/sections",
    "/assets/{asset_id}/split",
    "/assets/{asset_id}/thumbnail-candidates",
    "/assets/{asset_id}/thumbnails",
    "/assets/{asset_id}/thumbnails/info",
    "/assets/{asset_id}/timeline",
    "/assets/{asset_id}/transcribe",
    "/assets/{asset_id}/transcript",
    "/assets/{asset_id}/transcript/cleanup-candidates",
    "/assets/{asset_id}/transcript/digest",
    "/assets/{asset_id}/transcript/search",
    "/assets/{asset_id}/waveform",
    "/browse",
    "/classification",
    "/classification/thresholds",
    "/compose/export",
    "/compose/projects",
    "/compose/projects/{name}",
    "/compose/projects/{name}/chapters/export",
    "/compose/projects/{name}/cleanup",
    "/compose/projects/{name}/clips",
    "/compose/projects/{name}/clips/{clip_id}",
    "/compose/projects/{name}/clips/{clip_id}/move",
    "/compose/projects/{name}/clips/{clip_id}/place",
    "/compose/projects/{name}/clips/{clip_id}/properties",
    "/compose/projects/{name}/clips/{clip_id}/text",
    "/compose/projects/{name}/clips/{clip_id}/transition",
    "/compose/projects/{name}/ops",
    "/compose/projects/{name}/plan",
    "/compose/projects/{name}/preview-frame",
    "/compose/projects/{name}/preview-range",
    "/compose/projects/{name}/preview-range/{key}",
    "/compose/projects/{name}/redact-secrets",
    "/compose/projects/{name}/redo",
    "/compose/projects/{name}/render",
    "/compose/projects/{name}/thumbnail-candidates",
    "/compose/projects/{name}/tracks",
    "/compose/projects/{name}/tracks/{track_id}",
    "/compose/projects/{name}/tracks/{track_id}/move",
    "/compose/projects/{name}/tracks/{track_id}/text",
    "/compose/projects/{name}/undo",
    "/compose/render-queue",
    "/compose/render-queue/{batch_id}",
    "/compose/render-queue/{batch_id}/cancel",
    "/compose/render/{job_id}",
    "/compose/render/{job_id}/cancel",
    "/detect",
    "/downloads",
    "/jobs",
    "/jobs/{job_id}",
    "/jobs/{job_id}/cancel",
    "/library/scan",
    "/media/asset/{asset_id}",
    "/media/file",
    "/media/source",
    "/open",
    "/preview-range-requests/{key}",
    "/project",
    "/project/camera-links",
    "/project/camera-links/{link_id}",
    "/project/camera-offset",
    "/project/clips",
    "/project/highlights",
    "/project/ops",
    "/project/preview-frame",
    "/project/preview-range",
    "/project/preview-range/{key}",
    "/project/redo",
    "/project/thumbnail-candidates",
    "/project/timeline",
    "/project/undo",
    "/state",
    "/uploads",
    "/uploads/{upload_id}",
    "/uploads/{upload_id}/complete",
    "/uploads/{upload_id}/parts",
    "/waveform",
}


def templates(app):
    """Every route path of the app under /api/v1, schema or not. FastAPI wraps included routers; the flattened view is
    `effective_route_contexts()` (not a public API: if it goes away, fall back to the OpenAPI paths plus the one page
    that is kept out of the schema, and the assertion below still holds for everything in the schema)."""
    found = set()
    for route in app.routes:
        contexts = route.effective_route_contexts() if hasattr(route, "effective_route_contexts") else [route]
        for context in contexts:
            path = getattr(context, "path", None)
            if path and path.startswith(API + "/"):
                found.add(path[len(API) :])
    in_schema = {p[len(API) :] for p in app.openapi()["paths"]}
    assert in_schema <= found or not found, "the route walk missed routes that the schema has"
    return found or (in_schema | {"/auth/device"})


class World:
    """One app, an Ann and a Bob who signed in through the fake provider, and Ann's data."""

    def __init__(self, tmp_path, hosted, idp):
        self.media: dict[str, InMemoryMediaStore] = {}
        self.projects: dict[str, InMemoryProjectStore] = {}

        def media(tenant):
            return self.media.setdefault(tenant, InMemoryMediaStore())

        def projects(tenant):
            return self.projects.setdefault(tenant, InMemoryProjectStore())

        self.provider = TenantStoreProvider(projects, media)
        self.jobs = InProcessJobQueue()
        self.app = create_app(tmp_path, hosted_defaults(), provider=self.provider, jobs=self.jobs, identity=hosted)
        self.hosted = hosted
        self.ann, self.bob = self.browser(idp, "ann"), self.browser(idp, "bob")

    def browser(self, idp, who):
        # Ann's probes reach fake media that ffmpeg cannot read: that is a 500 here, not an exception in the test.
        client = TestClient(self.app, base_url=HOSTED_ORIGIN, follow_redirects=False, raise_server_exceptions=False)
        sign_in(client, idp, who)
        info = client.get(f"{API}/auth/session").json()
        client.account_id = info["account"]["id"]
        client.headers.update({"X-CSRF-Token": info["csrf_token"]})
        return client


@pytest.fixture
def world(tmp_path, hosted, idp):
    w = World(tmp_path, hosted, idp)
    # Ann's data: a media file registered as an asset, a compose project, a finished job.
    w.a_path = "ann-secret-gig.mp4"
    w.media_of(w.ann).add(w.a_path, b"x" * 2048, info=MediaInfo(60.0, 320, 240, True))
    registered = w.ann.post(f"{API}/assets/register", json={"path": w.a_path})
    assert registered.status_code in (200, 201), registered.text
    w.a_asset = registered.json()["id"]
    w.a_project = "ann-secret-reel"
    assert w.ann.post(f"{API}/compose/projects", json={"name": w.a_project}).status_code in (200, 201)
    w.a_job = w.jobs.record_done(
        "analysis", result={"note": "ann-secret-result"}, label=w.a_path, owner=w.ann.account_id
    )
    return w


def _media_of(self, browser):
    return self.media.setdefault(browser.account_id, InMemoryMediaStore())


World.media_of = _media_of

MARKERS = ("ann-secret-gig", "ann-secret-reel", "ann-secret-result")


def fill(template, w):
    values = {
        "asset_id": w.a_asset,
        "name": w.a_project,
        "job_id": w.a_job,
        "upload_id": "a" * 32,
        "batch_id": "b" * 32,
        "key": "k" * 16,
        "link_id": "l" * 8,
        "clip_id": "c" * 8,
        "track_id": "t" * 8,
        "key_id": "f" * 32,
        "share_id": "s" * 32,
        "invite_id": "i" * 32,
        "item_id": "t_" + "a" * 16,
    }
    return API + re.sub(r"\{(\w+)\}", lambda m: values[m.group(1)], template)


def query_for(operation, w):
    out = {}
    for parameter in operation.get("parameters", []):
        if parameter["in"] != "query" or not parameter.get("required"):
            continue
        name, schema = parameter["name"], parameter.get("schema", {})
        if name == "path":
            out[name] = w.a_path
        elif "enum" in schema:
            out[name] = schema["enum"][0]
        elif schema.get("type") in ("integer", "number"):
            out[name] = "1"
        elif schema.get("type") == "boolean":
            out[name] = "true"
        else:
            out[name] = "x"
    return out


BODIES = {
    "/assets/register": lambda w: {"path": w.a_path},
    "/open": lambda w: {"path": w.a_path},
    "/compose/projects": lambda w: {"name": "a-new-reel"},  # whoever sends it, it is theirs
}


def tenant_requests(w):
    """(method, template, url, params, json) for every operation of every tenant route."""
    schema = w.app.openapi()["paths"]
    for template in sorted(TENANT):
        for method, operation in schema[API + template].items():
            body = BODIES.get(template, lambda _w: {})(w) if "requestBody" in operation else None
            yield method.upper(), template, fill(template, w), query_for(operation, w), body


def send(client, method, url, params, body, **kwargs):
    return client.request(method, url, params=params, json=body, **kwargs)


# --- the table is complete and exact --------------------------------------------------------------------------------


def test_every_route_is_classified(world):
    classified = [PUBLIC, ADMIN, ACCOUNT, META, SHARE, STREAM, TENANT]
    assert sum(len(c) for c in classified) == len(set().union(*classified)), "a route is in two classes"
    actual = templates(world.app)
    known = set().union(*classified)
    assert actual - known == set(), (
        f"classify these routes in tests/integration/test_tenant_isolation.py: {sorted(actual - known)}"
    )
    assert known - actual == set(), f"these listed routes no longer exist: {sorted(known - actual)}"
    assert {API + p for p in PUBLIC} == set(PUBLIC_PATHS)


# --- authentication and scopes cover every route ---------------------------------------------------------------------


def test_nothing_but_the_public_routes_answers_without_credentials(world):
    stranger = TestClient(world.app, base_url=HOSTED_ORIGIN, follow_redirects=False)
    paths = world.app.openapi()["paths"]
    for template in sorted(ADMIN | ACCOUNT | META | SHARE | STREAM | TENANT):
        for method in paths[API + template]:
            url = API + re.sub(r"\{\w+\}", "x", template)
            params = {"kind": "bogus"} if template == "/events" else None
            response = stranger.request(method.upper(), url, params=params)
            assert response.status_code == 401, (method, template, response.status_code)
    assert stranger.get(f"{API}/auth/login").status_code == 302  # the public ones do answer


def test_a_read_key_cannot_change_anything_on_any_route(world):
    key = world.ann.post(f"{API}/auth/keys", json={"name": "ro", "scopes": ["read"]}).json()["secret"]
    holder = TestClient(world.app, base_url=HOSTED_ORIGIN, follow_redirects=False)
    holder.headers.update({"Authorization": f"Bearer {key}"})
    paths = world.app.openapi()["paths"]
    seen = 0
    for template in sorted(ADMIN | ACCOUNT | META | SHARE | STREAM | TENANT):
        for method in paths[API + template]:
            if method.upper() in ("GET", "HEAD") or template == "/auth/logout":
                continue
            response = holder.request(method.upper(), fill(template, world))
            assert response.status_code == 403, (method, template, response.status_code)
            seen += 1
    assert seen > 50


def test_render_needs_its_own_scope_on_every_render_route(world):
    key = world.ann.post(f"{API}/auth/keys", json={"name": "w", "scopes": ["read", "write"]}).json()["secret"]
    holder = TestClient(world.app, base_url=HOSTED_ORIGIN, follow_redirects=False)
    holder.headers.update({"Authorization": f"Bearer {key}"})
    render_routes = [
        t
        for t in TENANT
        if re.fullmatch(
            r"/(compose/export|compose/render-queue|compose/projects/\{name\}/render|assets/\{asset_id\}/(split|highlights-video))",
            t,
        )
    ]
    assert len(render_routes) == 5
    for template in render_routes:
        response = holder.post(fill(template, world), json={})
        assert response.status_code == 403 and "render" in response.json()["detail"], template


def test_every_admin_route_refuses_an_account_without_the_admin_flag(world):
    paths = world.app.openapi()["paths"]
    for template in sorted(ADMIN):
        for method in paths[API + template]:
            for client in (world.ann, world.bob):
                response = client.request(method.upper(), fill(template, world), json={})
                assert response.status_code == 403 and response.json()["code"] == "admin.required", (method, template)


# --- one user cannot reach another's data ------------------------------------------------------------------------------


# Routes that name no one else's resource: they act on the caller's own data (a list, a new project, a scan of their own
# files), so another user gets a normal answer about THEIR data. Their body must still hold none of Ann's markers.
# Deleting (to the trash) Ann's own project or asset: Bob must get a 404; Ann is not sent these in the loop above.
OWNER_DESTROYS = {("DELETE", "/assets/{asset_id}"), ("DELETE", "/compose/projects/{name}")}
OWN_DATA = {
    ("GET", "/assets"),
    ("GET", "/browse"),
    ("GET", "/compose/projects"),
    ("GET", "/compose/render-queue"),
    ("GET", "/jobs"),
    ("GET", "/trash"),
    ("POST", "/compose/projects"),  # creates Bob's own project
    ("POST", "/library/scan"),
    ("POST", "/assets/upload"),  # a file into Bob's own workspace
    ("DELETE", "/preview-range-requests/{key}"),  # idempotency keys are remembered per principal; always 204
    ("POST", "/uploads"),
}


def test_every_tenant_route_is_404_or_invalid_for_another_user(world):
    outcomes = {}
    for method, template, url, params, body in tenant_requests(world):
        response = send(world.bob, method, url, params, body)
        outcomes[(method, template)] = response.status_code
        if (method, template) in OWN_DATA:
            assert response.status_code < 500, (method, template, response.status_code)
            assert not any(m in response.text for m in MARKERS), (method, template)
            continue
        if template.startswith("/uploads") and response.status_code == 501:
            # Resumable upload needs an object store; with in-memory media there is nothing to reach. The S3-backed
            # test (test_tenant_isolation_backends.py) asserts the 404 for another tenant's upload.
            assert response.json()["code"] == "upload.unsupported_backend"
            continue
        assert response.status_code in (404, 422, 400), (method, template, response.status_code, response.text[:200])
        # A 404 or 422 may echo what Bob himself sent (her file's name); it must never carry what only Ann's data holds.
        assert "ann-secret-result" not in response.text, (method, template)
    assert len(outcomes) > 100
    # the same requests as Ann are not simply all failing: her data is really there
    by_ann = {
        (m, t): send(world.ann, m, u, p, b).status_code
        for m, t, u, p, b in tenant_requests(world)
        if (m, t) not in OWNER_DESTROYS  # Ann trashing her own data would starve the probes that follow
    }
    reachable = [k for k, status in by_ann.items() if status < 400 and k in outcomes]
    assert len(reachable) >= 25, "the probes no longer reach Ann's data, so they prove nothing"


def test_the_core_resources_are_200_for_the_owner_and_404_for_others(world):
    w = world
    cases = [
        ("GET", f"{API}/assets/{w.a_asset}", None),
        ("GET", f"{API}/assets/{w.a_asset}/timeline", None),
        ("GET", f"{API}/compose/projects/{w.a_project}", None),
        ("GET", f"{API}/jobs/{w.a_job}", None),
        ("GET", f"{API}/state", {"path": w.a_path}),
        ("GET", f"{API}/media/source", {"path": w.a_path}),
        ("GET", f"{API}/media/asset/{w.a_asset}", None),
    ]
    for method, url, params in cases:
        assert w.ann.request(method, url, params=params).status_code == 200, url
        theirs = w.bob.request(method, url, params=params)
        assert theirs.status_code == 404, (url, theirs.status_code)
    assert w.bob.post(f"{API}/jobs/{w.a_job}/cancel").status_code == 404
    assert w.bob.get(f"{API}/analyze/{w.a_job}").status_code == 404


def test_lists_show_each_user_only_their_own(world):
    w = world
    for url in ("/assets", "/compose/projects", "/jobs", "/browse", "/compose/render-queue"):
        mine = w.ann.get(API + url)
        theirs = w.bob.get(API + url)
        assert mine.status_code == theirs.status_code == 200, url
        assert any(m in mine.text for m in MARKERS) or url == "/compose/render-queue", url
        assert not any(m in theirs.text for m in MARKERS), url


def test_a_state_changing_probe_leaves_the_owners_data_untouched(world):
    w = world
    before = w.ann.get(f"{API}/compose/projects/{w.a_project}").json()
    for method, template, url, params, body in tenant_requests(w):
        if method != "GET":
            send(w.bob, method, url, params, body)
    assert w.ann.get(f"{API}/compose/projects/{w.a_project}").json() == before
    assert w.jobs.status(w.a_job).state == "done" and not w.jobs.status(w.a_job).cancel_requested
    assert set(w.projects) - {"local"} <= {w.ann.account_id, w.bob.account_id}  # "local": the event bus's own store
    assert w.media_of(w.ann).is_file(w.a_path)


def test_a_key_is_scoped_to_its_owner_everywhere(world):
    w = world
    key = w.bob.post(f"{API}/auth/keys", json={"name": "bobs", "scopes": ["read", "write", "render"]}).json()["secret"]
    holder = TestClient(w.app, base_url=HOSTED_ORIGIN, follow_redirects=False)
    holder.headers.update({"Authorization": f"Bearer {key}"})
    assert holder.get(f"{API}/whoami").json()["id"] == w.bob.account_id
    assert holder.get(f"{API}/assets/{w.a_asset}").status_code == 404
    assert holder.get(f"{API}/compose/projects/{w.a_project}").status_code == 404
    assert holder.get(f"{API}/jobs/{w.a_job}").status_code == 404
    assert w.ann.get(f"{API}/auth/keys").json()["keys"] == []  # Bob's key is not on Ann's page


def test_media_ids_are_not_guessable_across_tenants_even_with_the_same_name(world):
    """Bob uploads a file under the very name Ann used: it is his own file, and hers is untouched."""
    w = world
    w.media_of(w.bob).add(w.a_path, b"BOB" * 100, info=MediaInfo(5.0, 320, 240, True))
    bobs = w.bob.post(f"{API}/assets/register", json={"path": w.a_path})
    assert bobs.status_code in (200, 201)
    assert bobs.json()["id"] != w.a_asset or w.bob.get(f"{API}/assets/{bobs.json()['id']}").json()["duration"] == 5.0
    assert w.ann.get(f"{API}/assets/{w.a_asset}").json()["duration"] == 60.0
