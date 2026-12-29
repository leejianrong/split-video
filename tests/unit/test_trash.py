"""Delete with undo (SPL-244): projects and assets go to the trash for 7 days, come back unchanged, still count against the
quota, and the retention sweep removes them afterwards. Engine rules on in-memory stores; the Postgres and S3 behaviour,
the sweep and the commands on a scratch Postgres and moto S3."""

import hashlib
import json
import os
import subprocess
import time
import uuid

import httpx
import pytest

from split_video import assets, trash
from split_video import resumable_upload as ru
from split_video.accounts import Account
from split_video.admin import AdminService
from split_video.audit import InMemoryAuditLog
from split_video.ffmpeg import MediaInfo
from split_video.identity_service import IdentityService
from split_video.invites import InMemoryInviteStore
from split_video.lifecycle import TRASH_DAYS, Lifecycle
from split_video.media_import import ImportError_
from split_video.media_store import InMemoryMediaStore
from split_video.quota import measure
from split_video.service_areas import TRASH_DIR
from split_video.store import InMemoryProjectStore, SavedSegment
from split_video.timeline import AssetNotFoundError, ProjectNotFoundError
from split_video.upload_guard import UploadGuard

DAY = 86400


def test_the_two_retention_numbers_agree():
    assert trash.TRASH_DAYS == TRASH_DAYS == 7


def error_code(fn, *args):
    with pytest.raises(ImportError_) as caught:
        fn(*args)
    return caught.value.error_code


# --- projects ------------------------------------------------------------------------------------------------


def test_a_deleted_project_is_hidden_listed_in_the_trash_and_restored_unchanged():
    store = InMemoryProjectStore()
    store.create_timeline("reel")
    store.create_timeline("other")
    before = store.load_timeline("reel")
    item = trash.delete_project(store, "reel", now=1000.0)
    assert item["kind"] == "project" and item["name"] == "reel" and item["expires_at"] == 1000.0 + 7 * DAY
    assert store.list_timelines() == ["other"] and not store.timeline_exists("reel")
    listed = trash.list_trash(store)
    assert listed["retention_days"] == 7 and [i["id"] for i in listed["items"]] == [item["id"]]
    done = trash.restore(store, InMemoryMediaStore(), item["id"])
    assert done["restored"] == {"kind": "project", "name": "reel"}
    assert store.list_timelines() == ["other", "reel"] and store.load_timeline("reel") == before
    assert trash.list_trash(store)["items"] == []


def test_restoring_a_project_whose_name_was_taken_is_refused_and_keeps_the_item():
    store = InMemoryProjectStore()
    store.create_timeline("reel")
    item = trash.delete_project(store, "reel")
    store.create_timeline("reel")
    assert error_code(trash.restore, store, InMemoryMediaStore(), item["id"]) == "trash.name_taken"
    assert [i["id"] for i in trash.list_trash(store)["items"]] == [item["id"]]
    with pytest.raises(ProjectNotFoundError):
        trash.delete_project(store, "nothing")


def test_purge_removes_an_item_and_unknown_ids_are_not_found():
    store = InMemoryProjectStore()
    store.create_timeline("reel")
    item = trash.delete_project(store, "reel")
    assert trash.purge(store, InMemoryMediaStore(), item["id"])["purged"] is True
    assert error_code(trash.restore, store, InMemoryMediaStore(), item["id"]) == "trash.not_found"
    assert error_code(trash.purge, store, InMemoryMediaStore(), "t_nope") == "trash.not_found"


def test_local_files_have_no_trash(tmp_path):
    from split_video.local_media_store import LocalMediaStore
    from split_video.local_store import LocalProjectStore

    store = LocalProjectStore(tmp_path)
    assert error_code(trash.list_trash, store) == "trash.unsupported_backend"
    assert error_code(trash.delete_project, store, "reel") == "trash.unsupported_backend"
    assert (
        error_code(trash.delete_asset, store, LocalMediaStore(tmp_path), "a_" + "0" * 16) == "trash.unsupported_backend"
    )


