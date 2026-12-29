"""`IdentityStore` on Postgres: accounts and sessions (hosted mode; schema in `postgres_store.IDENTITY_MIGRATION`).

Secrets are not stored, only their hashes (see `accounts.py`). The driver is the optional `hosted` extra, imported when
a store is built, not when this module is.
"""

from __future__ import annotations

from typing import Any

from split_video.accounts import Account, DeviceRecord, KeyRecord, SessionRecord
from split_video.postgres_store import _require_psycopg

_ACCOUNT = "id, issuer, subject, email, name, created_at, disabled, admin, closed_at"


def _account(row: Any) -> Account:
    return Account(
        id=row[0],
        issuer=row[1],
        subject=row[2],
        email=row[3],
        name=row[4],
        created_at=row[5],
        disabled=row[6],
        admin=row[7],
        closed_at=row[8],
    )


_KEY = "id, account_id, name, prefix, key_hash, scopes, created_at, expires_at, last_used_at, revoked_at"
_DEVICE = "device_hash, user_code, name, scopes, status, created_at, expires_at, interval, account_id, last_poll_at"


def _key(row: Any) -> KeyRecord:
    return KeyRecord(row[0], row[1], row[2], row[3], row[4], tuple(row[5]), row[6], row[7], row[8], row[9])


def _device(row: Any) -> DeviceRecord:
    return DeviceRecord(row[0], row[1], row[2], tuple(row[3]), row[4], row[5], row[6], row[7], row[8], row[9])


