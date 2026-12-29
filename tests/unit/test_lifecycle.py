"""Purge, takedown, retention sweep and export (SPL-215, SPL-242) on test data only: moto S3 (or the CI S3 server) and a
scratch Postgres (SPLIT_VIDEO_TEST_DATABASE_URL). Each test has its own accounts and prefixes."""

import hashlib
import json
import os
import subprocess
import time
import uuid

import httpx
import pytest

from split_video import resumable_upload as ru
from split_video.accounts import Account
from split_video.admin import AdminError, AdminService
from split_video.audit import InMemoryAuditLog
from split_video.identity_service import IdentityService
from split_video.invites import InMemoryInviteStore
from split_video.lifecycle import Lifecycle, export_manifest
from split_video.media_import import ImportError_
from split_video.store import SavedSegment
from split_video.upload_guard import UploadGuard

pytestmark = pytest.mark.usefixtures("pg_pool")
DAY = 86400


def clip(tmp_path_factory, source):
    path = tmp_path_factory.mktemp("clip") / "c.mkv"
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", f"{source}=size=160x120:rate=5:duration=1"]
    cmd += ["-c:v", "mpeg4", "-q:v", "5", str(path)]  # a codec the upload gate accepts
    try:
        subprocess.run(cmd, check=True, timeout=60, capture_output=True)
    except (FileNotFoundError, subprocess.CalledProcessError) as exc:
        pytest.skip(f"ffmpeg could not make a test clip: {exc}")
    return path.read_bytes()


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    return clip(tmp_path_factory, "testsrc"), clip(tmp_path_factory, "testsrc2")


def sha(data):
    return hashlib.sha256(data).hexdigest()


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
        self.blocklist = PostgresBlocklist(pg_pool)
        self.tenants: list[str] = []
        self._media = {}
        self._projects = {}
        self.S3, self.Projects = S3MediaStore, PostgresProjectStore
        self.life = Lifecycle(
            self.identity, PostgresTenantData(pg_pool), self.media, self.blocklist, clock=lambda: self.now
        )

    def account(self, name):
        made = self.identity.create_account(
            Account(uuid.uuid4().hex, self.issuer, name, f"{name}@example.test", name, 1.0)
        )
        self.tenants.append(made.id)
        return made

    def media(self, tenant):
        if tenant not in self._media:
            self._media[tenant] = self.S3(self.client, self.bucket, f"{self.prefix}{tenant}/")
            self._media[tenant].upload_guard = UploadGuard(blocklist=self.blocklist)
        return self._media[tenant]

    def projects(self, tenant):
        if tenant not in self._projects:
            self._projects[tenant] = self.Projects(self.pool, tenant)
        return self._projects[tenant]

    def upload(self, tenant, name, data):
        media = self.media(tenant)
        state = ru.start(media, name, len(data), sha(data))
        for part in ru.part_urls(media, state["upload_id"], [1])["parts"]:
            assert httpx.request(part["method"], part["url"], content=data, headers=part["headers"]).status_code == 200
        return ru.complete(media, state["upload_id"])

    def listing(self, tenant):
        return sorted(o.media_id for o in self.media(tenant).iter_objects())

    def admin(self):
        service = IdentityService(self.identity)
        return AdminService(service, InMemoryInviteStore(), InMemoryAuditLog(), "tester", lambda: self.now, self.life)


@pytest.fixture
def world(pg_pool, s3_area, clips):
    hashes = [sha(c) for c in clips]  # the blocklist is global, so each test starts and ends without these
    with pg_pool.connection() as conn:
        conn.execute("DELETE FROM sv_blocked_hashes WHERE sha256 = ANY(%s)", (hashes,))
    w = World(pg_pool, s3_area)
    yield w
    with pg_pool.connection() as conn:
        conn.execute("DELETE FROM sv_accounts WHERE issuer = %s", (w.issuer,))
        conn.execute("DELETE FROM sv_projects WHERE tenant = ANY(%s)", (w.tenants,))
        conn.execute("DELETE FROM sv_jobs WHERE tenant = ANY(%s)", (w.tenants,))
        conn.execute("DELETE FROM sv_blocked_hashes WHERE sha256 = ANY(%s)", (hashes,))


def fill(world, account, clips):
    world.upload(account.id, "gig.mkv", clips[0])
    world.projects(account.id).save_split("gig.mkv", [SavedSegment(0.0, 1.0)])
    media = world.media(account.id)
    media.write_bytes(media.derived_id("gig.mkv", "proxy.mp4"), b"p" * 10)


def add_job(pool, tenant, out_id, finished_at, state="done", kind="render"):
    from psycopg.types.json import Jsonb

    with pool.connection() as conn:
        conn.execute(
            "INSERT INTO sv_jobs (id, tenant, kind, handler, payload, state, created_at, finished_at, updated_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                uuid.uuid4().hex,
                tenant,
                kind,
                kind,
                Jsonb({"out_id": out_id}),
                state,
                finished_at,
                finished_at,
                finished_at,
            ),
        )