# --- assets --------------------------------------------------------------------------------------------------


def library():
    media = InMemoryMediaStore()
    media.add("gig.mp4", b"g" * 5000, info=MediaInfo(60.0, 320, 240, True))
    media.add("sub/reel.mp4", b"r" * 3000, info=MediaInfo(30.0, 320, 240, True))
    return media, InMemoryProjectStore(), {a: assets.register_path(media, a).id for a in ("gig.mp4", "sub/reel.mp4")}


def test_a_deleted_asset_leaves_the_library_but_its_bytes_stay_and_count():
    media, store, ids = library()
    used_before = measure(media).stored
    item = trash.delete_asset(store, media, ids["gig.mp4"], now=5.0)
    assert item["kind"] == "asset" and item["name"] == "gig.mp4" and item["size"] == 5000
    assert [a.path for a in assets.list_assets(media)] == ["sub/reel.mp4"]
    assert not media.exists("gig.mp4") and media.exists(f"{TRASH_DIR}/{item['id']}/gig.mp4")
    assert measure(media).stored == used_before  # still counted against the quota
    with pytest.raises(AssetNotFoundError):
        trash.delete_asset(store, media, ids["gig.mp4"])


def test_restoring_an_asset_brings_back_the_same_id_and_a_taken_name_gets_a_free_one():
    media, store, ids = library()
    item = trash.delete_asset(store, media, ids["sub/reel.mp4"])
    done = trash.restore(store, media, item["id"])
    assert done["restored"] == {"kind": "asset", "asset": ids["sub/reel.mp4"], "media_id": "sub/reel.mp4"}
    assert {a.id for a in assets.list_assets(media)} == set(ids.values()) and trash.list_trash(store)["items"] == []
    second = trash.delete_asset(store, media, ids["gig.mp4"])
    media.add("gig.mp4", b"another file", info=MediaInfo(5.0, 320, 240, True))  # the name is taken meanwhile
    done = trash.restore(store, media, second["id"])
    assert done["restored"]["media_id"] == "gig (2).mp4" and media.read("gig (2).mp4") == b"g" * 5000


def test_emptying_the_trash_frees_the_storage():
    media, store, ids = library()
    item = trash.delete_asset(store, media, ids["gig.mp4"])
    before = measure(media).stored
    trash.purge(store, media, item["id"])
    assert measure(media).stored == before - 5000 and not media.exists(f"{TRASH_DIR}/{item['id']}/gig.mp4")


# --- Postgres and S3 -----------------------------------------------------------------------------------------