class PostgresIdentityStore:
    def __init__(self, pool: Any) -> None:
        _require_psycopg()
        self._pool = pool

    def get_account(self, account_id: str) -> Account | None:
        with self._pool.connection() as conn:
            row = conn.execute(f"SELECT {_ACCOUNT} FROM sv_accounts WHERE id = %s", (account_id,)).fetchone()
        return None if row is None else _account(row)

    def find_account(self, issuer: str, subject: str) -> Account | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                f"SELECT {_ACCOUNT} FROM sv_accounts WHERE issuer = %s AND subject = %s", (issuer, subject)
            ).fetchone()
        return None if row is None else _account(row)

    def create_account(self, account: Account) -> Account:
        with self._pool.connection() as conn:
            conn.execute(
                "INSERT INTO sv_accounts (id, issuer, subject, email, name, created_at, disabled, admin) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (issuer, subject) DO NOTHING",
                (
                    account.id,
                    account.issuer,
                    account.subject,
                    account.email,
                    account.name,
                    account.created_at,
                    account.disabled,
                    account.admin,
                ),
            )
            row = conn.execute(
                f"SELECT {_ACCOUNT} FROM sv_accounts WHERE issuer = %s AND subject = %s",
                (account.issuer, account.subject),
            ).fetchone()
        return _account(row)

    def update_profile(self, account_id: str, email: str | None, name: str | None) -> None:
        with self._pool.connection() as conn:
            conn.execute("UPDATE sv_accounts SET email = %s, name = %s WHERE id = %s", (email, name, account_id))

    def set_disabled(self, account_id: str, disabled: bool) -> None:
        with self._pool.connection() as conn:
            conn.execute("UPDATE sv_accounts SET disabled = %s WHERE id = %s", (disabled, account_id))

    def set_admin(self, account_id: str, admin: bool) -> None:
        with self._pool.connection() as conn:
            conn.execute("UPDATE sv_accounts SET admin = %s WHERE id = %s", (admin, account_id))

    def set_closed(self, account_id: str, closed_at: float | None) -> None:
        with self._pool.connection() as conn:
            conn.execute("UPDATE sv_accounts SET closed_at = %s WHERE id = %s", (closed_at, account_id))

    def list_closed(self, before: float) -> list[Account]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                f"SELECT {_ACCOUNT} FROM sv_accounts WHERE closed_at IS NOT NULL AND closed_at <= %s ORDER BY closed_at",  # type: ignore[arg-type]
                (before,),
            ).fetchall()
        return [_account(r) for r in rows]

    def delete_account(self, account_id: str) -> None:
        with self._pool.connection() as conn:
            conn.execute("DELETE FROM sv_accounts WHERE id = %s", (account_id,))

    def list_accounts(self, limit: int = 100, offset: int = 0) -> list[Account]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                f"SELECT {_ACCOUNT} FROM sv_accounts ORDER BY created_at DESC, id LIMIT %s OFFSET %s",  # type: ignore[arg-type]
                (limit, offset),
            ).fetchall()
        return [_account(r) for r in rows]

    def put_session(self, record: SessionRecord) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                "INSERT INTO sv_sessions (token_hash, account_id, csrf_token, created_at, expires_at) "
                "VALUES (%s, %s, %s, %s, %s)",
                (record.token_hash, record.account_id, record.csrf_token, record.created_at, record.expires_at),
            )
            conn.execute("DELETE FROM sv_sessions WHERE expires_at <= %s", (record.created_at,))  # housekeeping

    def get_session(self, token_hash: str, now: float) -> SessionRecord | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT token_hash, account_id, csrf_token, created_at, expires_at FROM sv_sessions "
                "WHERE token_hash = %s AND expires_at > %s",
                (token_hash, now),
            ).fetchone()
        return None if row is None else SessionRecord(*row)

    def delete_session(self, token_hash: str) -> None:
        with self._pool.connection() as conn:
            conn.execute("DELETE FROM sv_sessions WHERE token_hash = %s", (token_hash,))

    def delete_sessions_of(self, account_id: str) -> int:
        with self._pool.connection() as conn:
            return conn.execute("DELETE FROM sv_sessions WHERE account_id = %s", (account_id,)).rowcount

    # --- API keys -------------------------------------------------------------------

    def put_key(self, record: KeyRecord) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                f"INSERT INTO sv_api_keys ({_KEY}) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",  # type: ignore[arg-type]
                (
                    record.id,
                    record.account_id,
                    record.name,
                    record.prefix,
                    record.key_hash,
                    list(record.scopes),
                    record.created_at,
                    record.expires_at,
                    record.last_used_at,
                    record.revoked_at,
                ),
            )

    def get_key_by_hash(self, key_hash: str) -> KeyRecord | None:
        with self._pool.connection() as conn:
            row = conn.execute(f"SELECT {_KEY} FROM sv_api_keys WHERE key_hash = %s", (key_hash,)).fetchone()  # type: ignore[arg-type]
        return None if row is None else _key(row)

    def list_keys(self, account_id: str) -> list[KeyRecord]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                f"SELECT {_KEY} FROM sv_api_keys WHERE account_id = %s ORDER BY created_at DESC",  # type: ignore[arg-type]
                (account_id,),
            ).fetchall()
        return [_key(r) for r in rows]

    def count_usable_keys(self, account_id: str, now: float) -> int:
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT count(*) FROM sv_api_keys WHERE account_id = %s AND revoked_at IS NULL AND expires_at > %s",
                (account_id, now),
            ).fetchone()
        return row[0]

    def revoke_key(self, account_id: str, key_id: str, now: float) -> KeyRecord | None:
        with self._pool.connection() as conn:
            conn.execute(
                "UPDATE sv_api_keys SET revoked_at = %s WHERE id = %s AND account_id = %s AND revoked_at IS NULL",
                (now, key_id, account_id),
            )
            row = conn.execute(
                f"SELECT {_KEY} FROM sv_api_keys WHERE id = %s AND account_id = %s",  # type: ignore[arg-type]
                (key_id, account_id),
            ).fetchone()
        return None if row is None else _key(row)

    def touch_key(self, key_id: str, now: float) -> None:
        with self._pool.connection() as conn:
            conn.execute("UPDATE sv_api_keys SET last_used_at = %s WHERE id = %s", (now, key_id))

    def revoke_keys_of(self, account_id: str, now: float) -> int:
        with self._pool.connection() as conn:
            return conn.execute(
                "UPDATE sv_api_keys SET revoked_at = %s WHERE account_id = %s AND revoked_at IS NULL",
                (now, account_id),
            ).rowcount

    # --- device authorizations ------------------------------------------------------

    def put_device(self, record: DeviceRecord) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                f"INSERT INTO sv_device_grants ({_DEVICE}) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",  # type: ignore[arg-type]
                (
                    record.device_hash,
                    record.user_code,
                    record.name,
                    list(record.scopes),
                    record.status,
                    record.created_at,
                    record.expires_at,
                    record.interval,
                    record.account_id,
                    record.last_poll_at,
                ),
            )
            conn.execute("DELETE FROM sv_device_grants WHERE expires_at <= %s", (record.created_at - 3600,))

    def get_device(self, device_hash: str) -> DeviceRecord | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                f"SELECT {_DEVICE} FROM sv_device_grants WHERE device_hash = %s",  # type: ignore[arg-type]
                (device_hash,),
            ).fetchone()
        return None if row is None else _device(row)

    def find_device(self, user_code: str, now: float) -> DeviceRecord | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                f"SELECT {_DEVICE} FROM sv_device_grants WHERE user_code = %s AND expires_at > %s "  # type: ignore[arg-type]
                "ORDER BY created_at DESC LIMIT 1",
                (user_code, now),
            ).fetchone()
        return None if row is None else _device(row)

    def decide_device(self, user_code: str, account_id: str, approved: bool, now: float) -> bool:
        with self._pool.connection() as conn:
            return (
                conn.execute(
                    "UPDATE sv_device_grants SET status = %s, account_id = %s "
                    "WHERE user_code = %s AND status = 'pending' AND expires_at > %s",
                    ("approved" if approved else "denied", account_id, user_code, now),
                ).rowcount
                > 0
            )

    def consume_device(self, device_hash: str, now: float) -> DeviceRecord | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                "UPDATE sv_device_grants SET status = 'consumed' "
                "WHERE device_hash = %s AND status = 'approved' AND expires_at > %s "
                f"RETURNING {_DEVICE}",  # type: ignore[arg-type]
                (device_hash, now),
            ).fetchone()
        if row is None:
            return None
        return _device(row)

    def record_poll(self, device_hash: str, now: float, interval: int) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                "UPDATE sv_device_grants SET last_poll_at = %s, interval = %s WHERE device_hash = %s",
                (now, interval, device_hash),
            )