# --- purge ----------------------------------------------------------------------------------------------------


def test_purge_is_a_dry_run_until_confirmed_with_the_account_id(world, clips):
    ann, bob = world.account("ann"), world.account("bob")
    for who in (ann, bob):
        fill(world, who, clips)
    admin = world.admin()
    before = world.listing(ann.id)
    plan = admin.purge_user(ann.id)
    assert plan["dry_run"] is True and plan["objects"] == len(before) and plan["db_projects"] == 1
    assert (
        plan["bytes"] > len(clips[0])
        and world.listing(ann.id) == before
        and world.projects(ann.id).load_split("gig.mkv")
    )
    with pytest.raises(AdminError) as wrong:
        admin.purge_user(ann.id, confirm=bob.id)
    assert wrong.value.error_code == "admin.confirm_mismatch" and world.listing(ann.id) == before

    done = admin.purge_user(ann.id, confirm=ann.id)
    assert done["dry_run"] is False and done["objects_deleted"] == len(before) and done["db_projects_deleted"] == 1
    assert world.listing(ann.id) == [] and world.projects(ann.id).load_split("gig.mkv") is None
    assert world.identity.get_account(ann.id) is None
    assert world.listing(bob.id) and world.projects(bob.id).load_split("gig.mkv")  # nobody else is touched
    assert world.identity.get_account(bob.id) is not None
    entry = admin.audit_log(target=ann.id)[0]
    assert (
        entry["action"] == "user.purge"
        and entry["actor"] == "tester"
        and entry["details"]["objects_deleted"] == len(before)
    )
    with pytest.raises(AdminError) as unknown:
        admin.purge_user("nobody")
    assert unknown.value.error_code == "admin.user_not_found"


def test_a_store_without_a_prefix_will_not_delete_a_bucket(world):
    from split_video.s3_media_store import S3MediaStore

    with pytest.raises(ValueError, match="whole bucket"):
        S3MediaStore(world.client, world.bucket, "").delete_all()


# --- takedown -------------------------------------------------------------------------------------------------


def test_takedown_blocks_the_hash_and_removes_the_media_for_every_user(world, clips):
    ann, bob, cat = world.account("ann"), world.account("bob"), world.account("cat")
    for who in (ann, bob):
        fill(world, who, clips)
    world.upload(cat.id, "other.mkv", clips[1])
    admin = world.admin()
    target = sha(clips[0])
    plan = admin.takedown(target)
    assert (
        plan["dry_run"] is True and sorted(plan["accounts"]) == sorted([ann.id, bob.id]) and not plan["already_blocked"]
    )
    assert "gig.mkv" in world.listing(ann.id) and not world.blocklist.is_blocked(target)
    with pytest.raises(AdminError) as wrong:
        admin.takedown(target, confirm="0" * 64)
    assert wrong.value.error_code == "admin.confirm_mismatch"
    with pytest.raises(AdminError):
        admin.takedown("not-a-hash")

    done = admin.takedown(target, confirm=target, reason="test")
    assert done["blocked"] is True and sorted(done["accounts"]) == sorted([ann.id, bob.id])
    for who in (ann, bob):
        left = world.listing(who.id)
        assert not any("gig.mkv" in key for key in left), left  # the media, its derived proxy and its upload records
    assert "other.mkv" in world.listing(cat.id)
    assert world.blocklist.is_blocked(target)
    with pytest.raises(ImportError_) as again:
        ru.start(world.media(ann.id), "again.mkv", len(clips[0]), target)
    assert again.value.error_code == "upload.blocked"
    assert world.projects(ann.id).load_split("gig.mkv")  # a project document is the user's own words, not the media
    entry = admin.audit_log(target=target)[0]
    assert (
        entry["action"] == "media.takedown"
        and entry["details"]["accounts"] == 2
        and entry["details"]["reason"] == "test"
    )


def test_takedown_aborts_an_unfinished_upload_of_the_hash(world, clips):
    ann = world.account("ann")
    media = world.media(ann.id)
    started = ru.start(media, "half.mkv", len(clips[0]), sha(clips[0]))
    assert world.admin().takedown(sha(clips[0]), confirm=sha(clips[0]))["accounts"] == [ann.id]
    with pytest.raises(ImportError_) as gone:
        ru.status(media, started["upload_id"])
    assert gone.value.error_code == "upload.not_found"


# --- retention ------------------------------------------------------------------------------------------------