def sha(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture(scope="module")
def clip_bytes(tmp_path_factory):
    path = tmp_path_factory.mktemp("clip") / "c.mkv"
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=5:duration=1"]
    subprocess.run([*cmd, "-c:v", "mpeg4", "-q:v", "5", str(path)], check=True, timeout=60, capture_output=True)
    return path.read_bytes()


class World:
    def __init__(self, pg_pool, s3_area):
        from split_video.postgres_identity import PostgresIdentityStore
        from split_video.postgres_lifecycle import PostgresBlocklist, PostgresTenantData
        from split_video.postgres_store import PostgresProjectStore
        from split_video.s3_media_store import S3MediaStore

        self.pool = pg_pool
        self.issuer = f"https://test-{uuid.uuid4().hex}.example"
        self.client, self.bucket, self.prefix = s3_area("s3-moto")
        self.identity = PostgresIdentityStore(pg_pool)
        self.now = time.time()
        self.tenants: list[str] = []
        self._media, self._projects = {}, {}
        self.S3, self.Projects = S3MediaStore, PostgresProjectStore
        self.life = Lifecycle(
            self.identity, PostgresTenantData(pg_pool), self.media, PostgresBlocklist(pg_pool), clock=lambda: self.now
        )

    def account(self, name):
        made = self.identity.create_account(Account(uuid.uuid4().hex, self.issuer, name, f"{name}@x.test", name, 1.0))
        self.tenants.append(made.id)
        return made

    def media(self, tenant):
        if tenant not in self._media:
            self._media[tenant] = self.S3(self.client, self.bucket, f"{self.prefix}{tenant}/")
            self._media[tenant].upload_guard = UploadGuard()
        return self._media[tenant]

    def projects(self, tenant):
        return self._projects.setdefault(tenant, self.Projects(self.pool, tenant))

    def upload(self, tenant, name, data):
        media = self.media(tenant)
        state = ru.start(media, name, len(data), sha(data))
        for part in ru.part_urls(media, state["upload_id"], [1])["parts"]:
            assert httpx.request(part["method"], part["url"], content=data, headers=part["headers"]).status_code == 200
        ru.complete(media, state["upload_id"])
        return assets.register_path(media, name).id

    def listing(self, tenant):
        return sorted(o.media_id for o in self.media(tenant).iter_objects())

    def admin(self):
        return AdminService(
            IdentityService(self.identity),
            InMemoryInviteStore(),
            InMemoryAuditLog(),
            "tester",
            lambda: self.now,
            self.life,
        )


@pytest.fixture
def world(pg_pool, s3_area):
    w = World(pg_pool, s3_area)
    yield w
    with pg_pool.connection() as conn:
        conn.execute("DELETE FROM sv_trash WHERE tenant = ANY(%s)", (w.tenants,))
        conn.execute("DELETE FROM sv_projects WHERE tenant = ANY(%s)", (w.tenants,))
        conn.execute("DELETE FROM sv_accounts WHERE issuer = %s", (w.issuer,))


def test_a_postgres_project_keeps_its_undo_history_through_the_trash(world):
    ann, bob = world.account("ann"), world.account("bob")
    store = world.projects(ann.id)
    store.save_split("gig.mkv", [SavedSegment(0.0, 1.0)])
    store.create_timeline("reel")
    store.update_timeline("reel", lambda p: p, label="Touch")
    revision = store.load_timeline("reel").revision
    item = trash.delete_project(store, "reel", now=world.now)
    assert store.list_timelines() == [] and [i["name"] for i in trash.list_trash(store)["items"]] == ["reel"]
    assert trash.list_trash(world.projects(bob.id))["items"] == []  # nobody else sees it
    assert error_code(trash.restore, world.projects(bob.id), world.media(bob.id), item["id"]) == "trash.not_found"
    trash.restore(store, world.media(ann.id), item["id"])
    assert store.list_timelines() == ["reel"] and store.load_timeline("reel").revision == revision
    assert store.history_state("split", "reel") is not None
    taken = trash.delete_project(store, "reel")
    store.create_timeline("reel")
    assert error_code(trash.restore, store, world.media(ann.id), taken["id"]) == "trash.name_taken"


def test_an_s3_asset_moves_server_side_and_comes_back(world, clip_bytes):
    ann = world.account("ann")
    asset_id = world.upload(ann.id, "gig.mkv", clip_bytes)
    store, media = world.projects(ann.id), world.media(ann.id)
    item = trash.delete_asset(store, media, asset_id)
    assert [k for k in world.listing(ann.id) if "gig.mkv" in k] == [f"{TRASH_DIR}/{item['id']}/gig.mkv"]
    assert assets.list_assets(media) == []
    # the trash is not reachable as a file
    from split_video import downloads

    with pytest.raises(downloads.DownloadError):
        downloads.link(media, f"{TRASH_DIR}/{item['id']}/gig.mkv")
    done = trash.restore(store, media, item["id"])
    assert done["restored"]["asset"] == asset_id
    assert media.is_file("gig.mkv") and [a.id for a in assets.list_assets(media)] == [asset_id]


def test_the_sweep_removes_the_trash_after_seven_days_and_not_before(world, clip_bytes):
    ann, bob = world.account("ann"), world.account("bob")
    asset_id = world.upload(ann.id, "gig.mkv", clip_bytes)
    world.projects(ann.id).create_timeline("reel")
    trash.delete_asset(world.projects(ann.id), world.media(ann.id), asset_id, now=world.now)
    trash.delete_project(world.projects(ann.id), "reel", now=world.now)
    world.projects(bob.id).create_timeline("bobs")
    trash.delete_project(world.projects(bob.id), "bobs", now=world.now - 10 * DAY)  # bob's is already old
    admin = world.admin()

    world.now += 6 * DAY
    plan = admin.sweep()
    assert plan["dry_run"] is True and plan["trash"]["count"] == 1  # only bob's
    assert plan["trash"]["items"][0]["account"] == bob.id and plan["trash"]["items"][0]["name"] == "bobs"
    admin.sweep(execute=True)
    assert len(trash.list_trash(world.projects(ann.id))["items"]) == 2
    assert trash.list_trash(world.projects(bob.id))["items"] == []

    world.now += 2 * DAY  # 8 days after ann deleted
    plan = admin.sweep()
    assert plan["trash"]["count"] == 2 and plan["trash"]["bytes"] == len(clip_bytes)
    assert any(TRASH_DIR in k for k in world.listing(ann.id))  # a dry run deletes nothing
    result = admin.sweep(execute=True)
    assert result["trash"]["count"] == 2
    assert trash.list_trash(world.projects(ann.id))["items"] == []
    assert not any(TRASH_DIR in k for k in world.listing(ann.id))
    assert admin.sweep(execute=True)["trash"]["count"] == 0
    assert admin.audit_log(target="all")[0]["details"]["trash"] == 0


def test_purging_an_account_removes_its_trash_rows(world, clip_bytes):
    ann = world.account("ann")
    world.projects(ann.id).create_timeline("reel")
    trash.delete_project(world.projects(ann.id), "reel")
    plan = world.admin().purge_user(ann.id)
    assert plan["db_trash"] == 1
    done = world.admin().purge_user(ann.id, ann.id)
    assert done["db_trash_deleted"] == 1


def test_the_commands(world, clip_bytes, monkeypatch, moto_s3_endpoint):
    from typer.testing import CliRunner

    from split_video.cli import app

    monkeypatch.setenv("SPLIT_VIDEO_DATABASE_URL", os.environ["SPLIT_VIDEO_TEST_DATABASE_URL"])
    for name, value in {
        "SPLIT_VIDEO_S3_BUCKET": world.bucket,
        "SPLIT_VIDEO_S3_ENDPOINT_URL": moto_s3_endpoint,
        "SPLIT_VIDEO_S3_PREFIX": world.prefix.rstrip("/"),
        "SPLIT_VIDEO_S3_ACCESS_KEY_ID": os.environ.get("SPLIT_VIDEO_TEST_S3_ACCESS_KEY", "accessKey1"),
        "SPLIT_VIDEO_S3_SECRET_ACCESS_KEY": os.environ.get("SPLIT_VIDEO_TEST_S3_SECRET_KEY", "verySecretKey1"),
    }.items():
        monkeypatch.setenv(name, value)

    def run(*args, ok=True):
        result = CliRunner().invoke(app, ["trash", *args])
        assert (result.exit_code == 0) == ok, result.output
        return json.loads(result.stdout)

    ann = world.account("ann")
    asset_id = world.upload(ann.id, "gig.mkv", clip_bytes)
    world.projects(ann.id).create_timeline("reel")
    project = run("delete-project", "reel", "--account", ann.id)
    asset = run("delete-asset", asset_id, "--account", ann.id)
    assert {i["id"] for i in run("list", "--account", ann.id)["items"]} == {project["id"], asset["id"]}
    assert run("restore", project["id"], "--account", ann.id)["restored"]["name"] == "reel"
    assert run("purge", asset["id"], "--account", ann.id)["purged"] is True
    assert run("restore", "t_nope", "--account", ann.id, ok=False)["code"] == "trash.not_found"
    assert run("list", "--account", ann.id)["items"] == []
