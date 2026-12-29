"""`IdentityStore` on Postgres: accounts and sessions (hosted mode; schema in `postgres_store.IDENTITY_MIGRATION`).

Secrets are not stored, only their hashes (see `accounts.py`). The driver is the optional `hosted` extra, imported when
a store is built, not when this module is.
"""

from __future__ import annotations

from typing import Any

from split_video.accounts import Account, SessionRecord
from split_video.postgres_store import _require_psycopg

_ACCOUNT = "id, issuer, subject, email, name, created_at, disabled"


def _account(row: Any) -> Account:
    return Account(
        id=row[0], issuer=row[1], subject=row[2], email=row[3], name=row[4], created_at=row[5], disabled=row[6]
    )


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
                "INSERT INTO sv_accounts (id, issuer, subject, email, name, created_at, disabled) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (issuer, subject) DO NOTHING",
                (
                    account.id,
                    account.issuer,
                    account.subject,
                    account.email,
                    account.name,
                    account.created_at,
                    account.disabled,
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