def test_the_sweep_is_a_dry_run_by_default_and_follows_the_30_day_rules(world, clips):
    ann = world.account("ann")
    fill(world, ann, clips)
    media = world.media(ann.id)
    world.upload(ann.id, "reel.mp4", clips[1])  # a render's output, as far as the job record is concerned
    add_job(world.pool, ann.id, "reel.mp4", world.now - 40 * DAY)
    add_job(world.pool, ann.id, "gig.mkv", world.now - 40 * DAY, state="error")  # not a finished render: kept
    admin = world.admin()

    first = admin.sweep()
    assert first["renders"]["count"] == 1 and first["derived"]["count"] == 0  # the proxy was written just now
    world.now += 31 * DAY  # a month later, nothing was touched since
    plan = admin.sweep()
    assert plan["dry_run"] is True and plan["renders"]["count"] == 1 and plan["derived"]["count"] == 1
    assert plan["renders"]["items"][0]["media_id"] == "reel.mp4" and plan["derived"]["bytes"] == 10
    assert "reel.mp4" in world.listing(ann.id)  # a dry run deletes nothing

    result = admin.sweep(execute=True)
    left = world.listing(ann.id)
    assert result["dry_run"] is False and "reel.mp4" not in left
    assert not any(".split-video-cache/" in key for key in left)
    assert "gig.mkv" in left  # originals stay while the account is active
    assert admin.sweep(execute=True)["renders"]["count"] == 0  # and it is repeatable
    assert admin.audit_log(target="all")[0]["action"] == "retention.sweep"
    assert media.exists("gig.mkv")


def test_a_closed_account_is_purged_30_days_after_closing_and_not_before(world, clips):
    ann, bob = world.account("ann"), world.account("bob")
    for who in (ann, bob):
        fill(world, who, clips)
    service = IdentityService(world.identity, clock=lambda: world.now)
    service.close_account(ann)
    admin = world.admin()
    world.now += 29 * DAY
    assert admin.sweep(execute=True)["closed_accounts"]["count"] == 0 and world.listing(ann.id)
    world.now += 2 * DAY
    plan = admin.sweep()
    assert plan["closed_accounts"]["accounts"] == [ann.id] and world.listing(ann.id)
    admin.sweep(execute=True)
    assert world.listing(ann.id) == [] and world.identity.get_account(ann.id) is None
    assert world.identity.get_account(bob.id) is not None and world.listing(bob.id)


def test_closing_refuses_every_credential_and_can_be_reopened(world, clips):
    ann = world.account("ann")
    service = IdentityService(world.identity, clock=lambda: world.now)
    _, secret = service.create_key(ann, "agent", ["read"])
    token, _ = service.start_session(ann)
    service.close_account(ann)
    from split_video.identity_service import AccountClosed

    assert service.principal_for_key(secret) is None and service.resolve_session(token) is None  # both ended
    assert service.store.list_keys(ann.id)[0].revoked_at is not None  # the key is gone for good
    from split_video.accounts import IdentityClaims

    with pytest.raises(AccountClosed):  # signing in again says why
        service.sign_in(IdentityClaims(world.issuer, "ann", "ann@example.test", True))
    world.admin().reopen(ann.id)
    assert service.account(ann.id) is not None  # usable again, with a new sign-in and new keys


# --- export ---------------------------------------------------------------------------------------------------


def test_the_export_has_the_sidecar_documents_and_working_links_and_no_derived_files(world, clips):
    ann = world.account("ann")
    fill(world, ann, clips)
    manifest = export_manifest(
        world.media(ann.id), ann.id, world.projects(ann.id).export_documents(), 600, now=world.now
    )
    assert manifest["account"] == ann.id and manifest["generated_at"] == world.now and manifest["expires_in"] == 600
    [project] = manifest["projects"]
    assert project["filename"] == "gig.mkv.split-video-project.json" and project["document"]["revision"] >= 1
    assert [m["media_id"] for m in manifest["media"]] == ["gig.mkv"]  # no proxy, no upload state
    [file] = manifest["media"]
    assert file["size"] == len(clips[0]) == manifest["media_bytes"]
    assert httpx.get(file["url"], timeout=30).content == clips[0]
    json.dumps(manifest)  # it is plain JSON
    with pytest.raises(ValueError):
        export_manifest(world.media(ann.id), ann.id, [], 0)


# --- the commands ---------------------------------------------------------------------------------------------


def test_the_commands_run_on_the_configured_object_store(world, clips, moto_s3_endpoint, monkeypatch):
    from typer.testing import CliRunner

    from split_video.cli import app

    ann = world.account("ann")
    fill(world, ann, clips)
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
        result = CliRunner().invoke(app, [*args])
        assert (result.exit_code == 0) == ok, result.output
        return json.loads(result.stdout)

    exported = run("account", "export", "--account", ann.id)
    assert [m["media_id"] for m in exported["media"]] == ["gig.mkv"] and exported["projects"][0]["document"]
    dry = run("admin", "purge", ann.id, "--actor", "t")
    assert dry["dry_run"] is True and world.listing(ann.id)
    assert (
        run("admin", "purge", ann.id, "--confirm", "wrong", "--actor", "t", ok=False)["code"]
        == "admin.confirm_mismatch"
    )
    swept = run("admin", "sweep", "--actor", "t")
    assert swept["dry_run"] is True
    assert run("admin", "purge", ann.id, "--confirm", ann.id, "--actor", "t")["dry_run"] is False
    assert world.listing(ann.id) == []
    hashed = run("admin", "takedown", sha(clips[0]), "--actor", "t")
    assert hashed["dry_run"] is True and hashed["accounts"] == []
