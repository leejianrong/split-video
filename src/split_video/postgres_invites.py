"""`InviteStore` and `AuditLog` on Postgres (hosted mode; schema in `postgres_store.GATE_MIGRATION`).

`redeem` is one `UPDATE ... WHERE` with every condition in it, so the database decides a race: one caller gets the row.
"""

from __future__ import annotations

from typing import Any

from split_video.audit import AuditEntry
from split_video.invites import InviteRecord
from split_video.postgres_store import _require_psycopg

_INVITE = "id, token_hash, prefix, email, note, created_by, created_at, expires_at, used_at, used_by, revoked_at"


def _invite(row: Any) -> InviteRecord:
    return InviteRecord(*row)


class PostgresInviteStore:
    def __init__(self, pool: Any) -> None:
        _require_psycopg()
        self._pool = pool

    def put(self, record: InviteRecord) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                f"INSERT INTO sv_invites ({_INVITE}) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",  # type: ignore[arg-type]
                (
                    record.id,
                    record.token_hash,
                    record.prefix,
                    record.email,
                    record.note,
                    record.created_by,
                    record.created_at,
                    record.expires_at,
                    record.used_at,
                    record.used_by,
                    record.revoked_at,
                ),
            )

    def get(self, invite_id: str) -> InviteRecord | None:
        with self._pool.connection() as conn:
            row = conn.execute(f"SELECT {_INVITE} FROM sv_invites WHERE id = %s", (invite_id,)).fetchone()  # type: ignore[arg-type]
        return None if row is None else _invite(row)

    def list(self, limit: int = 200) -> list[InviteRecord]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                f"SELECT {_INVITE} FROM sv_invites ORDER BY created_at DESC LIMIT %s",  # type: ignore[arg-type]
                (limit,),
            ).fetchall()
        return [_invite(r) for r in rows]

    def revoke(self, invite_id: str, now: float) -> InviteRecord | None:
        with self._pool.connection() as conn:
            conn.execute(
                "UPDATE sv_invites SET revoked_at = %s WHERE id = %s AND revoked_at IS NULL AND used_at IS NULL",
                (now, invite_id),
            )
        return self.get(invite_id)

    def redeem(self, token_hash: str, email: str | None, who: str, now: float) -> InviteRecord | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                "UPDATE sv_invites SET used_at = %s, used_by = %s "
                "WHERE token_hash = %s AND used_at IS NULL AND revoked_at IS NULL AND expires_at > %s "
                "AND (email IS NULL OR email = %s) "
                f"RETURNING {_INVITE}",  # type: ignore[arg-type]
                (now, who, token_hash, now, email),
            ).fetchone()
        return None if row is None else _invite(row)


class PostgresAuditLog:
    def __init__(self, pool: Any) -> None:
        _require_psycopg()
        self._pool = pool

    def append(self, entry: AuditEntry) -> None:
        from psycopg.types.json import Jsonb

        with self._pool.connection() as conn:
            conn.execute(
                "INSERT INTO sv_audit_log (at, actor, action, target, details) VALUES (%s, %s, %s, %s, %s)",
                (entry.at, entry.actor, entry.action, entry.target, Jsonb(entry.details)),
            )

    def list(self, limit: int = 100, action: str | None = None, target: str | None = None) -> list[AuditEntry]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT at, actor, action, target, details, id FROM sv_audit_log "
                "WHERE (%s::text IS NULL OR action = %s) AND (%s::text IS NULL OR target = %s) "
                "ORDER BY id DESC LIMIT %s",
                (action, action, target, target, limit),
            ).fetchall()
        return [AuditEntry(r[0], r[1], r[2], r[3], r[4], r[5]) for r in rows]
