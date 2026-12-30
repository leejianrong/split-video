"""`split-video --server URL COMMAND`: the commands an agent needs, run against a hosted server over `/api/v1` (SPL-225).

A thin client (`remote_client.py`): each command sends one request (or the few that make an upload), prints the JSON the
server answered with, and fails like a local command does (catalogue `Error:` / `Fix:` lines, `--json-errors`, the same
exit codes). The shapes are the HTTP routes' and so the MCP tools': there is no second implementation of any rule.

How it is chosen: the root option `--server` (or `SPLIT_VIDEO_SERVER`) sends the command to this module's group
(`RemoteGroup`, below) instead of the local one. A command that only makes sense on local files then fails with
`remote.local_only` rather than running on the wrong thing. Commands that exist only here (`whoami`, `usage`, `job`,
`download`) also run without `--server`, against the server `login` last signed in to. `login` and `logout` are the
local ones and take the server from the root option.

The key comes from `SPLIT_VIDEO_API_KEY` or what `login` stored (`login_cli.py`, mode 0600); it is never printed.
"""

from __future__ import annotations

import functools
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

import typer
from typer.core import TyperCommand, TyperGroup

try:  # typer 0.27 carries its own copy of click; older versions use the installed one
    from typer import _click as click
    from typer._click.globals import get_current_context
except ImportError:  # pragma: no cover
    import click
    from click import get_current_context

from split_video import assets, cli_errors, login_cli
from split_video.remote_client import RemoteClient, RemoteError, not_signed_in
from split_video.upload_cli import _send, _sha256_of

remote_app = typer.Typer(help="Commands that run against a hosted server (`--server URL`).", add_completion=False)
job_app = typer.Typer(help="Jobs on the server: status, cancel, wait.")
upload_app = typer.Typer(help="Upload a file to the server, resumable, straight to the object store.")
library_app = typer.Typer(help="The server's library of assets.")
compose_app = typer.Typer(help="Timeline projects on the server.")
share_app = typer.Typer(help="Share links: open one project to people without an account.")

_Json = typer.Option(False, "--json", help="Accepted for symmetry with the local commands; the output is always JSON.")


# --- plumbing ---------------------------------------------------------------------------------------


def selected_server() -> str | None:
    """The server of this run: the root option (or its environment variable), else the profile's default."""
    ctx = get_current_context(silent=True)
    root = ctx.find_root() if ctx is not None else None
    explicit = root.params.get("server") if root is not None else None
    return (explicit or login_cli.default_server() or "").strip().rstrip("/") or None


def client() -> RemoteClient:
    server = selected_server()
    if not server:
        raise RemoteError(
            {
                "code": "remote.not_signed_in",
                "message": "no server given and none signed in to",
                "fix": "Pass `--server URL` (or set SPLIT_VIDEO_SERVER) and run `split-video login --server URL` once.",
            },
            401,
        )
    out = RemoteClient(server)
    if not out._token:
        raise not_signed_in(server)
    return out


