"""`split-video --server URL ...` end to end (SPL-225): the real hosted app (Postgres, moto S3, the fake identity provider)
on a random port in the background, a real render worker thread, real ffmpeg on a tiny clip, and the command line driven
in process. Login by the device flow, upload, edit, render, download and usage, all through the CLI. Needs
SPLIT_VIDEO_TEST_DATABASE_URL (skipped without it)."""

import asyncio
import hashlib
import json
import os
import socket
import stat
import subprocess
import threading
import time
import uuid
import webbrowser

import pytest
from conftest import HOSTED_ORIGIN
from fake_oidc import sign_in
from fastapi.testclient import TestClient
from typer.testing import CliRunner

pytest.importorskip("psycopg_pool", reason="the hosted extra (psycopg) is not installed")

from split_video import login_cli
from split_video.cli import app
from split_video.editor.serve import make_server

API = "/api/v1"
runner = CliRunner()
pytestmark = [pytest.mark.timeout(240), pytest.mark.xdist_group("remote-cli")]


@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    path = tmp_path_factory.mktemp("clip") / "gig.mp4"
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=10:duration=2"]
    cmd += ["-f", "lavfi", "-i", "sine=duration=2", "-shortest", "-pix_fmt", "yuv420p", str(path)]
    try:
        subprocess.run(cmd, check=True, timeout=60, capture_output=True)
    except (FileNotFoundError, subprocess.CalledProcessError) as exc:
        pytest.skip(f"ffmpeg could not make a test clip: {exc}")
    return path


@pytest.fixture
def server(pg_pool, s3_area, idp, monkeypatch, tmp_path, exclusive_workers):
    """(base URL, a browser client signed in as ann): the hosted app on a random port, with a render worker."""
    from split_video import worker_cli
    from split_video.hosted_app import create_hosted_app
    from split_video.job_worker import JobWorker, WorkerConfig
    from split_video.postgres_jobs import JobClaims

    client, bucket, prefix = s3_area("s3-moto")
    creds = client._request_signer._credentials.get_frozen_credentials()
    env = {
        "SPLIT_VIDEO_DATABASE_URL": os.environ["SPLIT_VIDEO_TEST_DATABASE_URL"],
        "SPLIT_VIDEO_LIMIT_PUBLIC_RPM": "0",
        "SPLIT_VIDEO_S3_BUCKET": bucket,
        "SPLIT_VIDEO_S3_PREFIX": prefix,
        "SPLIT_VIDEO_S3_ENDPOINT_URL": client.meta.endpoint_url,
        "SPLIT_VIDEO_S3_ACCESS_KEY_ID": creds.access_key,
        "SPLIT_VIDEO_S3_SECRET_ACCESS_KEY": creds.secret_key,
        "SPLIT_VIDEO_OIDC_ISSUER": "https://idp.test",
        "SPLIT_VIDEO_OIDC_CLIENT_ID": "split-video-test",
        "SPLIT_VIDEO_OIDC_REDIRECT_URI": f"{HOSTED_ORIGIN}/api/v1/auth/callback",
        "SPLIT_VIDEO_SESSION_SECRET": "s" * 40,
        "SPLIT_VIDEO_SIGNUP": "open",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("SPLIT_VIDEO_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.delenv("SPLIT_VIDEO_SERVER", raising=False)
    monkeypatch.delenv("SPLIT_VIDEO_API_KEY", raising=False)
    hosted_app = create_hosted_app(env, oidc=idp.client())
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))  # port 0: the OS picks a free one
    port = sock.getsockname()[1]
    uvicorn_server = make_server(hosted_app, "127.0.0.1", port)
    thread = threading.Thread(
        target=lambda: asyncio.run(uvicorn_server.serve(sockets=[sock])), daemon=True, name="remote-cli-server"
    )
    thread.start()
    deadline = time.time() + 20
    while not uvicorn_server.started and time.time() < deadline:
        time.sleep(0.02)
    assert uvicorn_server.started, "the server did not start"

    stop = threading.Event()
    config = WorkerConfig(kinds=("render", "proxy", "library_scan"), heartbeat_interval=0.1, poll_interval=0.05)
    worker = threading.Thread(
        target=JobWorker(JobClaims(pg_pool, "remote-cli-w"), worker_cli.env_factory(pg_pool), config).run,
        args=(stop,),
        daemon=True,
    )
    worker.start()
    browser = TestClient(hosted_app, base_url=HOSTED_ORIGIN, follow_redirects=False)
    tag = uuid.uuid4().hex[:8]  # the cleanup deletes only this test's account: other files share the fake issuer
    sign_in(browser, idp, f"ann-{tag}")
    info = browser.get(f"{API}/auth/session").json()
    browser.headers.update({"X-CSRF-Token": info["csrf_token"]})
    yield f"http://127.0.0.1:{port}", browser
    stop.set()
    worker.join(15)
    uvicorn_server.should_exit = True
    thread.join(15)
    sock.close()
    with pg_pool.connection() as conn:
        tenants = [r[0] for r in conn.execute("SELECT id FROM sv_accounts WHERE subject = %s", (f"ann-{tag}",))]
        conn.execute("DELETE FROM sv_projects WHERE tenant = ANY(%s)", (tenants,))
        conn.execute("DELETE FROM sv_jobs WHERE tenant = ANY(%s)", (tenants,))
        conn.execute("DELETE FROM sv_accounts WHERE subject = %s", (f"ann-{tag}",))


