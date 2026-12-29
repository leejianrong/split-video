"""Your own account over HTTP (SPL-215): export (projects in the sidecar format, links for files) and closing."""

import pytest
from conftest import HOSTED_ORIGIN, hosted_defaults
from fake_oidc import sign_in
from fastapi.testclient import TestClient

from split_video.editor.app import create_app
from split_video.ffmpeg import MediaInfo
from split_video.jobs import InProcessJobQueue
from split_video.media_store import InMemoryMediaStore
from split_video.store import InMemoryProjectStore, SavedSegment
from split_video.store_provider import TenantStoreProvider

API = "/api/v1"


class World:
    def __init__(self, tmp_path, hosted, idp, project_store):
        self.media: dict[str, InMemoryMediaStore] = {}
        self.provider = TenantStoreProvider(project_store, lambda t: self.media.setdefault(t, InMemoryMediaStore()))
        self.app = create_app(
            tmp_path, hosted_defaults(), provider=self.provider, jobs=InProcessJobQueue(), identity=hosted
        )
        self.hosted, self.idp = hosted, idp

    def browser(self, who):
        client = TestClient(self.app, base_url=HOSTED_ORIGIN, follow_redirects=False)
        sign_in(client, self.idp, who)
        info = client.get(f"{API}/auth/session").json()
        client.account_id = info["account"]["id"]
        client.headers.update({"X-CSRF-Token": info["csrf_token"]})
        return client


@pytest.fixture
def world(tmp_path, hosted, idp):
    return World(tmp_path, hosted, idp, lambda tenant: InMemoryProjectStore())


def test_the_export_lists_your_files_and_nobody_elses(world):
    ann, bob = world.browser("ann"), world.browser("bob")
    world.media[ann.account_id] = InMemoryMediaStore()
    world.media[ann.account_id].add("gig.mp4", b"x" * 100, info=MediaInfo(10.0, 320, 240, True))
    world.media[ann.account_id].add(".split-video-uploads/abc.json", b"{}")
    world.media[bob.account_id] = InMemoryMediaStore()
    world.media[bob.account_id].add("bob-secret.mp4", b"y" * 10)
    mine = ann.get(f"{API}/account/export")
    assert mine.status_code == 200, mine.text
    body = mine.json()
    assert body["account"] == ann.account_id and body["media_bytes"] == 100
    assert [m["media_id"] for m in body["media"]] == ["gig.mp4"]  # no upload state; links need an object store
    assert "bob-secret" not in mine.text
    assert ann.get(f"{API}/account/export", params={"expires_in": 99999}).status_code == 422


def test_the_export_carries_the_sidecar_documents_from_a_database(tmp_path, hosted, idp, pg_pool):
    import uuid

    from split_video.postgres_store import PostgresProjectStore

    tag = uuid.uuid4().hex
    made: list[str] = []

    def projects(tenant):
        made.append(tenant)
        return PostgresProjectStore(pg_pool, tenant)

    world = World(tmp_path, hosted, idp, projects)
    ann, bob = world.browser("ann"), world.browser("bob")
    PostgresProjectStore(pg_pool, ann.account_id).save_split(f"{tag}.mp4", [SavedSegment(0.0, 5.0)])
    PostgresProjectStore(pg_pool, bob.account_id).save_split("bobs.mp4", [SavedSegment(0.0, 5.0)])
    try:
        body = ann.get(f"{API}/account/export").json()
        assert [p["filename"] for p in body["projects"]] == [f"{tag}.mp4.split-video-project.json"]
        assert body["projects"][0]["document"]["revision"] >= 1 and "bobs" not in str(body)
    finally:
        with pg_pool.connection() as conn:
            conn.execute("DELETE FROM sv_projects WHERE tenant = ANY(%s)", ([ann.account_id, bob.account_id],))


def test_closing_needs_the_account_id_and_a_session_and_ends_the_credentials(world, hosted):
    ann = world.browser("ann")
    key = ann.post(f"{API}/auth/keys", json={"name": "k", "scopes": ["read", "write"]}).json()["secret"]
    holder = TestClient(world.app, base_url=HOSTED_ORIGIN)
    holder.headers["Authorization"] = f"Bearer {key}"
    assert (
        holder.post(f"{API}/account/close", json={"confirm": ann.account_id}).json()["code"] == "auth.session_required"
    )
    assert ann.post(f"{API}/account/close", json={"confirm": "nope"}).status_code == 422
    assert hosted.service.store.get_account(ann.account_id).closed_at is None
    closed = ann.post(f"{API}/account/close", json={"confirm": ann.account_id})
    assert closed.status_code == 200 and closed.json() == {"closed": True, "delete_after_days": 30}
    assert hosted.service.store.get_account(ann.account_id).closed_at is not None
    assert ann.get(f"{API}/whoami").status_code == 401 and holder.get(f"{API}/whoami").status_code == 401
    # signing in again is refused and says why
    client = TestClient(world.app, base_url=HOSTED_ORIGIN, follow_redirects=False)
    assert sign_in(client, world.idp, "ann").json()["code"] == "account.closed"
