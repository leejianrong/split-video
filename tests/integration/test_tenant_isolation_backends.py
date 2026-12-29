"""Isolation on the real backends: S3 prefixes (moto, or a real S3 in CI), Postgres rows and jobs, and the assembled hosted app.

The route matrix (`test_tenant_isolation.py`) proves every route refuses another user's ids on in-memory stores. This file
proves the same boundaries hold where they are physical: an object key under another prefix, a row of another tenant, and
a job filed under its owner. Postgres needs SPLIT_VIDEO_TEST_DATABASE_URL (skipped without it).
"""

import hashlib
import subprocess
import uuid

import httpx
import pytest
from conftest import HOSTED_ORIGIN, hosted_defaults
from fake_oidc import sign_in
from fastapi.testclient import TestClient

from split_video.editor.app import create_app
from split_video.job_specs import SpecWork
from split_video.s3_media_store import S3MediaStore, tenant_prefix
from split_video.store import InMemoryProjectStore
from split_video.store_provider import TenantStoreProvider

API = "/api/v1"


@pytest.fixture(scope="module")
def clip_bytes(tmp_path_factory):
    path = tmp_path_factory.mktemp("clip") / "gig.mp4"
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=10:duration=1"]
    cmd += ["-f", "lavfi", "-i", "sine=duration=1", "-shortest", "-pix_fmt", "yuv420p", str(path)]
    try:
        subprocess.run(cmd, check=True, timeout=60, capture_output=True)
    except (FileNotFoundError, subprocess.CalledProcessError) as exc:
        pytest.skip(f"ffmpeg could not make a test clip: {exc}")
    return path.read_bytes()


@pytest.fixture
def s3_world(tmp_path, s3_area, hosted, idp):
    client, bucket, base = s3_area("s3-moto")
    provider = TenantStoreProvider(
        lambda tenant: InMemoryProjectStore(),
        lambda tenant: S3MediaStore(client, bucket, tenant_prefix(base, tenant)),
    )
    app = create_app(tmp_path, hosted_defaults(), provider=provider, identity=hosted)

    def browser(who):
        http = TestClient(app, base_url=HOSTED_ORIGIN, follow_redirects=False)
        sign_in(http, idp, who)
        info = http.get(f"{API}/auth/session").json()
        http.headers.update({"X-CSRF-Token": info["csrf_token"]})
        http.account_id = info["account"]["id"]
        return http

    return browser("ann"), browser("bob"), (client, bucket, base)


