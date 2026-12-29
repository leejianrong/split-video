"""A small HTTP client for a hosted split-video server: what `split-video --server URL ...` talks through (SPL-225).

The engine holds the rules and the server's `/api/v1` is the contract, so the remote CLI is a thin client: it sends the
request, prints the JSON body as it came, and turns a failure into the same catalogue payload (`code`, `message`,
`fix`, `details`) a local command shows. Nothing here re-implements a rule.

- Auth: `Authorization: Bearer <key>`, the key from `SPLIT_VIDEO_API_KEY` or the one `split-video login` stored for the
  server (`login_cli.stored_token`, a 0600 file). The key is never printed, logged or put in an error message.
- Failures: a server error body that has a catalogue `code` is passed through unchanged; 401 is `remote.not_signed_in`
  (with the re-login hint), 403 for a scope is `auth.insufficient_scope`, 409 is the server's `revision.conflict`, a
  server that cannot be reached is `remote.unreachable`. Everything else keeps the server's `detail`.
- 429 is retried after `Retry-After` seconds (at most `MAX_RETRIES` times, at most `MAX_RETRY_SECONDS` each); 503
  (`queue.full`, `capacity.full`) is not retried: the payload carries `details.retry_after` and the caller decides.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from split_video import login_cli

API_KEY_ENV = "SPLIT_VIDEO_API_KEY"
API = "/api/v1"
REQUEST_TIMEOUT = 60.0
MAX_RETRIES = 5
MAX_RETRY_SECONDS = 60.0
WAIT_SECONDS = 25.0  # one long-poll of `GET /jobs/{id}?wait=` (the server allows at most 30)


class RemoteError(Exception):
    """A failed request, as the catalogue payload `{code, message, fix, details?}` (`payload`) and the HTTP status."""

    def __init__(self, payload: dict[str, Any], status: int = 0) -> None:
        super().__init__(payload.get("message", ""))
        self.payload = payload
        self.status = status


def _payload(code: str, message: str, fix: str, **details: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"code": code, "message": message, "fix": fix}
    if details:
        out["details"] = details
    return out


def not_signed_in(server: str) -> RemoteError:
    return RemoteError(
        _payload(
            "remote.not_signed_in",
            f"no API key for {server}, or the server did not accept it",
            f"Run `split-video login --server {server}` (or set {API_KEY_ENV}), then repeat the command.",
            server=server,
        ),
        401,
    )


def error_from(status: int, body: Any, server: str) -> RemoteError:
    """The `RemoteError` for an HTTP failure `status` with the parsed JSON `body` (or None)."""
    body = body if isinstance(body, dict) else {}
    if isinstance(body.get("code"), str):  # the server's catalogue payload, unchanged
        payload = {k: v for k, v in body.items() if k != "detail"}  # keeps `errors`, `current_revision`, ...
        payload.setdefault("message", str(body.get("detail", "")))
        payload.setdefault("fix", "")
        return RemoteError(payload, status)
    detail = body.get("detail")
    text = detail if isinstance(detail, str) else json.dumps(detail) if detail else f"HTTP {status}"
    if status == 401:
        return not_signed_in(server)
    if status == 403 and body.get("error") == "insufficient_scope":
        return RemoteError(
            _payload(
                "auth.insufficient_scope",
                text,
                "Use a key with the scope the command needs: `split-video login --server "
                f'{server} --scope "read write render"`.',
            ),
            status,
        )
    if status in (400, 404, 405, 422):
        return RemoteError(
            _payload("request.invalid", text, "Check the arguments (`--help`) and send it again."), status
        )
    return RemoteError(_payload("error.internal", text, "Try again; if it keeps failing, tell the operator."), status)


def token_for(server: str) -> str | None:
    return os.environ.get(API_KEY_ENV, "").strip() or login_cli.stored_token(server)


class RemoteClient:
    def __init__(
        self,
        server: str,
        token: str | None = None,
        *,
        sleep: Callable[[float], None] = time.sleep,
        timeout: float = REQUEST_TIMEOUT,
    ) -> None:
        self.server = server.strip().rstrip("/")
        self._token = token if token is not None else token_for(self.server)
        self._sleep = sleep
        self._timeout = timeout

    def _open(self, method: str, path: str, params: dict[str, Any] | None, body: Any, headers: dict[str, str] | None):
        url = self.server + (path if path.startswith("/") else f"{API}/{path}")
        if params:
            query = {k: v for k, v in params.items() if v is not None}
            url += "?" + urllib.parse.urlencode(query, doseq=True)
        all_headers = {"Accept": "application/json", "User-Agent": "split-video", **(headers or {})}
        if self._token:
            all_headers["Authorization"] = f"Bearer {self._token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            all_headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=all_headers, method=method)
        return urllib.request.urlopen(request, timeout=self._timeout)

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: Any = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        """The parsed JSON of the answer to `method path` (a path under `/api/v1`, or absolute from `/`)."""
        for attempt in range(MAX_RETRIES + 1):
            try:
                with self._open(method, path, params, body, headers) as response:
                    raw = response.read()
                    return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as exc:
                raw = exc.read()
                try:
                    parsed = json.loads(raw) if raw else None
                except ValueError:
                    parsed = None
                error = error_from(exc.code, parsed, self.server)
                if exc.code == 429 and attempt < MAX_RETRIES:
                    self._sleep(_retry_after(exc.headers.get("Retry-After")))
                    continue
                if exc.code in (429, 503) and exc.headers.get("Retry-After"):
                    error.payload.setdefault("details", {}).setdefault(
                        "retry_after", int(_retry_after(exc.headers.get("Retry-After"), cap=None))
                    )
                raise error from None
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                raise RemoteError(
                    _payload(
                        "remote.unreachable",
                        f"could not reach {self.server}: {getattr(exc, 'reason', exc)}",
                        "Check the address (`--server`), your network and that the server is up, then retry.",
                        server=self.server,
                    )
                ) from None
        raise AssertionError("unreachable")  # pragma: no cover

    def get(self, path: str, **params: Any) -> Any:
        return self.request("GET", path, params=params)

    def post(self, path: str, body: Any = None, *, params: dict[str, Any] | None = None, **headers: str) -> Any:
        return self.request("POST", path, body=body if body is not None else {}, params=params, headers=headers)

    def delete(self, path: str) -> Any:
        return self.request("DELETE", path)

    def wait_job(
        self, job_id: str, *, timeout: float | None = None, on_update: Callable[[dict[str, Any]], None] | None = None
    ) -> dict[str, Any]:
        """Long-poll `GET /jobs/{id}?wait=` until the job has finished (or `timeout` seconds passed: the last state is
        returned then, still unfinished). `on_update` sees each answer (progress on stderr)."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            left = WAIT_SECONDS if deadline is None else max(0.0, min(WAIT_SECONDS, deadline - time.monotonic()))
            job = self.get(f"jobs/{urllib.parse.quote(job_id)}", wait=round(left, 1))
            if on_update is not None:
                on_update(job)
            if job.get("state") in ("done", "error", "cancelled") or (
                deadline is not None and time.monotonic() >= deadline
            ):
                return job


def _retry_after(header: str | None, cap: float | None = MAX_RETRY_SECONDS) -> float:
    """Seconds from a `Retry-After` header (at least 1; at most `cap` when waiting, uncapped when only reporting)."""
    try:
        seconds = max(1.0, float(header or 1))
    except ValueError:
        return 1.0
    return seconds if cap is None else min(cap, seconds)
