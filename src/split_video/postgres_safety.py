"""Postgres side of content safety (`reports.py`, `quarantine.py`): tables `sv_reports` and `sv_quarantine`
(`postgres_store.SAFETY_MIGRATION`)."""

from __future__ import annotations

from typing import Any

from split_video.postgres_store import _require_psycopg
from split_video.quarantine import QuarantineEntry
from split_video.reports import Report

_REPORT_COLS = (
    "id, reporter, reason, details, sha256, media_id, created_at, status, resolution, resolved_by, resolved_at, note"
)
_QUARANTINE_COLS = "id, tenant, name, held_id, sha256, size, scanner, detail, created_at, status"


class PostgresReportStore:
    def __init__(self, pool: Any) -> None:
        _require_psycopg()
        self._pool = pool

    def add(self, report: Report) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                f"INSERT INTO sv_reports ({_REPORT_COLS}) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    report.id, report.reporter, report.reason, report.details, report.sha256, report.media_id,
                    report.created_at, report.status, report.resolution, report.resolved_by, report.resolved_at,
                    report.note,
                ),
            )  # fmt: skip

    def get(self, report_id: str) -> Report | None:
        with self._pool.connection() as conn:
            row = conn.execute(f"SELECT {_REPORT_COLS} FROM sv_reports WHERE id = %s", (report_id,)).fetchone()
        return Report(*row) if row else None

    def list(self, status: str | None = "open", reporter: str | None = None, limit: int = 100) -> list[Report]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                f"SELECT {_REPORT_COLS} FROM sv_reports WHERE (%s::text IS NULL OR status = %s) "
                "AND (%s::text IS NULL OR reporter = %s) ORDER BY created_at DESC LIMIT %s",
                (status, status, reporter, reporter, limit),
            ).fetchall()
        return [Report(*r) for r in rows]

    def resolve(self, report_id: str, status: str, resolution: str, by: str, at: float, note: str) -> Report | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                "UPDATE sv_reports SET status = %s, resolution = %s, resolved_by = %s, resolved_at = %s, note = %s "
                f"WHERE id = %s RETURNING {_REPORT_COLS}",
                (status, resolution, by, at, note, report_id),
            ).fetchone()
        return Report(*row) if row else None


class PostgresQuarantine:
    def __init__(self, pool: Any) -> None:
        _require_psycopg()
        self._pool = pool

    def add(self, entry: QuarantineEntry) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                f"INSERT INTO sv_quarantine ({_QUARANTINE_COLS}) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT (id) DO NOTHING",
                (
                    entry.id, entry.tenant, entry.name, entry.held_id, entry.sha256, entry.size, entry.scanner,
                    entry.detail, entry.created_at, entry.status,
                ),
            )  # fmt: skip

    def get(self, entry_id: str) -> QuarantineEntry | None:
        with self._pool.connection() as conn:
            row = conn.execute(f"SELECT {_QUARANTINE_COLS} FROM sv_quarantine WHERE id = %s", (entry_id,)).fetchone()
        return QuarantineEntry(*row) if row else None

    def list(self, status: str | None = "held") -> list[QuarantineEntry]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                f"SELECT {_QUARANTINE_COLS} FROM sv_quarantine WHERE (%s::text IS NULL OR status = %s) "
                "ORDER BY created_at DESC",
                (status, status),
            ).fetchall()
        return [QuarantineEntry(*r) for r in rows]

    def set_status(self, entry_id: str, status: str) -> QuarantineEntry | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                f"UPDATE sv_quarantine SET status = %s WHERE id = %s RETURNING {_QUARANTINE_COLS}", (status, entry_id)
            ).fetchone()
        return QuarantineEntry(*row) if row else None
