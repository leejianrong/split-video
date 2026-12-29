"""Abuse reports (SPL-233, docs/hosted/safety.md): who reported which content, and what the operator did about it.

A report names content by its SHA-256 and/or by a `media_id` in the reporter's own area (the hash is looked up from the
upload records). Signed-in users and agents create reports (`POST /api/v1/reports`, MCP `report_content`, CLI
`abuse-report create`), rate limited per account; the operator also adds one from an emailed complaint (`admin report add`).
There is no public report form: nothing in the service is public (no share links yet), so a stranger can only reach the
operator's report address. The operator lists and resolves reports with `admin report list|resolve`; resolving with
`takedown` reuses the SPL-242 takedown by hash (dry run unless confirmed), and every admin step is audit logged.

Implementations of the store: `InMemoryReportStore`, `postgres_safety.PostgresReportStore`.
"""

from __future__ import annotations

import re
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, Protocol, runtime_checkable

from split_video.identity_service import IdentityError
from split_video.media_store import MediaError

REASONS = ("copyright", "illegal", "abuse", "other")
STATUSES = ("open", "resolved", "dismissed")
MAX_DETAILS = 2000
_SHA256 = re.compile(r"[0-9a-f]{64}")


class ReportError(IdentityError):
    """A refused report or report action (`report.invalid`, `report.not_found`, ...; see `error_catalogue.py`)."""


@dataclass(frozen=True)
class Report:
    id: str
    reporter: str  # an account id, or `cli:<os user>` for one the operator added
    reason: str
    details: str
    sha256: str | None
    media_id: str | None
    created_at: float
    status: str = "open"
    resolution: str = ""  # `takedown`, `dismissed` or empty while open
    resolved_by: str | None = None
    resolved_at: float | None = None
    note: str = ""


@runtime_checkable
class ReportStore(Protocol):
    def add(self, report: Report) -> None: ...

    def get(self, report_id: str) -> Report | None: ...

    def list(self, status: str | None = "open", reporter: str | None = None, limit: int = 100) -> list[Report]:
        """Newest first; `status` None lists all."""
        ...

    def resolve(self, report_id: str, status: str, resolution: str, by: str, at: float, note: str) -> Report | None: ...


class InMemoryReportStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._reports: dict[str, Report] = {}

    def add(self, report: Report) -> None:
        with self._lock:
            self._reports[report.id] = report

    def get(self, report_id: str) -> Report | None:
        with self._lock:
            return self._reports.get(report_id)

    def list(self, status: str | None = "open", reporter: str | None = None, limit: int = 100) -> list[Report]:
        with self._lock:
            found = [
                r
                for r in self._reports.values()
                if (status is None or r.status == status) and (reporter is None or r.reporter == reporter)
            ]
        return sorted(found, key=lambda r: -r.created_at)[:limit]

    def resolve(self, report_id: str, status: str, resolution: str, by: str, at: float, note: str) -> Report | None:
        with self._lock:
            current = self._reports.get(report_id)
            if current is None:
                return None
            self._reports[report_id] = updated = replace(
                current, status=status, resolution=resolution, resolved_by=by, resolved_at=at, note=note
            )
            return updated


def report_json(report: Report, *, admin: bool = False) -> dict[str, Any]:
    """The JSON every front door returns. `admin` adds who reported and how it was resolved."""
    out: dict[str, Any] = {
        "id": report.id,
        "status": report.status,
        "reason": report.reason,
        "details": report.details,
        "sha256": report.sha256,
        "media_id": report.media_id,
        "created_at": report.created_at,
    }
    if admin:
        out |= {
            "reporter": report.reporter,
            "resolution": report.resolution,
            "resolved_by": report.resolved_by,
            "resolved_at": report.resolved_at,
            "note": report.note,
        }
    return out


def new_report(
    reporter: str,
    reason: str,
    details: str = "",
    sha256: str | None = None,
    media_id: str | None = None,
    now: float | None = None,
) -> Report:
    """A valid new `Report` (`ReportError` `report.invalid` otherwise)."""
    if reason not in REASONS:
        raise ReportError(f"reason must be one of {', '.join(REASONS)}", "report.invalid")
    details = (details or "").strip()
    if len(details) > MAX_DETAILS:
        raise ReportError(f"details are at most {MAX_DETAILS} characters", "report.invalid")
    sha = sha256.strip().lower() if sha256 else None
    if sha is not None and not _SHA256.fullmatch(sha):
        raise ReportError("sha256 must be 64 hexadecimal characters", "report.invalid")
    if sha is None and not media_id and not details:
        raise ReportError("name the content (sha256 or media_id) or describe it in details", "report.invalid")
    return Report(
        id="r_" + secrets.token_hex(6),
        reporter=reporter,
        reason=reason,
        details=details,
        sha256=sha,
        media_id=media_id or None,
        created_at=time.time() if now is None else now,
    )


class ReportService:
    """Creating reports as a signed-in caller. `hash_of(media, media_id)` finds the SHA-256 of a file in the caller's own
    store (`resumable_upload.hash_of`); `limit(account_id)` is the rate check, raising `LimitError`."""

    def __init__(
        self,
        store: ReportStore,
        hash_of: Callable[[Any, str], str | None],
        limit: Callable[[str], None] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.hash_of = hash_of
        self.limit = limit
        self.clock = clock

    def create(
        self,
        account_id: str,
        media: Any,
        *,
        reason: str,
        details: str = "",
        sha256: str | None = None,
        media_id: str | None = None,
    ) -> dict[str, Any]:
        if self.limit is not None:
            self.limit(account_id)
        if media_id and not sha256:
            try:
                sha256 = self.hash_of(media, media_id)
            except (MediaError, OSError):  # an unknown id is still a report: the operator reads the details
                sha256 = None
        report = new_report(account_id, reason, details, sha256, media_id, self.clock())
        self.store.add(report)
        return report_json(report)

    def mine(self, account_id: str, limit: int = 100) -> list[dict[str, Any]]:
        return [report_json(r) for r in self.store.list(None, account_id, limit)]
