"""`ShareStore` on Postgres (hosted mode; schema in `postgres_store.SHARES_MIGRATION`)."""

from __future__ import annotations

from typing import Any

from split_video.postgres_store import _require_psycopg
from split_video.shares import ShareRecord

_COLUMNS = "id, token_hash, prefix, owner, project, role, created_at, expires_at, revoked_at"


class PostgresShareStore:
    def __init__(self, pool: Any) -> None:
        _require_psycopg()
        self._pool = pool

    def put(self, record: ShareRecord) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                f"INSERT INTO sv_shares ({_COLUMNS}) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",  # type: ignore[arg-type]
                (
                    record.id,
                    record.token_hash,
                    record.prefix,
                    record.owner,
                    record.project,
                    record.role,
                    record.created_at,
                    record.expires_at,
                    record.revoked_at,
                ),
            )

    def find(self, token_hash: str) -> ShareRecord | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                f"SELECT {_COLUMNS} FROM sv_shares WHERE token_hash = %s",  # type: ignore[arg-type]
                (token_hash,),
            ).fetchone()
        return None if row is None else ShareRecord(*row)

    def list(self, owner: str, project: str) -> list[ShareRecord]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM sv_shares WHERE owner = %s AND project = %s ORDER BY created_at DESC",  # type: ignore[arg-type]
                (owner, project),
            ).fetchall()
        return [ShareRecord(*r) for r in rows]

    def revoke(self, owner: str, project: str, share_id: str, now: float) -> ShareRecord | None:
        with self._pool.connection() as conn:
            conn.execute(
                "UPDATE sv_shares SET revoked_at = %s "
                "WHERE id = %s AND owner = %s AND project = %s AND revoked_at IS NULL",
                (now, share_id, owner, project),
            )
            row = conn.execute(
                f"SELECT {_COLUMNS} FROM sv_shares WHERE id = %s AND owner = %s AND project = %s",  # type: ignore[arg-type]
                (share_id, owner, project),
            ).fetchone()
        return None if row is None else ShareRecord(*row)
