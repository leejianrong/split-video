"""Share links (SPL-223): a link opens one project, by role, until it expires or is revoked; over HTTP and MCP."""

import re
import time

import pytest
from conftest import HOSTED_ORIGIN
from mcp_http import McpWorld, call, call_error, error_of
from starlette.testclient import TestClient

from split_video import proxy
from split_video.ffmpeg import MediaInfo
from split_video.media_store import InMemoryMediaStore

API = "/api/v1"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def world(tmp_path, hosted, idp):
    return McpWorld(tmp_path, hosted, idp)


def seed(world):
    ann = world.browser("ann")
    media = world.media.setdefault(ann.account_id, InMemoryMediaStore())
    for name in ("gig.mp4", "other.mp4"):
        media.add(name, name.encode() * 50, info=MediaInfo(10.0, 320, 240, True))
    for project, path in (("reel", "gig.mp4"), ("secret", "other.mp4")):
        assert ann.post(f"{API}/compose/projects", json={"name": project}).status_code in (200, 201)
        assert ann.post(f"{API}/compose/projects/{project}/clips", json={"path": path}).status_code == 200
    ann.assets = {a["path"]: a["id"] for a in ann.get(f"{API}/assets").json()["assets"]}
    return ann


def link(world, ann, project="reel", role="view", days=7):
    made = ann.post(f"{API}/compose/projects/{project}/shares", json={"role": role, "expires_in_days": days})
    assert made.status_code == 201, made.text
    holder = TestClient(world.app, base_url=HOSTED_ORIGIN, follow_redirects=False)
    holder.headers.update({"Authorization": f"Bearer {made.json()['token']}"})
    return made.json(), holder


def test_the_owner_creates_lists_and_revokes(world):
    ann = seed(world)
    made, holder = link(world, ann)
    assert made["token"].startswith("svs_") and made["role"] == "view" and made["status"] == "active"
    assert made["expires_at"] - made["created_at"] == pytest.approx(7 * 86400)
    listed = ann.get(f"{API}/compose/projects/reel/shares").json()["shares"]
    assert [s["id"] for s in listed] == [made["id"]] and "token" not in listed[0]
    assert made["token"] not in repr(vars(world.hosted.shares.store))  # only the hash is kept
    assert holder.get(f"{API}/share/project").status_code == 200
    revoked = ann.delete(f"{API}/compose/projects/reel/shares/{made['id']}").json()
    assert revoked["status"] == "revoked"
    assert holder.get(f"{API}/share/project").status_code == 401
    assert ann.delete(f"{API}/compose/projects/secret/shares/{made['id']}").json()["code"] == "share.not_found"


def test_role_and_lifetime_are_validated(world):
    ann = seed(world)
    for body in ({"role": "admin"}, {"expires_in_days": 91}, {"expires_in_days": 0}):
        bad = ann.post(f"{API}/compose/projects/reel/shares", json=body)
        assert bad.status_code == 422 and bad.json()["code"] == "share.invalid", body
    assert ann.post(f"{API}/compose/projects/nothing/shares", json={}).status_code == 404


def test_a_view_link_reads_one_project_and_cannot_write(world):
    ann = seed(world)
    _, holder = link(world, ann)
    shown = holder.get(f"{API}/share/project").json()
    assert shown["role"] == "view" and shown["project"]["name"] == "reel"
    refused = holder.post(f"{API}/share/ops", json={"schema_version": 1, "ops": [{"op": "add_track", "kind": "audio"}]})
    assert refused.status_code == 403 and refused.json()["error"] == "insufficient_scope"
    assert ann.get(f"{API}/compose/projects/reel").json()["revision"] == shown["project"]["revision"]


def test_an_edit_link_writes_with_revisions_and_cannot_add_recordings(world):
    ann = seed(world)
    _, holder = link(world, ann, role="edit")
    shown = holder.get(f"{API}/share/project").json()
    revision = shown["project"]["revision"]
    ops = {"schema_version": 1, "ops": [{"op": "add_track", "kind": "audio"}]}
    done = holder.post(f"{API}/share/ops", json=ops, headers={"If-Match": str(revision)})
    assert done.status_code == 200, done.text
    assert len(ann.get(f"{API}/compose/projects/reel").json()["tracks"]) == 2
    stale = holder.post(f"{API}/share/ops", json=ops, headers={"If-Match": str(revision)})
    assert stale.status_code == 409 and stale.json()["error"] == "revision_conflict"
    other = holder.post(f"{API}/share/ops", json={**ops, "project": "secret"})
    assert other.status_code == 422 and len(ann.get(f"{API}/compose/projects/secret").json()["tracks"]) == 1
    add = holder.post(f"{API}/share/ops", json={"schema_version": 1, "ops": [{"op": "add_clip", "path": "other.mp4"}]})
    assert add.status_code == 403 and add.json()["code"] == "share.op_not_allowed"


