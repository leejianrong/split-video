import os
import subprocess

import pytest


@pytest.fixture(autouse=True)
def _no_ambient_api_token(monkeypatch):
    """A SPLIT_VIDEO_TOKEN in the developer's shell must not switch the suite out of local mode."""
    monkeypatch.delenv("SPLIT_VIDEO_TOKEN", raising=False)


# The tests build their fixture media with plain `subprocess.run(["ffmpeg", ...])` in dozens of places. Rather than
# edit each one, every such call gets a timeout and a closed stdin unless the test says otherwise, so a stuck ffmpeg
# fails that test in two minutes instead of blocking forever.
SUBPROCESS_TIMEOUT_SECONDS = 120


@pytest.fixture(autouse=True)
def _bounded_subprocess_run(monkeypatch):
    real_run = subprocess.run

    def run(*args, **kwargs):
        kwargs.setdefault("timeout", SUBPROCESS_TIMEOUT_SECONDS)
        if "input" not in kwargs and "stdin" not in kwargs:
            kwargs["stdin"] = subprocess.DEVNULL
        return real_run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)


# `make test-quick` (SPL-193) runs `-m "not slow"`: the edit-loop tier. These unit files each take 10 s or more (real
# ffmpeg renders, three-hour fixtures); CI and a plain `pytest` still run them.
SLOW_UNIT_FILES = {
    "test_golden_frames.py",
    "test_tool_response_caps.py",
    "test_search.py",
    "test_proxy.py",
    "test_frames.py",
    "test_media_report.py",
    "test_ocr_real.py",
    "test_revisions.py",
    "test_transcribe.py",
    "test_preview.py",
    "test_transcript_search.py",
    "test_contact_sheet.py",
    "test_render_watchdog.py",
    "test_thumbnails.py",
}


def pytest_collection_modifyitems(items):
    for item in items:
        if item.path.name in SLOW_UNIT_FILES and item.path.parent.name == "unit":
            item.add_marker(pytest.mark.slow)


# --- hosted backends (docs/hosted/storage-backends.md) ---------------------------------------------------------------
# The hosted contract tests run the same suite against local, in-memory and S3 stores. S3 is either moto's in-process
# server ("s3-moto": a fake, always available once the dev group is synced) or a real S3 server named by
# SPLIT_VIDEO_TEST_S3_ENDPOINT_URL ("s3-real": the CI `hosted-contract` job, skipped here with a reason otherwise).
# The key pair below is the throwaway default of the CI S3 server container and the dummy moto accepts; it is not a secret.


def s3_test_endpoint() -> str | None:
    return os.environ.get("SPLIT_VIDEO_TEST_S3_ENDPOINT_URL") or None


def _s3_client(endpoint: str):
    boto3 = pytest.importorskip("boto3", reason="the hosted extra (boto3) is not installed")
    from botocore.config import Config

    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name="us-east-1",
        aws_access_key_id=os.environ.get("SPLIT_VIDEO_TEST_S3_ACCESS_KEY", "accessKey1"),
        aws_secret_access_key=os.environ.get("SPLIT_VIDEO_TEST_S3_SECRET_KEY", "verySecretKey1"),
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            connect_timeout=5,
            read_timeout=30,
            request_checksum_calculation="when_required",  # see S3Config.client
            response_checksum_validation="when_required",
        ),
    )


@pytest.fixture(scope="session")
def moto_s3_endpoint():
    pytest.importorskip("boto3", reason="the hosted extra (boto3) is not installed")
    server_module = pytest.importorskip("moto.server", reason="moto is not installed (dev group)")
    server = server_module.ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
    server.start()
    host, port = server.get_host_and_port()
    try:
        yield f"http://{host}:{port}"
    finally:
        server.stop()


@pytest.fixture
def s3_area(moto_s3_endpoint):
    """`s3_area("s3-moto" | "s3-real")` is (client, bucket, prefix) of a private area in a fake or real S3; every
    area handed out is emptied afterwards."""
    import uuid

    areas = []

    def make(kind: str):
        if kind == "s3-real":
            endpoint = s3_test_endpoint()
            if endpoint is None:
                pytest.skip(
                    "SPLIT_VIDEO_TEST_S3_ENDPOINT_URL is not set (no real S3 server; runs in the CI hosted-contract job)"
                )
        else:
            endpoint = moto_s3_endpoint
        from botocore.exceptions import BotoCoreError, ClientError

        client = _s3_client(endpoint)
        bucket = "split-video-test"
        try:
            client.head_bucket(Bucket=bucket)
        except (ClientError, BotoCoreError):
            try:
                client.create_bucket(Bucket=bucket)
            except (ClientError, BotoCoreError):
                if kind == "s3-real":
                    pytest.skip(f"the S3 service at {endpoint} is not reachable")
                raise
        area = (client, bucket, f"t-{uuid.uuid4().hex}/")
        areas.append(area)
        return area

    yield make
    for client, bucket, prefix in areas:
        for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
            for obj in page.get("Contents", []):  # one by one: some S3 servers reject the bulk call's Content-MD5
                client.delete_object(Bucket=bucket, Key=obj["Key"])


