"""Accounts and browser sessions for hosted mode: the records, the store interface and the sign-up gate.

An `Account` is a person known to the deployment's identity provider (OIDC: the pair `issuer` + `subject` is the
identity, an email can change). Its `id` is what the rest of the engine calls the principal id and the tenant: the
stores, the job queue and the object-store prefix are all scoped by it, so it is a random hex string and never
derived from the email.

`SignupGate` is the one place that decides whether a NEW account may be created (an existing one signs in without
asking). The default admits nobody, so a fresh deployment is closed; `EmailAllowList` admits listed verified emails.
The invite system (SPL-241) plugs in here by implementing `admits`.

Secrets (session tokens, and later API keys) are never stored: the store keeps their SHA-256, which is enough
because they are random and long. This module imports nothing from the web layer and no database driver.
"""

from __future__ import annotations

import hashlib
import threading
from dataclasses import dataclass, replace
from typing import Protocol, runtime_checkable


def hash_secret(secret: str) -> str:
    """What the store keeps instead of a token: its SHA-256, hex."""
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Account:
    id: str
    issuer: str
    subject: str
    email: str | None
    name: str | None
    created_at: float
    disabled: bool = False


@dataclass(frozen=True)
class IdentityClaims:
    """What a validated id token says about the person."""

    issuer: str
    subject: str
    email: str | None = None
    email_verified: bool = False
    name: str | None = None


@dataclass(frozen=True)
class SessionRecord:
    token_hash: str
    account_id: str
    csrf_token: str
    created_at: float
    expires_at: float


@runtime_checkable
class SignupGate(Protocol):
    def admits(self, claims: IdentityClaims) -> bool:
        """Whether a person with no account yet may get one."""
        ...


class ClosedSignup:
    """Nobody new gets in: the default."""

    def admits(self, claims: IdentityClaims) -> bool:
        return False


class OpenSignup:
    """Anyone the identity provider vouches for. Only for a provider that does its own gating."""

    def admits(self, claims: IdentityClaims) -> bool:
        return True


class EmailAllowList:
    """Admits a person whose provider-verified email is in the list (case-insensitive)."""

    def __init__(self, emails: list[str] | set[str]) -> None:
        self._emails = {e.strip().lower() for e in emails if e.strip()}

    def admits(self, claims: IdentityClaims) -> bool:
        return bool(claims.email) and claims.email_verified and claims.email.lower() in self._emails  # type: ignore[union-attr]


@runtime_checkable
class IdentityStore(Protocol):
    """Where accounts and sessions live. Implementations: `InMemoryIdentityStore`, `PostgresIdentityStore`."""

    def get_account(self, account_id: str) -> Account | None: ...

    def find_account(self, issuer: str, subject: str) -> Account | None: ...

    def create_account(self, account: Account) -> Account:
        """Store it, or return the account that already has this issuer and subject (a racing sign-in)."""
        ...

    def update_profile(self, account_id: str, email: str | None, name: str | None) -> None: ...

    def set_disabled(self, account_id: str, disabled: bool) -> None: ...

    def put_session(self, record: SessionRecord) -> None: ...

    def get_session(self, token_hash: str, now: float) -> SessionRecord | None:
        """The session, or None when unknown or expired."""
        ...

    def delete_session(self, token_hash: str) -> None: ...

    def delete_sessions_of(self, account_id: str) -> int: ...


class InMemoryIdentityStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._accounts: dict[str, Account] = {}
        self._sessions: dict[str, SessionRecord] = {}

    def get_account(self, account_id: str) -> Account | None:
        with self._lock:
            return self._accounts.get(account_id)

    def find_account(self, issuer: str, subject: str) -> Account | None:
        with self._lock:
            return next((a for a in self._accounts.values() if (a.issuer, a.subject) == (issuer, subject)), None)

    def create_account(self, account: Account) -> Account:
        with self._lock:
            for existing in self._accounts.values():
                if (existing.issuer, existing.subject) == (account.issuer, account.subject):
                    return existing
            self._accounts[account.id] = account
            return account

    def update_profile(self, account_id: str, email: str | None, name: str | None) -> None:
        with self._lock:
            if account_id in self._accounts:
                self._accounts[account_id] = replace(self._accounts[account_id], email=email, name=name)

    def set_disabled(self, account_id: str, disabled: bool) -> None:
        with self._lock:
            if account_id in self._accounts:
                self._accounts[account_id] = replace(self._accounts[account_id], disabled=disabled)

    def put_session(self, record: SessionRecord) -> None:
        with self._lock:
            self._sessions[record.token_hash] = record

    def get_session(self, token_hash: str, now: float) -> SessionRecord | None:
        with self._lock:
            record = self._sessions.get(token_hash)
            if record is not None and record.expires_at <= now:
                del self._sessions[token_hash]
                return None
            return record

    def delete_session(self, token_hash: str) -> None:
        with self._lock:
            self._sessions.pop(token_hash, None)

    def delete_sessions_of(self, account_id: str) -> int:
        with self._lock:
            gone = [h for h, s in self._sessions.items() if s.account_id == account_id]
            for h in gone:
                del self._sessions[h]
            return len(gone)
