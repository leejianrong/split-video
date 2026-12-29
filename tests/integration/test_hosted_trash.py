"""Delete with undo over HTTP and MCP (SPL-244): the same JSON, scopes, and only the owner's own items."""

import pytest
from mcp_http import McpWorld, call, call_error, error_of

from split_video.ffmpeg import MediaInfo
from split_video.media_store import InMemoryMediaStore

API = "/api/v1"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def world(tmp_path, hosted, idp):
    return McpWorld(tmp_path, hosted, idp)


def seed(world, who="ann"):
    browser = world.browser(who)
    media = world.media.setdefault(browser.account_id, InMemoryMediaStore())
    media.add("gig.mp4", b"x" * 100, info=MediaInfo(10.0, 320, 240, True))
    asset = browser.post(f"{API}/assets/register", json={"path": "gig.mp4"}).json()["id"]
    assert browser.post(f"{API}/compose/projects", json={"name": "reel"}).status_code in (200, 201)
    return browser, asset


def test_delete_list_restore_over_http(world):
    ann, asset = seed(world)
    project = ann.delete(f"{API}/compose/projects/reel")
    assert project.status_code == 200, project.text
    assert set(project.json()) == {"id", "kind", "name", "deleted_at", "expires_at", "size"}
    assert "reel" not in str(ann.get(f"{API}/compose/projects").json())
    gone = ann.delete(f"{API}/assets/{asset}").json()
    listed = ann.get(f"{API}/trash").json()
    assert listed["retention_days"] == 7 and {i["id"] for i in listed["items"]} == {project.json()["id"], gone["id"]}
    assert ann.get(f"{API}/assets").json() == [] or "gig.mp4" not in str(ann.get(f"{API}/assets").json())
    assert ann.post(f"{API}/trash/{project.json()['id']}/restore").json()["restored"] == {
        "kind": "project",
        "name": "reel",
        "asset": None,
        "media_id": None,
    }
    assert ann.post(f"{API}/trash/{gone['id']}/restore").json()["restored"]["asset"] == asset
    assert ann.get(f"{API}/trash").json()["items"] == []
    missing = ann.post(f"{API}/trash/t_nope/restore")
    assert missing.status_code == 404 and missing.json()["code"] == "trash.not_found"


def test_name_taken_and_empty_now(world):
    ann, _ = seed(world)
    item = ann.delete(f"{API}/compose/projects/reel").json()
    assert ann.post(f"{API}/compose/projects", json={"name": "reel"}).status_code in (200, 201)
    taken = ann.post(f"{API}/trash/{item['id']}/restore")
    assert taken.status_code == 409 and taken.json()["code"] == "trash.name_taken"
    assert ann.delete(f"{API}/trash/{item['id']}").json()["purged"] is True
    assert ann.get(f"{API}/trash").json()["items"] == []
    assert ann.delete(f"{API}/compose/projects/nothing").status_code == 404


def test_scopes_and_other_users(world):
    ann, _ = seed(world)
    item = ann.delete(f"{API}/compose/projects/reel").json()
    bob = world.browser("bob")
    assert bob.get(f"{API}/trash").json()["items"] == []
    assert bob.post(f"{API}/trash/{item['id']}/restore").status_code == 404
    assert bob.delete(f"{API}/trash/{item['id']}").status_code == 404
    assert [i["id"] for i in ann.get(f"{API}/trash").json()["items"]] == [item["id"]]


@pytest.mark.anyio
async def test_an_agent_deletes_and_restores_over_mcp(world):
    ann, asset = seed(world)
    http = ann.delete(f"{API}/compose/projects/reel").json()
    ann.post(f"{API}/trash/{http['id']}/restore")
    key, read = world.key("ann"), world.key("ann", ["read"], "ro")
    async with world.serving():
        async with world.client(key) as client:
            tools = {t.name for t in (await client.list_tools()).tools}
            assert {"delete_project", "delete_asset", "list_trash", "restore_trash_item"} <= tools
            assert "purge_trash" not in tools
            item = await call(client, "delete_project", name="reel")
            assert set(item) == set(http) and item["name"] == "reel"
            assert [i["id"] for i in (await call(client, "list_trash"))["items"]] == [item["id"]]
            done = await call(client, "restore_trash_item", item_id=item["id"])
            assert done["restored"]["name"] == "reel"
            missing = error_of(await call_error(client, "restore_trash_item", item_id="t_nope"))
            assert missing["code"] == "trash.not_found"
            moved = await call(client, "delete_asset", asset_id=asset)
            assert moved["kind"] == "asset" and moved["name"] == "gig.mp4"
        async with world.client(read) as client:
            assert "delete_project" not in {t.name for t in (await client.list_tools()).tools}
