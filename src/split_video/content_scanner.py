"""The content scanning hook (SPL-233, docs/hosted/safety.md).

A scanner looks at a staged upload before it becomes visible and says `clean`, `infected` (it matched something) or
`error` (it could not decide). The default is `NoopScanner`, which looks at nothing. `CommandScanner` runs an
operator-configured program on the file (for example `clamdscan --no-summary {path}`); this repo installs no scanner and
ships no signatures. Nothing is sent anywhere by this code: whatever the command does is the operator's decision.

Configuration is environment only (`scanner_from_env`): `SPLIT_VIDEO_SCAN_COMMAND` (a command line, split like a shell
would, never run through a shell; `{path}` is replaced by the file, else the file is appended), `SPLIT_VIDEO_SCAN_TIMEOUT`
(seconds, default 600) and `SPLIT_VIDEO_SCAN_INFECTED_EXIT` (the exit code that means a match, default 1, as `clamdscan`
and `clamscan` use). Exit 0 is clean; any other code, a timeout or a program that cannot start is `error`. The caller
fails closed on `error` (the upload is refused with a retryable `upload.scan_unavailable`), so an outage never lets
unscanned files through.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import time
from dataclasses import asdict, dataclass
from typing import Literal, Protocol, runtime_checkable

Verdict = Literal["clean", "infected", "error"]

DEFAULT_TIMEOUT = 600.0
DETAIL_LIMIT = 300


@dataclass(frozen=True)
class ScanResult:
    verdict: Verdict
    scanner: str  # `none`, or the command's program name
    detail: str = ""  # the scanner's own words (first line, shortened), for the admin; never file content
    at: float = 0.0

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@runtime_checkable
class ContentScanner(Protocol):
    name: str

    def scan(self, path: str) -> ScanResult:
        """Scan the local file `path`. Must not raise: a failure to decide is `ScanResult("error", ...)`."""
        ...


class NoopScanner:
    name = "none"

    def scan(self, path: str) -> ScanResult:
        return ScanResult("clean", self.name, "no scanner configured", time.time())


class CommandScanner:
    def __init__(
        self, command: list[str], *, timeout: float = DEFAULT_TIMEOUT, infected_exit: int = 1, clock=time.time
    ) -> None:
        if not command:
            raise ValueError("the scan command is empty")
        self.command = command
        self.timeout = timeout
        self.infected_exit = infected_exit
        self.name = os.path.basename(command[0])
        self._clock = clock

    def _argv(self, path: str) -> list[str]:
        if any("{path}" in part for part in self.command):
            return [part.replace("{path}", path) for part in self.command]
        return [*self.command, path]

    def scan(self, path: str) -> ScanResult:
        try:
            done = subprocess.run(
                self._argv(path),
                capture_output=True,
                text=True,
                errors="replace",
                timeout=self.timeout,
                stdin=subprocess.DEVNULL,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return ScanResult("error", self.name, f"timed out after {self.timeout:g} s", self._clock())
        except OSError as exc:
            return ScanResult("error", self.name, f"could not run: {exc.strerror or type(exc).__name__}", self._clock())
        first = next((line.strip() for line in (done.stdout + "\n" + done.stderr).splitlines() if line.strip()), "")
        detail = first[:DETAIL_LIMIT]
        if done.returncode == 0:
            return ScanResult("clean", self.name, detail, self._clock())
        if done.returncode == self.infected_exit:
            return ScanResult("infected", self.name, detail, self._clock())
        return ScanResult("error", self.name, f"exit {done.returncode}: {detail}"[:DETAIL_LIMIT], self._clock())


def scanner_from_env(env: dict[str, str] | None = None) -> ContentScanner:
    env = dict(os.environ) if env is None else env
    raw = env.get("SPLIT_VIDEO_SCAN_COMMAND", "").strip()
    if not raw:
        return NoopScanner()
    try:
        timeout = float(env.get("SPLIT_VIDEO_SCAN_TIMEOUT", "") or DEFAULT_TIMEOUT)
        infected = int(env.get("SPLIT_VIDEO_SCAN_INFECTED_EXIT", "") or 1)
        if timeout <= 0:
            raise ValueError
    except ValueError:
        raise ValueError(
            "SPLIT_VIDEO_SCAN_TIMEOUT must be a positive number and SPLIT_VIDEO_SCAN_INFECTED_EXIT a whole number"
        ) from None
    return CommandScanner(shlex.split(raw), timeout=timeout, infected_exit=infected)