def test_a_link_reaches_no_other_route(world):
    ann = seed(world)
    made, holder = link(world, ann, role="edit")
    paths = world.app.openapi()["paths"]
    seen = 0
    for path, methods in paths.items():
        if path.startswith(f"{API}/share/") or path in {f"{API}/auth/{x}" for x in ("login", "callback", "config")}:
            continue
        if path.startswith(f"{API}/auth/device") and "approve" not in path:
            continue  # the public device routes answer anyone
        for method in methods:
            url = re.sub(r"\{\w+\}", "x", path)
            response = holder.request(method.upper(), url)
            assert response.status_code == 403 and response.json()["error"] == "share_scope", (method, path)
            seen += 1
    assert seen > 100
    # and nobody else uses the share routes: a session and an API key are refused, an anonymous caller is 401
    assert ann.get(f"{API}/share/project").status_code == 403
    key = ann.post(f"{API}/auth/keys", json={"name": "k", "scopes": ["read"]}).json()["secret"]
    keyed = TestClient(world.app, base_url=HOSTED_ORIGIN, follow_redirects=False)
    assert keyed.get(f"{API}/share/project", headers={"Authorization": f"Bearer {key}"}).status_code == 403
    assert keyed.get(f"{API}/share/project").status_code == 401
    assert made["token"] not in holder.get(f"{API}/share/project").text


def test_another_account_cannot_manage_the_links(world):
    ann = seed(world)
    made, holder = link(world, ann)
    bob = world.browser("bob")
    base = f"{API}/compose/projects/reel/shares"
    assert bob.get(base).status_code == 404
    assert bob.post(base, json={}).status_code == 404
    assert bob.delete(f"{base}/{made['id']}").status_code == 404
    assert holder.get(f"{API}/share/project").status_code == 200


def test_expired_unknown_and_suspended_owner_links_stop_working(world):
    ann = seed(world)
    _, holder = link(world, ann, days=1)
    _, kept = link(world, ann, days=30)
    forged = TestClient(world.app, base_url=HOSTED_ORIGIN, headers={"Authorization": "Bearer svs_nope"})
    assert forged.get(f"{API}/share/project").status_code == 401
    world.hosted.shares.clock = lambda: time.time() + 2 * 86400
    assert holder.get(f"{API}/share/project").status_code == 401
    assert kept.get(f"{API}/share/project").status_code == 200
    world.hosted.service.disable(ann.account_id)
    assert kept.get(f"{API}/share/project").status_code == 401
    world.hosted.service.enable(ann.account_id)
    assert kept.get(f"{API}/share/project").status_code == 200
    world.hosted.service.close_account(world.hosted.service.store.get_account(ann.account_id))
    assert kept.get(f"{API}/share/project").status_code == 401


def test_a_link_plays_only_the_recordings_of_its_project(world, monkeypatch):
    ann = seed(world)
    _, holder = link(world, ann)
    monkeypatch.setattr(
        proxy,
        "playback_url",
        lambda m, a, p: {"url": "https://s3.test/x", "direct": True, "expires_in": 900, "content_type": "video/mp4"},
    )
    ok = holder.get(f"{API}/share/assets/{ann.assets['gig.mp4']}/proxy/url")
    assert ok.status_code == 200 and ok.json()["url"] == "https://s3.test/x"
    for asset in (ann.assets["other.mp4"], "f" * 16):
        assert holder.get(f"{API}/share/assets/{asset}/proxy/url").status_code == 404


@pytest.mark.anyio
async def test_the_mcp_tools_return_the_http_json(world):
    ann = seed(world)
    made = ann.post(f"{API}/compose/projects/reel/shares", json={"role": "edit"}).json()
    key, read = world.key("ann"), world.key("ann", ["read"], "ro")
    async with world.serving():
        async with world.client(key) as client:
            tools = {t.name for t in (await client.list_tools()).tools}
            assert {"create_share", "list_shares", "revoke_share"} <= tools
            created = await call(client, "create_share", name="reel", role="view", expires_in_days=3)
            assert set(created) == set(made) and created["role"] == "view"
            listed = await call(client, "list_shares", name="reel")
            assert listed == ann.get(f"{API}/compose/projects/reel/shares").json()
            gone = await call(client, "revoke_share", name="reel", share_id=created["id"])
            assert gone["status"] == "revoked"
            missing = error_of(await call_error(client, "revoke_share", name="reel", share_id="nope"))
            assert missing["code"] == "share.not_found"
            bad = error_of(await call_error(client, "create_share", name="reel", role="owner"))
            assert bad["code"] == "share.invalid"
        async with world.client(read) as client:
            assert {t.name for t in (await client.list_tools()).tools} & {"create_share", "revoke_share"} == set()
        # a link token is not an API key: the MCP door refuses it
        with pytest.raises(BaseException):  # noqa: B017 - the transport raises (in a task group) on the 401
            async with world.client(made["token"]) as client:
                await client.list_tools()
