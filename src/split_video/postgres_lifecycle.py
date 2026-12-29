"""Postgres side of the data lifecycle (`lifecycle.py`): a tenant's rows, finished renders, the takedown blocklist.

Tables: `sv_projects` and `sv_jobs` (by `tenant`), `sv_job_keys` (by `account_id`), `sv_trash` (by `tenant`), `sv_blocked_hashes`
(`postgres_store.LIFECYCLE_MIGRATION`).
"""

from __future__ import annotations

from typing import Any

from split_video.blocklist import BlockedHash
from split_video.lifecycle import RenderRecord, TrashRecord
from split_video.postgres_store import _require_psycopg


class PostgresTenantData:
    def __init__(self, pool: Any) -> None:
        _require_psycopg()
        self._pool = pool

    def counts(self, tenant: str) -> dict[str, int]:
        with self._pool.connection() as conn:
            return {
                "projects": conn.execute("SELECT count(*) FROM sv_projects WHERE tenant = %s", (tenant,)).fetchone()[0],
                "jobs": conn.execute("SELECT count(*) FROM sv_jobs WHERE tenant = %s", (tenant,)).fetchone()[0],
                "trash": conn.execute("SELECT count(*) FROM sv_trash WHERE tenant = %s", (tenant,)).fetchone()[0],
            }

    def delete(self, tenant: str) -> dict[str, int]:
        with self._pool.connection() as conn:  # one transaction: a purge leaves no half of a tenant's rows
            projects = conn.execute("DELETE FROM sv_projects WHERE tenant = %s", (tenant,)).rowcount
            jobs = conn.execute("DELETE FROM sv_jobs WHERE tenant = %s", (tenant,)).rowcount
            conn.execute("DELETE FROM sv_job_keys WHERE account_id = %s", (tenant,))
            trash = conn.execute("DELETE FROM sv_trash WHERE tenant = %s", (tenant,)).rowcount
        return {"projects": projects, "jobs": jobs, "trash": trash}

    def expired_trash(self, before: float) -> list[TrashRecord]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT tenant, id, kind, name, deleted_at, size, payload->>'held_id' FROM sv_trash "
                "WHERE deleted_at < %s ORDER BY deleted_at",
                (before,),
            ).fetchall()
        return [TrashRecord(*r) for r in rows]

    def delete_trash(self, tenant: str, item_id: str) -> None:
        with self._pool.connection() as conn:
            conn.execute("DELETE FROM sv_trash WHERE tenant = %s AND id = %s", (tenant, item_id))

    def expired_renders(self, before: float) -> list[RenderRecord]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT tenant, payload->>'out_id', finished_at FROM sv_jobs "
                "WHERE kind = 'render' AND state = 'done' AND finished_at < %s AND payload->>'out_id' IS NOT NULL "
                "ORDER BY finished_at",
                (before,),
            ).fetchall()
        return [RenderRecord(r[0], r[1], r[2]) for r in rows]


class PostgresBlocklist:
    def __init__(self, pool: Any) -> None:
        _require_psycopg()
        self._pool = pool

    def is_blocked(self, sha256: str) -> bool:
        with self._pool.connection() as conn:
            return conn.execute("SELECT 1 FROM sv_blocked_hashes WHERE sha256 = %s", (sha256,)).fetchone() is not None

    def block(self, entry: BlockedHash) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                "INSERT INTO sv_blocked_hashes (sha256, blocked_by, blocked_at, reason) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT DO NOTHING",
                (entry.sha256, entry.blocked_by, entry.blocked_at, entry.reason),
            )

    def list(self) -> list[BlockedHash]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT sha256, blocked_by, blocked_at, reason FROM sv_blocked_hashes ORDER BY blocked_at DESC"
            ).fetchall()
        return [BlockedHash(*r) for r in rows]
