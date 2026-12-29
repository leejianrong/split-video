"""The remote client's failure handling (SPL-225) against a scripted fake server on a random port: 429 with Retry-After is
retried, 503 and 409 keep the server's catalogue payload, 401 and 403 get the re-login hints, an unreachable server and
the key never appearing in output."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from typer.testing import CliRunner

from split_video import remote_client
from split_video.cli import app
from split_video.remote_client import RemoteClient, RemoteError

SECRET = "svk_super-secret-value"


class Script:
    """Answers for the next requests, in order (status, headers, body); records what it was sent."""

    def __init__(self):
        self.answers: list[tuple[int, dict, object]] = []
        self.seen: list[tuple[str, str, str | None]] = []


@pytest.fixture
def fake():
    script = Script()

    class Handler(BaseHTTPRequestHandler):
        def _answer(self):
            script.seen.append((self.command, self.path, self.headers.get("Authorization")))
            status, headers, body = script.answers.pop(0)
            payload = json.dumps(body).encode()
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST = do_DELETE = _answer

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)  # port 0: a free one
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}", script
    server.shutdown()
    server.server_close()
    thread.join(10)


def test_a_429_waits_for_retry_after_and_tries_again(fake):
    base, script = fake
    script.answers = [
        (429, {"Retry-After": "2"}, {"code": "rate.limited", "message": "slow down", "fix": "wait"}),
        (429, {"Retry-After": "1"}, {"code": "rate.limited", "message": "slow down", "fix": "wait"}),
        (200, {}, {"ok": True}),
    ]
    slept = []
    client = RemoteClient(base, SECRET, sleep=slept.append)
    assert client.get("whoami") == {"ok": True}
    assert slept == [2.0, 1.0] and len(script.seen) == 3
    assert all(auth == f"Bearer {SECRET}" for _, _, auth in script.seen)


def test_a_429_that_never_clears_gives_the_servers_payload_with_retry_after(fake):
    base, script = fake
    body = {"code": "rate.limited", "message": "too many", "fix": "wait", "details": {"scope": "API key"}}
    script.answers = [(429, {"Retry-After": "3"}, body)] * (remote_client.MAX_RETRIES + 1)
    slept = []
    with pytest.raises(RemoteError) as raised:
        RemoteClient(base, SECRET, sleep=slept.append).get("whoami")
    assert raised.value.payload["code"] == "rate.limited" and raised.value.payload["details"]["retry_after"] == 3
    assert len(slept) == remote_client.MAX_RETRIES


def test_503_capacity_is_not_retried_and_keeps_the_catalogue_payload(fake):
    base, script = fake
    body = {"code": "capacity.full", "message": "full", "fix": "later", "details": {"used_percent": 91}}
    script.answers = [(503, {"Retry-After": "300"}, body)]
    slept = []
    with pytest.raises(RemoteError) as raised:
        RemoteClient(base, SECRET, sleep=slept.append).post("uploads", {"name": "x"})
    assert not slept and len(script.seen) == 1
    assert raised.value.payload["code"] == "capacity.full" and raised.value.payload["details"]["retry_after"] == 300
    assert raised.value.payload["details"]["used_percent"] == 91


def test_a_409_keeps_the_conflict_and_what_the_server_said_about_the_revision(fake):
    base, script = fake
    body = {"code": "revision.conflict", "message": "moved", "fix": "reload", "current_revision": 7, "detail": "x"}
    script.answers = [(409, {}, body)]
    with pytest.raises(RemoteError) as raised:
        RemoteClient(base, SECRET).post("compose/projects/a/ops", {})
    assert raised.value.payload["current_revision"] == 7 and "detail" not in raised.value.payload


def test_401_403_and_plain_errors_map_to_catalogue_codes(fake):
    base, script = fake
    script.answers = [
        (401, {}, {"detail": "no", "error": "unauthorized"}),
        (403, {}, {"detail": "This credential does not have the `write` scope.", "error": "insufficient_scope"}),
        (422, {}, {"detail": [{"loc": ["body"], "msg": "bad"}]}),
        (500, {}, {"detail": "boom"}),
    ]
    codes = []
    for _ in range(4):
        with pytest.raises(RemoteError) as raised:
            RemoteClient(base, SECRET).get("x")
        codes.append(raised.value.payload["code"])
        assert SECRET not in json.dumps(raised.value.payload)
    assert codes == ["remote.not_signed_in", "auth.insufficient_scope", "request.invalid", "error.internal"]


def test_an_unreachable_server_is_a_stable_code():
    with pytest.raises(RemoteError) as raised:
        RemoteClient("http://127.0.0.1:1", SECRET, timeout=2).get("whoami")
    assert raised.value.payload["code"] == "remote.unreachable" and SECRET not in raised.value.payload["message"]


def test_wait_job_long_polls_until_the_job_has_finished(fake):
    base, script = fake
    script.answers = [(200, {}, {"state": "running"}), (200, {}, {"state": "done", "id": "j"})]
    seen = []
    job = RemoteClient(base, SECRET).wait_job("j", on_update=seen.append)
    assert job["state"] == "done" and len(seen) == 2
    assert all("wait=25.0" in path for _, path, _ in script.seen)


def test_the_cli_prints_the_servers_error_and_never_the_key(fake, monkeypatch, tmp_path):
    base, script = fake
    monkeypatch.setenv("SPLIT_VIDEO_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("SPLIT_VIDEO_API_KEY", SECRET)
    script.answers = [
        (503, {"Retry-After": "60"}, {"code": "queue.full", "message": "20 queued", "fix": "wait", "details": {}})
    ]
    result = CliRunner().invoke(app, ["--server", base, "--json-errors", "queue-depth"])
    assert result.exit_code == 1 and json.loads(result.stdout)["code"] == "queue.full"
    assert json.loads(result.stdout)["details"]["retry_after"] == 60
    assert SECRET not in result.stdout + result.stderr


def test_a_local_only_command_says_so_and_help_still_works(monkeypatch):
    monkeypatch.setenv("SPLIT_VIDEO_SERVER", "http://127.0.0.1:1")
    runner = CliRunner()
    refused = runner.invoke(app, ["--json-errors", "frame", "a.mp4"])
    assert refused.exit_code == 1 and json.loads(refused.stdout)["code"] == "remote.local_only"
    nested = runner.invoke(app, ["--json-errors", "compose", "trim", "x"])  # a compose command with no remote form
    assert nested.exit_code == 1 and json.loads(nested.stdout)["code"] == "remote.local_only"
    assert runner.invoke(app, ["whoami", "--help"]).exit_code == 0  # help of a remote command still works
    assert "Usage" in runner.invoke(app, ["upload", "put", "--help"]).output
