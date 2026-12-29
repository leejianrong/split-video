"""How the CLI reports a failure (see `error_catalogue.py` and docs/errors.md).

`fail(exc)` prints `Error:` and `Fix:` lines on stderr and returns the `typer.Exit` to raise, with the catalogue's exit
code (1; 3 for a stale revision; 4 for a missing optional extra). When the command was run with `--json`, or with
`--json-errors` before the command name (or `SPLIT_VIDEO_JSON_ERRORS=1`), the structured payload
`{code, message, fix, details?}` is also printed to stdout, so a script reads one JSON document whether the command
worked or not.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import typer
from rich.console import Console
from rich.markup import escape

from split_video.error_catalogue import ErrorInfo, describe
from split_video.timefmt import parse_time

try:  # typer 0.27 carries its own copy of click; older versions use the installed one
    from typer._click.globals import get_current_context
except ImportError:  # pragma: no cover
    from click import get_current_context

error_console = Console(stderr=True)
_console = Console()

JSON_ERRORS_ENV = "SPLIT_VIDEO_JSON_ERRORS"
_force_json = False


def force_json(on: bool = True) -> None:
    """Print the JSON payload for every failing command (the root option `--json-errors`)."""
    global _force_json
    _force_json = on


def wants_json(as_json: bool | None = None) -> bool:
    """True if this command's failures should also be printed as JSON on stdout."""
    if as_json or _force_json or os.environ.get(JSON_ERRORS_ENV, "").lower() in ("1", "true", "yes"):
        return True
    ctx = get_current_context(silent=True)
    return bool(ctx is not None and (ctx.params.get("as_json") or ctx.params.get("json")))


def report(info: ErrorInfo, as_json: bool | None = None, *, always_json: bool = False) -> None:
    """Print `info`: the human lines to stderr and, if asked for (or `always_json`), the JSON to stdout."""
    error_console.print(f"[red]Error:[/red] {escape(info.message)}", highlight=False, soft_wrap=True)
    for issue in info.legacy.get("errors", []):  # a rejected plan or batch: one line per problem
        error_console.print(
            f"  {escape(issue.get('path') or '/')}  {issue.get('code', '')}: {escape(issue.get('message', ''))}",
            highlight=False,
            soft_wrap=True,
        )
    error_console.print(f"[yellow]Fix:[/yellow] {escape(info.fix)}", highlight=False, soft_wrap=True)
    if always_json or wants_json(as_json):
        typer.echo(json.dumps(info.to_dict(), indent=2))


def report_payload(payload: dict, as_json: bool | None = None) -> typer.Exit:
    """Print a catalogue payload that came from a remote server (`remote_client.RemoteError.payload`) like `report`
    prints a local error, and return the exit to raise: the catalogue's exit code, or 1 for a code this CLI does not
    know (a newer server)."""
    from split_video.error_catalogue import REGISTRY

    error_console.print(f"[red]Error:[/red] {escape(str(payload.get('message', '')))}", highlight=False, soft_wrap=True)
    for issue in payload.get("errors") or []:  # a rejected plan or batch: one line per problem, as `report` does
        error_console.print(
            f"  {escape(str(issue.get('path') or '/'))}  {issue.get('code', '')}: {escape(str(issue.get('message', '')))}",
            highlight=False,
            soft_wrap=True,
        )
    error_console.print(f"[yellow]Fix:[/yellow] {escape(str(payload.get('fix', '')))}", highlight=False, soft_wrap=True)
    if wants_json(as_json):
        typer.echo(json.dumps(payload, indent=2))
    spec = REGISTRY.get(str(payload.get("code")))
    return typer.Exit(code=spec.exit_code if spec else 1)


def fail(
    exc: BaseException, as_json: bool | None = None, *, always_json: bool = False, exit_code: int | None = None
) -> typer.Exit:
    """Report `exc` and return the exit to raise: `raise fail(exc, as_json)`. `exit_code` overrides the catalogue's
    (2, typer's own, for a command-line value that could not be parsed)."""
    info = describe(exc)
    report(info, as_json, always_json=always_json)
    return typer.Exit(code=info.spec.exit_code if exit_code is None else exit_code)


def say(text: str) -> None:
    """Print a line of output, as is: no markup highlighting, long lines wrap on the terminal."""
    _console.print(text, highlight=False, soft_wrap=True)


def seconds(text: str | None) -> float | None:
    """A `--start`-style option (seconds or a clock time) to seconds; None stays None; exit 2 on a bad value."""
    if text is None:
        return None
    try:
        return parse_time(text)
    except ValueError as exc:
        raise fail(exc, exit_code=2) from None


def json_input_text(value: str) -> str:
    """The text of a JSON option: `-` is stdin, a value that starts with `[` or `{` is the JSON itself (inline), and
    anything else is a file. Raises `OSError` when the file can't be read; the caller reports bad JSON."""
    if value == "-":
        return sys.stdin.read()
    if value.lstrip().startswith(("[", "{")):
        return value
    return Path(value).read_text()