# The ProjectStore contract runs against "postgres" too: a real database named by SPLIT_VIDEO_TEST_DATABASE_URL (the CI
# `hosted-contract` job's service container; a developer can point it at any scratch database). There is no fake of
# Postgres: without the variable those tests skip with that reason. Each test gets its own tenant, so tests share a
# database but never a row, and its rows are deleted afterwards.


@pytest.fixture
def exclusive_workers(pg_pool):
    """Tests that start a worker on a kind the others use too (render, proxy, transcription, library_scan) take turns,
    across xdist processes: a worker claims any tenant's job of its kinds, so two such tests at once would run each
    other's jobs with the wrong stores. A session advisory lock of the database, held for the whole test."""
    conn = pg_pool.getconn()
    try:
        conn.execute("SELECT pg_advisory_lock(7218225)")
        yield
        conn.execute("SELECT pg_advisory_unlock(7218225)")
        conn.commit()
    finally:
        pg_pool.putconn(conn)


@pytest.fixture(scope="session")
def pg_pool():
    url = os.environ.get("SPLIT_VIDEO_TEST_DATABASE_URL")
    if not url:
        pytest.skip("SPLIT_VIDEO_TEST_DATABASE_URL is not set (no Postgres; runs in the CI hosted-contract job)")
    pytest.importorskip("psycopg_pool", reason="the hosted extra (psycopg) is not installed")
    from split_video import postgres_store

    pool = postgres_store.make_pool(url, max_size=12)
    postgres_store.migrate(pool)
    yield pool
    pool.close()


@pytest.fixture
def make_project_store(request, tmp_path):
    """`make_project_store("memory" | "local" | "postgres")` builds a fresh, empty ProjectStore of that kind."""
    import uuid

    from split_video.local_store import LocalProjectStore
    from split_video.store import InMemoryProjectStore

    cleanups = []

    def make(kind: str):
        if kind == "memory":
            return InMemoryProjectStore()
        if kind == "local":
            return LocalProjectStore(tmp_path)
        from split_video.postgres_store import PostgresProjectStore

        pool = request.getfixturevalue("pg_pool")
        tenant = f"test-{uuid.uuid4().hex}"
        cleanups.append((pool, tenant))
        return PostgresProjectStore(pool, tenant)

    yield make
    for pool, tenant in cleanups:
        with pool.connection() as conn:
            conn.execute("DELETE FROM sv_projects WHERE tenant = %s", (tenant,))


@pytest.fixture(params=["memory", "postgres"])
def identity_store(request):
    """An `IdentityStore` (memory, and Postgres when SPLIT_VIDEO_TEST_DATABASE_URL is set) and the unique issuer to give
    its test's accounts; the Postgres rows of that issuer are deleted afterwards (sessions go with their account)."""
    import uuid

    issuer = f"https://test-{uuid.uuid4().hex}.example"
    if request.param == "memory":
        from split_video.accounts import InMemoryIdentityStore

        yield InMemoryIdentityStore(), issuer
        return
    pool = request.getfixturevalue("pg_pool")
    from split_video.postgres_identity import PostgresIdentityStore

    yield PostgresIdentityStore(pool), issuer
    with pool.connection() as conn:
        conn.execute("DELETE FROM sv_accounts WHERE issuer = %s", (issuer,))


@pytest.fixture(params=["memory", "postgres"])
def gate_stores(request):
    """`(InviteStore, AuditLog, marker)` in memory and, when SPLIT_VIDEO_TEST_DATABASE_URL is set, on Postgres. Use
    `marker` as the creator/actor of everything a test makes: that test's invites are deleted afterwards (the audit log
    is append-only, so its rows stay; they carry the unique marker)."""
    import uuid

    marker = f"test-{uuid.uuid4().hex}"
    if request.param == "memory":
        from split_video.audit import InMemoryAuditLog
        from split_video.invites import InMemoryInviteStore

        yield InMemoryInviteStore(), InMemoryAuditLog(), marker
        return
    pool = request.getfixturevalue("pg_pool")
    from split_video.postgres_invites import PostgresAuditLog, PostgresInviteStore

    yield PostgresInviteStore(pool), PostgresAuditLog(pool), marker
    with pool.connection() as conn:
        conn.execute("DELETE FROM sv_invites WHERE created_by = %s", (marker,))