def remote(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Turn a `RemoteError` into the CLI's failure (message, fix, exit code)."""

    @functools.wraps(fn)
    def run(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except RemoteError as exc:
            raise cli_errors.report_payload(exc.payload) from None

    return run


def show(payload: Any) -> None:
    typer.echo(json.dumps(payload, indent=2))


def note(text: str) -> None:
    """Progress goes to stderr; stdout stays one JSON document."""
    print(text, file=sys.stderr, flush=True)


def finish(job: dict[str, Any]) -> None:
    """Print a finished job and exit like the local command would: non-zero for an error or a cancel."""
    show(job)
    if job.get("state") == "error":
        info = job.get("error_info") or {
            "code": "job.failed",
            "message": job.get("error") or "the job failed",
            "fix": "",
        }
        raise cli_errors.report_payload(info)
    if job.get("state") == "cancelled":
        raise typer.Exit(1)
    if job.get("state") in ("queued", "running"):
        raise cli_errors.report_payload(
            {
                "code": "remote.wait_timeout",
                "message": f"job {job.get('id')} is still {job['state']}",
                "fix": "Ask again with `split-video job wait JOB_ID`, or cancel it with `split-video job cancel JOB_ID`.",
                "details": {"job_id": job.get("id")},
            }
        )


def wait_and_finish(c: RemoteClient, job_id: str, timeout: float | None) -> None:
    last = {"pct": -1}

    def progress(job: dict[str, Any]) -> None:
        pct = int(float(job.get("completed") or 0) / max(float(job.get("total") or 0), 1e-9) * 100)
        if job.get("state") == "running" and pct != last["pct"]:
            last["pct"] = pct
            note(f"{job.get('kind', 'job')} {pct}%")

    finish(c.wait_job(job_id, timeout=timeout, on_update=progress))


WAIT = typer.Option(False, "--wait", help="Wait for the job and print it (progress on stderr) instead of its id.")
TIMEOUT = typer.Option(None, "--timeout", min=1.0, help="With --wait: stop waiting after this many seconds.")


def asset_id(c: RemoteClient, target: str) -> str:
    """`target` is an asset id (`a_...`) or a path in the server's workspace (looked up in the library)."""
    if assets.is_asset_id(target):
        return target
    for row in c.get("assets").get("assets", []):
        if row.get("path") == target:
            return row["id"]
    raise RemoteError(
        {
            "code": "asset.not_found",
            "message": f"no asset at {target}",
            "fix": "Upload it (`split-video --server URL upload put FILE`), then `library scan`, or pass an asset id from `library list`.",
        },
        404,
    )


# --- who am I, usage, queue ---------------------------------------------------------------------------


@remote_app.command("whoami")
@remote
def whoami_cmd() -> None:
    """The account and scopes of the stored key (`GET /api/v1/whoami`)."""
    show(client().get("whoami"))


@remote_app.command("usage")
@remote
def usage_cmd(
    days: int = typer.Option(30, "--days", min=1, max=366, help="UTC days, today included."),
    key: str = typer.Option("", "--key", help="Only this API key id."),
) -> None:
    """What your keys have used and your storage (`GET /api/v1/usage`)."""
    show(client().get("usage", days=days, key_id=key or None))


@remote_app.command("queue-depth")
@remote
def queue_depth_cmd() -> None:
    """The server's job queue depth per kind (`GET /api/v1/queue`)."""
    show(client().get("queue"))


# --- jobs -------------------------------------------------------------------------------------------


@job_app.command("status")
@remote
def job_status_cmd(job_id: str = typer.Argument(...)) -> None:
    """One job (`GET /api/v1/jobs/ID`)."""
    show(client().get(f"jobs/{urllib.parse.quote(job_id)}"))


@job_app.command("cancel")
@remote
def job_cancel_cmd(job_id: str = typer.Argument(...)) -> None:
    """Cancel a job (`POST /api/v1/jobs/ID/cancel`)."""
    show(client().post(f"jobs/{urllib.parse.quote(job_id)}/cancel"))


@job_app.command("wait")
@remote
def job_wait_cmd(job_id: str = typer.Argument(...), timeout: float | None = TIMEOUT) -> None:
    """Wait for a job to finish and print it; exits non-zero if it failed or was cancelled."""
    wait_and_finish(client(), job_id, timeout)


# --- upload, library -------------------------------------------------------------------------------


@upload_app.command("put")
@remote
def upload_put_cmd(
    file: Path = typer.Argument(..., exists=True, dir_okay=False, help="The file to upload."),
    folder: str = typer.Option("", "--folder", help="The workspace folder to put it in."),
    resume: str = typer.Option("", "--resume", help="Continue this upload id instead of starting one."),
) -> None:
    """Upload FILE: start (or resume), send the missing parts straight to the object store, complete. Resumable."""
    c = client()
    if resume:
        state = c.get(f"uploads/{resume}")
    else:
        note(f"hashing {file.name}")
        state = c.post(
            "uploads", {"name": file.name, "size": file.stat().st_size, "sha256": _sha256_of(file), "folder": folder}
        )
    if state["status"] == "uploading":
        have = {p["part_number"] for p in state["parts_uploaded"]}
        todo = [n for n in range(1, state["part_count"] + 1) if n not in have]
        for done, number in enumerate(todo, 1):  # one URL at a time so none expires before it is used
            issued = c.post(f"uploads/{state['upload_id']}/parts", {"part_numbers": [number]})["parts"][0]
            _send(file, (number - 1) * state["part_size"], issued)
            note(f"uploaded part {number} ({done}/{len(todo)}) of {file.name}")
        state = c.post(f"uploads/{state['upload_id']}/complete")
    show(state)


@upload_app.command("status")
@remote
def upload_status_cmd(upload_id: str = typer.Argument(...)) -> None:
    """An upload's state and the parts already stored."""
    show(client().get(f"uploads/{upload_id}"))


@upload_app.command("abort")
@remote
def upload_abort_cmd(upload_id: str = typer.Argument(...)) -> None:
    """Drop an unfinished upload."""
    show(client().delete(f"uploads/{upload_id}"))


@library_app.command("scan")
@remote
def library_scan_cmd(
    folder: str = typer.Option("", "--folder", help="Only scan this folder of the workspace."),
    proxies: bool = typer.Option(False, "--proxies", help="Also queue a proxy and thumbnail strip per new video."),
    wait: bool = WAIT,
    timeout: float | None = TIMEOUT,
) -> None:
    """Record the uploaded media files as assets (`POST /api/v1/library/scan`)."""
    c = client()
    started = c.post("library/scan", {"folder": folder, "proxies": proxies})
    wait_and_finish(c, started["job_id"], timeout) if wait else show(started)


@library_app.command("list")
@remote
def library_list_cmd(as_json: bool = _Json) -> None:
    """The assets in the server's library (`GET /api/v1/assets`)."""
    show(client().get("assets"))


# --- timelines ----------------------------------------------------------------------------------------


@compose_app.command("list")
@remote
def compose_list_cmd(as_json: bool = _Json) -> None:
    """The timeline projects (`GET /api/v1/compose/projects`)."""
    show(client().get("compose/projects"))


@compose_app.command("new")
@remote
def compose_new_cmd(name: str = typer.Argument(...), as_json: bool = _Json) -> None:
    """Create an empty project."""
    show(client().post("compose/projects", {"name": name}))


@compose_app.command("show")
@remote
def compose_show_cmd(name: str = typer.Argument(...), as_json: bool = _Json) -> None:
    """A project's clips and its revision."""
    show(client().get(f"compose/projects/{urllib.parse.quote(name)}"))


@compose_app.command("delete")
@remote
def compose_delete_cmd(name: str = typer.Argument(...)) -> None:
    """Move a project to the trash (restorable for 7 days)."""
    show(client().delete(f"compose/projects/{urllib.parse.quote(name)}"))


@compose_app.command("render")
@remote
def compose_render_cmd(
    name: str = typer.Argument(...),
    output: str | None = typer.Option(None, "--output", help="Output filename (default: <name>-render.mp4)."),
    overwrite: bool = typer.Option(False, "--overwrite", help="Replace the output if it exists."),
    size: str | None = typer.Option(None, "--size", help="Frame size WxH, e.g. 1080x1920."),
    preset: str | None = typer.Option(None, "--preset", help="Export preset (see `split-video presets`)."),
    fit: str | None = typer.Option(None, "--fit", help="letterbox or crop."),
    captions: str | None = typer.Option(None, "--captions", help="Burn in captions in this style."),
    chapter_cards: str | None = typer.Option(None, "--chapter-cards", help="lower_third or title_card."),
    wait: bool = WAIT,
    timeout: float | None = TIMEOUT,
    as_json: bool = _Json,
) -> None:
    """Queue the render on a worker (`POST /api/v1/compose/projects/NAME/render`); with --wait print the finished job."""
    body: dict[str, Any] = {"output": output, "overwrite": overwrite, "preset": preset, "fit": fit}
    if size:
        width, _, height = size.lower().partition("x")
        body.update(width=int(width), height=int(height))
    if captions:
        body["captions"] = captions
    if chapter_cards:
        body["chapter_cards"] = chapter_cards
    c = client()
    started = c.post(
        f"compose/projects/{urllib.parse.quote(name)}/render", {k: v for k, v in body.items() if v is not None}
    )
    wait_and_finish(c, started["job_id"], timeout) if wait else show(started)


@share_app.command("create")
@remote
def share_create_cmd(
    project: str = typer.Argument(...),
    role: str = typer.Option("view", "--role", help="view or edit."),
    days: int = typer.Option(7, "--days", help="How long the link works (1 to 90)."),
    as_json: bool = _Json,
) -> None:
    """A link to PROJECT (`POST /api/v1/compose/projects/NAME/shares`). The token is printed once: open `/app/#/s/TOKEN`."""
    show(
        client().post(f"compose/projects/{urllib.parse.quote(project)}/shares", {"role": role, "expires_in_days": days})
    )


@share_app.command("list")
@remote
def share_list_cmd(project: str = typer.Argument(...), as_json: bool = _Json) -> None:
    """The project's links, without tokens (`GET /api/v1/compose/projects/NAME/shares`)."""
    show(client().get(f"compose/projects/{urllib.parse.quote(project)}/shares"))


@share_app.command("revoke")
@remote
def share_revoke_cmd(
    project: str = typer.Argument(...), share_id: str = typer.Argument(...), as_json: bool = _Json
) -> None:
    """Stop a link working now (`DELETE /api/v1/compose/projects/NAME/shares/ID`)."""
    show(client().delete(f"compose/projects/{urllib.parse.quote(project)}/shares/{share_id}"))


@remote_app.command("apply-ops")
@remote
def apply_ops_cmd(
    ops: str = typer.Argument(
        ..., help="The ops document: inline JSON, a JSON file, or - for stdin (needs `project`)."
    ),
    base_revision: int | None = typer.Option(
        None, "--base-revision", min=0, help="The revision the batch was written against; a newer project exits 3."
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Validate and describe the result without writing."),
    as_json: bool = _Json,
) -> None:
    """Apply a batch of timeline edits to the project named in the document, all or none."""
    try:
        doc = json.loads(cli_errors.json_input_text(ops))
    except (OSError, ValueError) as exc:
        raise typer.BadParameter(f"the ops document is not readable JSON: {exc}") from None
    name = doc.get("project") if isinstance(doc, dict) else None
    if not name:
        raise typer.BadParameter('the document must name its project: {"project": "reel", "ops": [...]}')
    headers = {} if base_revision is None else {"If-Match": f'"{base_revision}"'}
    show(
        client().request(
            "POST",
            f"compose/projects/{urllib.parse.quote(name)}/ops",
            params={"dry_run": "true" if dry_run else None},
            body=doc,
            headers=headers,
        )
    )


# --- analysis ------------------------------------------------------------------------------------------


@remote_app.command("analyze")
@remote
def analyze_cmd(
    video: str = typer.Argument(..., help="A path in the server's workspace."),
    wait: bool = WAIT,
    timeout: float | None = TIMEOUT,
) -> None:
    """Queue the audio analysis on a worker (`POST /api/v1/analyze`)."""
    c = client()
    started = c.request("POST", "analyze", params={"path": video}, body=None)
    wait_and_finish(c, started["job_id"], timeout) if wait else show(started)


@remote_app.command("transcribe")
@remote
def transcribe_cmd(
    target: str = typer.Argument(..., help="An asset id or a path in the server's workspace."),
    model: str | None = typer.Option(None, "--model", help="A faster-whisper model name (default: the worker's)."),
    language: str | None = typer.Option(None, "--language", help="Language code, e.g. en."),
    vocab: list[str] = typer.Option([], "--vocab", help="A name or term in the speech (repeat it)."),
    force: bool = typer.Option(False, "--force", help="Redo even if a current transcript exists."),
    wait: bool = WAIT,
    timeout: float | None = TIMEOUT,
    as_json: bool = _Json,
) -> None:
    """Queue the transcription on a worker (`POST /api/v1/assets/ID/transcribe`)."""
    c = client()
    body = {"model": model, "language": language, "vocabulary": list(vocab) or None, "force": force}
    started = c.post(f"assets/{asset_id(c, target)}/transcribe", body)
    wait_and_finish(c, started["job_id"], timeout) if wait else show(started)


@remote_app.command("describe")
@remote
def describe_cmd(
    target: str = typer.Argument(..., help="An asset id or a path in the server's workspace."),
    interval: float = typer.Option(30.0, "--interval", min=1.0, help="Describe a frame every this many seconds."),
    max_frames: int = typer.Option(300, "--max-frames", min=1, max=2000, help="Describe at most this many frames."),
    model: str | None = typer.Option(None, "--model", help="A Hugging Face model id (default: the worker's)."),
    force: bool = typer.Option(False, "--force", help="Redo even if current descriptions exist."),
    wait: bool = WAIT,
    timeout: float | None = TIMEOUT,
) -> None:
    """Queue describing sampled frames on a worker (`POST /api/v1/assets/ID/describe`)."""
    c = client()
    body = {"interval": interval, "max_frames": max_frames, "model": model, "force": force}
    started = c.post(f"assets/{asset_id(c, target)}/describe", body)
    wait_and_finish(c, started["job_id"], timeout) if wait else show(started)


@remote_app.command("highlights")
@remote
def highlights_cmd(
    target: str = typer.Argument(..., help="An asset id or a path in the server's workspace."),
    preset: str = typer.Option("default", "--preset"),
    count: int | None = typer.Option(None, "--count"),
    min_seconds: float | None = typer.Option(None, "--min-seconds"),
    max_seconds: float | None = typer.Option(None, "--max-seconds"),
    target_seconds: float | None = typer.Option(None, "--target-seconds"),
    keywords: str | None = typer.Option(None, "--keywords", help="Comma-separated words to look for."),
    as_json: bool = _Json,
) -> None:
    """Ranked highlight candidates from the stored signals (`GET /api/v1/assets/ID/highlights`)."""
    c = client()
    show(
        c.get(
            f"assets/{asset_id(c, target)}/highlights",
            preset=preset,
            count=count,
            min_seconds=min_seconds,
            max_seconds=max_seconds,
            target_seconds=target_seconds,
            keywords=keywords,
        )
    )


# --- download ---------------------------------------------------------------------------------------


@remote_app.command("download-url")
@remote
def download_url_cmd(
    media_id: str = typer.Argument(..., help="The file in the workspace, for example a render's output name."),
    filename: str = typer.Option("", "--filename", help="The name to save it as."),
    expires_in: int = typer.Option(900, "--expires-in", help="Seconds the URL works (up to 3600)."),
) -> None:
    """A short-lived presigned URL for a finished file (`GET /api/v1/downloads`)."""
    show(client().get("downloads", media_id=media_id, filename=filename or None, expires_in=expires_in))


@remote_app.command("download")
@remote
def download_cmd(
    media_id: str = typer.Argument(..., help="The file in the workspace, for example a render's output name."),
    output: Path | None = typer.Option(None, "--output", "-o", help="Where to save it (default: its own name here)."),
) -> None:
    """Download a finished file straight from the object store to a local file; prints `{path, size, ...}`."""
    link = client().get("downloads", media_id=media_id)
    target = output or Path(link.get("filename") or Path(media_id).name)
    part = target.with_name(target.name + ".part")
    request = urllib.request.Request(link["url"], headers=dict(link.get("headers") or {}))
    size = 0
    try:
        with urllib.request.urlopen(request, timeout=600) as response, part.open("wb") as out:
            total = int(response.headers.get("Content-Length") or link.get("size") or 0)
            shown = -1
            while chunk := response.read(1024 * 1024):
                out.write(chunk)
                size += len(chunk)
                pct = int(size / total * 100) if total else 0
                if total and pct // 10 != shown:
                    shown = pct // 10
                    note(f"downloaded {pct}%")
        os.replace(part, target)
    except (urllib.error.URLError, OSError) as exc:
        part.unlink(missing_ok=True)
        raise RemoteError(
            {
                "code": "remote.unreachable",
                "message": f"the download failed: {getattr(exc, 'reason', exc)}",
                "fix": "Ask for a new link (it may have expired) and retry.",
            }
        ) from None
    show({"media_id": media_id, "path": str(target), "size": size, "filename": link.get("filename")})


remote_app.add_typer(job_app, name="job")
remote_app.add_typer(upload_app, name="upload")
remote_app.add_typer(library_app, name="library")
remote_app.add_typer(compose_app, name="compose")
remote_app.add_typer(share_app, name="share")


# --- choosing the group ---------------------------------------------------------------------------------


def _local_only(name: str) -> TyperCommand:
    def refuse(**_: Any) -> None:
        raise cli_errors.report_payload(
            {
                "code": "remote.local_only",
                "message": f"`{name}` works on files on this machine, so it does not run with --server",
                "fix": "Leave out --server (and unset SPLIT_VIDEO_SERVER) to run it locally; `split-video --server URL "
                "--help` lists the commands that run against a server.",
            }
        )

    return TyperCommand(
        name,
        callback=refuse,
        context_settings={"ignore_unknown_options": True, "allow_extra_args": True, "help_option_names": []},
        add_help_option=False,
        params=[],
    )


def _exists(group: click.Command, path: list[str]) -> bool:
    """True if `path` (command names, then arguments) reaches a command of `group`, ignoring what follows it."""
    node: click.Command = group
    for word in path:
        if not isinstance(node, TyperGroup):
            return True
        if word.startswith("-"):
            return True
        if word not in node.commands:
            return False
        node = node.commands[word]
    return True


_remote_group: click.Command | None = None


def remote_group() -> TyperGroup:
    global _remote_group
    if _remote_group is None:
        _remote_group = typer.main.get_command(remote_app)
    return _remote_group  # type: ignore[return-value]


def resolve(
    ctx: click.Context, args: list[str], local_group: TyperGroup
) -> tuple[str | None, click.Command | None, list[str]] | None:
    """Where `args` should go when a server is in play: `(name, command, rest)` for `Group.resolve_command`, or None to
    let the local group decide (no server, or a command that has no remote form and that the local group knows)."""
    server = ctx.params.get("server")
    if not args or args[0].startswith("-"):
        return None
    name, remote_cmds = args[0], remote_group().commands
    only_remote = name in remote_cmds and name not in local_group.commands
    if not server and not only_remote:
        return None
    if name in ("login", "logout"):  # the local commands, aimed at the root option's server
        rest = args[1:] if "--server" in args else [*args[1:], "--server", server]
        return name, local_group.commands[name], rest
    if name in remote_cmds and _exists(remote_group(), args):
        return name, remote_cmds[name], args[1:]
    if name in local_group.commands:
        return name, _local_only(name), args[1:]
    return None