def upload(http, data, name="gig.mp4"):
    start = http.post(
        f"{API}/uploads", json={"name": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    )
    assert start.status_code == 201, start.text
    state = start.json()
    if state["status"] == "complete":
        return state
    parts = http.post(f"{API}/uploads/{state['upload_id']}/parts", json={"part_numbers": [1]}).json()["parts"]
    put = httpx.put(parts[0]["url"], content=data, headers=parts[0]["headers"], timeout=60)
    assert put.status_code == 200
    done = http.post(f"{API}/uploads/{state['upload_id']}/complete")
    assert done.status_code == 200, done.text
    return done.json()


def test_another_users_upload_is_unknown_on_every_upload_route(s3_world, clip_bytes):
    ann, bob, _ = s3_world
    start = ann.post(
        f"{API}/uploads",
        json={"name": "gig.mp4", "size": len(clip_bytes), "sha256": hashlib.sha256(clip_bytes).hexdigest()},
    )
    upload_id = start.json()["upload_id"]
    assert ann.get(f"{API}/uploads/{upload_id}").status_code == 200
    for method, url, body in (
        ("GET", f"{API}/uploads/{upload_id}", None),
        ("POST", f"{API}/uploads/{upload_id}/parts", {"part_numbers": [1]}),
        ("POST", f"{API}/uploads/{upload_id}/complete", None),
        ("DELETE", f"{API}/uploads/{upload_id}", None),
    ):
        response = bob.request(method, url, json=body)
        assert response.status_code == 404 and response.json()["code"] == "upload.not_found", (method, url)
    assert ann.get(f"{API}/uploads/{upload_id}").json()["status"] == "uploading"  # Bob's DELETE did nothing


def test_a_stored_file_is_invisible_to_others_and_never_deduplicates_across_users(s3_world, clip_bytes):
    ann, bob, (client, bucket, base) = s3_world
    mine = upload(ann, clip_bytes)
    assert mine["status"] == "complete" and ann.get(f"{API}/browse").json()["entries"][0]["name"] == "gig.mp4"
    keys = [o["Key"] for o in client.list_objects_v2(Bucket=bucket, Prefix=base).get("Contents", [])]
    assert keys and all(k.startswith(f"{base}{ann.account_id}/") for k in keys), keys
    assert bob.get(f"{API}/browse").json()["entries"] == []
    assert bob.get(f"{API}/media/file", params={"path": "gig.mp4"}).status_code == 404
    assert bob.post(f"{API}/assets/register", json={"path": "gig.mp4"}).status_code == 404
    # The same bytes from Bob are NOT "already stored": dedup must not tell him, or give him, Ann's file.
    again = bob.post(
        f"{API}/uploads",
        json={"name": "gig.mp4", "size": len(clip_bytes), "sha256": hashlib.sha256(clip_bytes).hexdigest()},
    ).json()
    assert again["status"] == "uploading" and again["deduplicated"] is False


# --- Postgres -----------------------------------------------------------------------------------------------------


def test_the_job_queue_files_jobs_under_their_owner_and_workers_see_only_the_tenant(pg_pool):
    from split_video.postgres_jobs import PostgresJobQueue

    a, b = f"test-{uuid.uuid4().hex}", f"test-{uuid.uuid4().hex}"
    api = PostgresJobQueue(pg_pool, None)  # the API process: every tenant, filed by owner
    work = SpecWork("noop", {}, lambda ctx: None)
    try:
        job_a = api.submit("render", work, owner=a)
        job_b = api.submit("render", work, owner=b)
        with pytest.raises(Exception, match="owner"):
            api.submit("render", work)
        assert {api.status(job_a).owner, api.status(job_b).owner} == {a, b}
        mine, theirs = PostgresJobQueue(pg_pool, a), PostgresJobQueue(pg_pool, b)
        assert [j.id for j in mine.list()] == [job_a] and [j.id for j in theirs.list()] == [job_b]
        from split_video.jobs import UnknownJobError

        with pytest.raises(UnknownJobError):
            mine.status(job_b)
        with pytest.raises(UnknownJobError):
            mine.cancel(job_b)
        assert theirs.status(job_b).state == "queued"
        with pg_pool.connection() as conn:
            assert sorted(
                r[0] for r in conn.execute("SELECT tenant FROM sv_jobs WHERE id = ANY(%s)", ([job_a, job_b],))
            ) == sorted([a, b])
    finally:
        with pg_pool.connection() as conn:
            conn.execute("DELETE FROM sv_jobs WHERE tenant = ANY(%s)", ([a, b],))


def test_the_assembled_hosted_app_keeps_two_users_apart(pg_pool, s3_area, idp, monkeypatch, tmp_path):
    """`create_hosted_app` over real Postgres and S3: sign-in, projects in Postgres, objects under a prefix."""
    from split_video.hosted_app import create_hosted_app

    client, bucket, base = s3_area("s3-moto")
    creds = client._request_signer._credentials.get_frozen_credentials()
    import os

    env = {
        "SPLIT_VIDEO_DATABASE_URL": os.environ["SPLIT_VIDEO_TEST_DATABASE_URL"],
        "SPLIT_VIDEO_S3_BUCKET": bucket,
        "SPLIT_VIDEO_S3_PREFIX": base,
        "SPLIT_VIDEO_S3_ENDPOINT_URL": client.meta.endpoint_url,
        "SPLIT_VIDEO_S3_ACCESS_KEY_ID": creds.access_key,
        "SPLIT_VIDEO_S3_SECRET_ACCESS_KEY": creds.secret_key,
        "SPLIT_VIDEO_OIDC_ISSUER": "https://idp.test",
        "SPLIT_VIDEO_OIDC_CLIENT_ID": "split-video-test",
        "SPLIT_VIDEO_OIDC_REDIRECT_URI": f"{HOSTED_ORIGIN}/api/v1/auth/callback",
        "SPLIT_VIDEO_SESSION_SECRET": "s" * 40,
        "SPLIT_VIDEO_SIGNUP": "open",
    }
    app = create_hosted_app(env, oidc=idp.client())
    people = {}
    try:
        for who in (f"ann-{uuid.uuid4().hex[:8]}", f"bob-{uuid.uuid4().hex[:8]}"):
            http = TestClient(app, base_url=HOSTED_ORIGIN, follow_redirects=False)
            assert sign_in(http, idp, who).status_code == 302
            info = http.get(f"{API}/auth/session").json()
            http.headers.update({"X-CSRF-Token": info["csrf_token"]})
            people[who.split("-")[0]] = http
        ann, bob = people["ann"], people["bob"]
        assert ann.get(f"{API}/whoami").json()["id"] != bob.get(f"{API}/whoami").json()["id"]
        created = ann.post(f"{API}/compose/projects", json={"name": "reel"})
        assert created.status_code in (200, 201), created.text
        assert ann.get(f"{API}/compose/projects").json()["projects"] == ["reel"]
        assert bob.get(f"{API}/compose/projects").json()["projects"] == []
        assert bob.get(f"{API}/compose/projects/reel").status_code == 404
        key = ann.post(f"{API}/auth/keys", json={"name": "k", "scopes": ["read"]}).json()
        assert bob.delete(f"{API}/auth/keys/{key['id']}").status_code == 404
        assert ann.get(f"{API}/jobs").json() == {"jobs": []}
    finally:
        with pg_pool.connection() as conn:
            tenants = [r[0] for r in conn.execute("SELECT id FROM sv_accounts WHERE issuer = 'https://idp.test'")]
            conn.execute("DELETE FROM sv_projects WHERE tenant = ANY(%s)", (tenants,))
            conn.execute("DELETE FROM sv_accounts WHERE issuer = 'https://idp.test'")
