"""`split-video login` and `logout`: sign the command line in to a hosted server with the OAuth device flow (RFC 8628).

`login --server URL` asks the server for a device code, prints a short code and a URL, waits while the person approves it
in the browser, and receives an API key (scoped, expiring, revocable) that it keeps in the user's own config directory
(`$SPLIT_VIDEO_CONFIG_DIR`, else `$XDG_CONFIG_HOME/split-video`, else `~/.config/split-video`), file mode 0600. The key is
never printed. `logout` revokes the key on the server and forgets it. Local mode needs neither command.

An operator-side and account-side command: it has no MCP twin. The stored key is what `split-video --server URL ...`
uses (`remote_cli.py`); the last server logged in to is the profile's default, which the commands that only exist
remotely (`whoami`, `usage`, `job`, ...) use when no `--server` is given.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

import typer

DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
REQUEST_TIMEOUT = 15
SERVER_ENV = "SPLIT_VIDEO_SERVER"

SERVER_OPT = typer.Option(
    None, "--server", envvar=SERVER_ENV, help="The hosted server, for example https://edit.example.com."
)


def config_dir() -> Path:
    explicit = os.environ.get("SPLIT_VIDEO_CONFIG_DIR")
    if explicit:
        return Path(explicit)
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "split-video"


def credentials_path() -> Path:
    return config_dir() / "credentials.json"


def _load() -> dict[str, Any]:
    try:
        data = json.loads(credentials_path().read_text())
    except (OSError, ValueError):
        return {"servers": {}}
    return data if isinstance(data, dict) and isinstance(data.get("servers"), dict) else {"servers": {}}


def _save(data: dict[str, Any]) -> None:
    path = credentials_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(json.dumps(data, indent=2))
    path.chmod(0o600)


def stored_token(server: str) -> str | None:
    """The API key saved for `server` by `login`, for the commands that talk to a hosted server."""
    entry = _load()["servers"].get(_normal(server))
    return entry.get("token") if isinstance(entry, dict) else None


def default_server() -> str | None:
    """The server `login` last signed in to and `logout` has not forgotten (the profile's default), if any."""
    server = _load().get("default")
    return server if isinstance(server, str) and server in _load()["servers"] else None


def _normal(server: str) -> str:
    return server.strip().rstrip("/")


def _post(url: str, form: dict[str, str] | None = None, bearer_token: str | None = None) -> tuple[int, dict[str, Any]]:
    headers = {"Accept": "application/json", "User-Agent": "split-video"}
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"
    data = urllib.parse.urlencode(form).encode() if form is not None else b""
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except ValueError:
            return exc.code, {}


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def login_cmd(
    server: str = SERVER_OPT,
    scope: str = typer.Option("read write render", "--scope", help="What the key may do: any of read, write, render."),
    no_browser: bool = typer.Option(False, "--no-browser", help="Only print the URL and the code."),
) -> None:
    """Sign in to a hosted server: approve a code in the browser, keep the resulting API key."""
    if not server:
        raise typer.BadParameter(f"give --server (or set {SERVER_ENV})")
    base = _normal(server)
    status, start = _post(f"{base}/api/v1/auth/device/code", {"scope": scope, "client_name": os.uname().nodename})
    if status != 200 or "device_code" not in start:
        typer.echo(f"The server did not start a sign-in (HTTP {status}): {start.get('message', start)}", err=True)
        raise typer.Exit(1)
    typer.echo(f"Open {start['verification_uri']} and enter the code {start['user_code']}", err=True)
    if not no_browser:
        webbrowser.open(start["verification_uri_complete"])
    interval = int(start.get("interval", 5))
    deadline = time.monotonic() + int(start.get("expires_in", 600))
    while time.monotonic() < deadline:
        _sleep(interval)
        status, answer = _post(
            f"{base}/api/v1/auth/device/token", {"grant_type": DEVICE_GRANT, "device_code": start["device_code"]}
        )
        if status == 200 and "access_token" in answer:
            data = _load()
            data["servers"][base] = {"token": answer["access_token"], "scope": answer.get("scope", "")}
            data["default"] = base
            _save(data)
            typer.echo(
                json.dumps(
                    {"server": base, "scope": answer.get("scope", ""), "stored": str(credentials_path())}, indent=2
                )
            )
            return
        error = answer.get("error")
        if error == "authorization_pending":
            continue
        if error == "slow_down":
            interval += 5
            continue
        typer.echo(f"Sign-in failed: {error or f'HTTP {status}'}", err=True)
        raise typer.Exit(1)
    typer.echo("The code expired before it was approved. Run `split-video login` again.", err=True)
    raise typer.Exit(1)


def logout_cmd(server: str = SERVER_OPT) -> None:
    """Revoke the stored API key on the server and forget it."""
    if not server:
        raise typer.BadParameter(f"give --server (or set {SERVER_ENV})")
    base = _normal(server)
    data = _load()
    entry = data["servers"].pop(base, None)
    if data.get("default") == base:
        data.pop("default")
    if not isinstance(entry, dict) or not entry.get("token"):
        typer.echo(json.dumps({"server": base, "signed_out": False, "reason": "no key stored"}))
        return
    status, _ = _post(f"{base}/api/v1/auth/logout", None, bearer_token=entry["token"])
    _save(data)  # forgotten locally even if the server could not be reached
    typer.echo(json.dumps({"server": base, "signed_out": True, "revoked_on_server": status == 200}))


def register(app: typer.Typer) -> None:
    app.command("login")(login_cmd)
    app.command("logout")(logout_cmd)