def cli(base, *args, input=None, ok=True):
    result = runner.invoke(app, ["--server", base, *args], input=input)
    if ok:
        assert result.exit_code == 0, f"{args}: {result.stderr}\n{result.stdout}"
    return result


def js(result):
    return json.loads(result.stdout)


def log_in(base, browser, monkeypatch, scope="read write render"):
    """`split-video login`: approve the code in the browser while the command polls."""
    seen = {}
    monkeypatch.setattr(webbrowser, "open", lambda url: seen.update(url=url))
    done = {}

    def run():
        done["result"] = runner.invoke(app, ["login", "--server", base, "--scope", scope])

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    deadline = time.time() + 20
    while "url" not in seen and time.time() < deadline:
        time.sleep(0.05)
    code = seen["url"].rsplit("user_code=", 1)[1]
    assert browser.post(f"{API}/auth/device/approve", json={"user_code": code}).json()["approved"] is True
    thread.join(60)  # the CLI waits one polling interval (5 s) before it asks
    assert not thread.is_alive()
    return done["result"]


def test_login_upload_edit_render_download_and_usage_through_the_cli(server, clip, tmp_path, monkeypatch):
    base, browser = server
    # Without a key: the stable code and the re-login hint, exit 1.
    nobody = cli(base, "--json-errors", "whoami", ok=False)
    assert nobody.exit_code == 1 and json.loads(nobody.stdout)["code"] == "remote.not_signed_in"
    assert "split-video login" in nobody.stderr

    # login: the device flow; the key is stored 0600 and never printed.
    login = log_in(base, browser, monkeypatch)
    assert login.exit_code == 0, login.stderr
    creds = login_cli.credentials_path()
    assert stat.S_IMODE(creds.stat().st_mode) == 0o600
    secret = json.loads(creds.read_text())["servers"][base]["token"]
    assert secret.startswith("svk_") and secret not in login.stdout + login.stderr
    me = js(cli(base, "whoami"))
    assert me["kind"] == "user" and me["auth_required"] is True

    # upload: resumable, straight to storage; progress on stderr, one JSON on stdout.
    up = cli(base, "upload", "put", str(clip))
    uploaded = js(up)
    assert uploaded["status"] == "complete" and uploaded["media_id"] == "gig.mp4"
    assert "uploaded part 1" in up.stderr and secret not in up.stdout + up.stderr
    assert js(cli(base, "upload", "put", str(clip)))["deduplicated"] is True  # the same bytes again store nothing
    scan = js(cli(base, "library", "scan", "--wait"))
    assert scan["state"] == "done" and scan["result"]["added"][0]["path"] == "gig.mp4"
    [asset] = js(cli(base, "library", "list"))["assets"]

    # edit: a batch against a revision; a stale revision is a conflict (exit 3, the server's code).
    created = js(cli(base, "compose", "new", "reel"))
    ops = json.dumps(
        {"schema_version": 1, "project": "reel", "ops": [{"op": "add_clip", "id": "c1", "asset": asset["id"]}]}
    )
    applied = js(cli(base, "apply-ops", ops, "--base-revision", str(created["revision"])))
    assert applied["revision"] > created["revision"]
    stale = cli(base, "--json-errors", "apply-ops", ops, "--base-revision", str(created["revision"]), ok=False)
    assert stale.exit_code == 3 and json.loads(stale.stdout)["code"] == "revision.conflict"
    shown = js(cli(base, "compose", "show", "reel"))
    assert shown["revision"] == applied["revision"] and shown["name"] == "reel"
    assert "reel" in [p["name"] if isinstance(p, dict) else p for p in js(cli(base, "compose", "list"))["projects"]]

    # render on the worker, wait, download the file.
    rendered = js(cli(base, "compose", "render", "reel", "--output", "reel.mp4", "--wait"))
    assert rendered["state"] == "done" and rendered["result"]["output"] == "reel.mp4"
    out = tmp_path / "got.mp4"
    got = js(cli(base, "download", "reel.mp4", "-o", str(out)))
    assert (
        got["path"] == str(out) and got["size"] == out.stat().st_size > 0 and not (tmp_path / "got.mp4.part").exists()
    )
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(out)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert float(probe.stdout) == pytest.approx(2.0, abs=0.3)
    link = js(cli(base, "download-url", "reel.mp4", "--filename", "mine.mp4"))
    assert link["filename"] == "mine.mp4" and link["url"].startswith("http")

    # usage: counted per key; the same JSON as the HTTP route and the MCP tool.
    usage = js(cli(base, "usage", "--days", "1"))
    assert usage["totals"]["bytes_uploaded"] == clip.stat().st_size and usage["totals"]["requests"] > 5
    assert usage["totals"]["render_seconds"] > 0
    over_http = TestClient(browser.app, base_url=HOSTED_ORIGIN).get(
        f"{API}/usage?days=1", headers={"Authorization": f"Bearer {secret}"}
    )
    assert set(over_http.json()) == set(usage) and over_http.json()["keys"][0]["scopes"] == usage["keys"][0]["scopes"]
    assert set(js(cli(base, "queue-depth"))["kinds"][0]) == {
        "kind",
        "pool",
        "queued",
        "running",
        "oldest_queued_age_seconds",
        "queue_limit",
    }

    # jobs: status, cancel, wait share the HTTP shapes.
    job_id = rendered["id"]
    assert js(cli(base, "job", "status", job_id))["id"] == job_id
    assert js(cli(base, "job", "wait", job_id))["state"] == "done"
    nope = cli(base, "--json-errors", "job", "status", "nope", ok=False)
    assert json.loads(nope.stdout)["code"] == "job.unknown"

    # a command that only makes sense on local files says so.
    local = cli(base, "--json-errors", "split", str(clip), ok=False)
    assert local.exit_code == 1 and json.loads(local.stdout)["code"] == "remote.local_only"

    # logout revokes the key on the server: the next call is a 401.
    assert js(cli(base, "logout"))["revoked_on_server"] is True
    after = cli(base, "--json-errors", "whoami", ok=False)
    assert json.loads(after.stdout)["code"] == "remote.not_signed_in"


def test_a_read_only_key_gets_the_scope_error_and_the_environment_key_works(server, monkeypatch):
    base, browser = server
    assert log_in(base, browser, monkeypatch, scope="read").exit_code == 0
    refused = cli(base, "--json-errors", "compose", "new", "x", ok=False)
    body = json.loads(refused.stdout)
    assert refused.exit_code == 1 and body["code"] == "auth.insufficient_scope" and "--scope" in body["fix"]
    assert js(cli(base, "usage"))["days"] == 30  # reading is allowed
    # SPLIT_VIDEO_API_KEY wins over the stored key (an agent in CI has no config directory).
    monkeypatch.setenv("SPLIT_VIDEO_API_KEY", "svk_not-a-real-key")
    bad = cli(base, "--json-errors", "whoami", ok=False)
    assert json.loads(bad.stdout)["code"] == "remote.not_signed_in"
    assert hashlib.sha256(b"x").hexdigest()  # (the key is never echoed; checked below)
    assert "svk_not-a-real-key" not in bad.stdout + bad.stderr
