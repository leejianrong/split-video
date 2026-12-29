"""Accounts and browser sessions for hosted mode: the records, the store interface and the sign-up gate.

An `Account` is a person known to the deployment's identity provider (OIDC: the pair `issuer` + `subject` is the
identity, an email can change). Its `id` is what the rest of the engine calls the principal id and the tenant: the
stores, the job queue and the object-store prefix are all scoped by it, so it is a random hex string and never
derived from the email.

`SignupGate` is the one place that decides whether a NEW account may be created (an existing one signs in without
asking). The default admits nobody, so a fresh deployment is closed; `EmailAllowList` admits listed verified emails.
`InviteGate` (`invites.py`, SPL-241) admits a person who presents a valid single-use invite.

Secrets (session tokens, API keys, device codes) are never stored: the store keeps their SHA-256, which is enough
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
    disabled: bool = False  # suspended by an operator (`admin user suspend`): every request and key is refused (403)
    closed_at: float | None = (
        None  # closed by its owner: refused (403 `account.closed`), its data is deleted after 30 days
    )
    admin: bool = False  # may use the admin routes; set only by `split-video admin user make-admin` on the server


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


@dataclass(frozen=True)
class KeyRecord:
    """An API key as stored: who owns it, what it may do and when it stops working. The secret itself is not kept."""

    id: str
    account_id: str
    name: str
    prefix: str  # the first characters of the secret, so a person can tell their keys apart
    key_hash: str
    scopes: tuple[str, ...]
    created_at: float
    expires_at: float
    last_used_at: float | None = None
    revoked_at: float | None = None

    def usable(self, now: float) -> bool:
        return self.revoked_at is None and now < self.expires_at


@dataclass(frozen=True)
class DeviceRecord:
    """One RFC 8628 device authorization: pending until a signed-in person approves or denies it, then spent once."""

    device_hash: str
    user_code: str  # normalised: upper case, no dash
    name: str
    scopes: tuple[str, ...]
    status: str  # pending | approved | denied | consumed
    created_at: float
    expires_at: float
    interval: int
    account_id: str | None = None
    last_poll_at: float | None = None


@runtime_checkable
class SignupGate(Protocol):
    def admits(self, claims: IdentityClaims, invite: str | None = None) -> bool:
        """Whether a person with no account yet may get one. `invite` is the code they presented, if any; a gate that
        takes invites spends it here, so call this once per sign-up."""
        ...


class ClosedSignup:
    """Nobody new gets in: the default."""

    def admits(self, claims: IdentityClaims, invite: str | None = None) -> bool:
        return False


class OpenSignup:
    """Anyone the identity provider vouches for. Only for a provider that does its own gating."""

    def admits(self, claims: IdentityClaims, invite: str | None = None) -> bool:
        return True


class EmailAllowList:
    """Admits a person whose provider-verified email is in the list (case-insensitive)."""

    def __init__(self, emails: list[str] | set[str]) -> None:
        self._emails = {e.strip().lower() for e in emails if e.strip()}

    def admits(self, claims: IdentityClaims, invite: str | None = None) -> bool:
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

    def set_admin(self, account_id: str, admin: bool) -> None: ...

    def set_closed(self, account_id: str, closed_at: float | None) -> None: ...

    def list_closed(self, before: float) -> list[Account]:
        """Accounts closed at or before `before` (their data is due for deletion)."""
        ...

    def delete_account(self, account_id: str) -> None:
        """Remove the account row; its sessions, keys, device grants and usage rows go with it."""
        ...

    def list_accounts(self, limit: int = 100, offset: int = 0) -> list[Account]:
        """Accounts, newest first."""
        ...

    def put_session(self, record: SessionRecord) -> None: ...

    def get_session(self, token_hash: str, now: float) -> SessionRecord | None:
        """The session, or None when unknown or expired."""
        ...

    def delete_session(self, token_hash: str) -> None: ...

    def delete_sessions_of(self, account_id: str) -> int: ...

    # API keys: every lookup that names a key also names its owner, so another account's key id is simply unknown.

    def put_key(self, record: KeyRecord) -> None: ...

    def get_key_by_hash(self, key_hash: str) -> KeyRecord | None: ...

    def list_keys(self, account_id: str) -> list[KeyRecord]:
        """The account's keys, newest first, revoked and expired ones included."""
        ...

    def count_usable_keys(self, account_id: str, now: float) -> int: ...

    def revoke_key(self, account_id: str, key_id: str, now: float) -> KeyRecord | None:
        """Revoke (idempotent) and return the key, or None if this account has no such key."""
        ...

    def touch_key(self, key_id: str, now: float) -> None: ...

    def revoke_keys_of(self, account_id: str, now: float) -> int:
        """Revoke every key of the account that is not revoked yet; how many were."""
        ...

    # Device authorizations.

    def put_device(self, record: DeviceRecord) -> None: ...

    def get_device(self, device_hash: str) -> DeviceRecord | None: ...

    def find_device(self, user_code: str, now: float) -> DeviceRecord | None:
        """The unexpired authorization with this user code, whatever its status."""
        ...

    def decide_device(self, user_code: str, account_id: str, approved: bool, now: float) -> bool:
        """pending -> approved or denied, once. False if there is no such pending, unexpired authorization."""
        ...

    def consume_device(self, device_hash: str, now: float) -> DeviceRecord | None:
        """approved -> consumed, atomically: exactly one caller gets the record, so one device gets the key."""
        ...

    def record_poll(self, device_hash: str, now: float, interval: int) -> None: ...


class InMemoryIdentityStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._accounts: dict[str, Account] = {}
        self._sessions: dict[str, SessionRecord] = {}
        self._keys: dict[str, KeyRecord] = {}
        self._devices: dict[str, DeviceRecord] = {}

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

    def set_admin(self, account_id: str, admin: bool) -> None:
        with self._lock:
            if account_id in self._accounts:
                self._accounts[account_id] = replace(self._accounts[account_id], admin=admin)

    def set_closed(self, account_id: str, closed_at: float | None) -> None:
        with self._lock:
            if account_id in self._accounts:
                self._accounts[account_id] = replace(self._accounts[account_id], closed_at=closed_at)

    def list_closed(self, before: float) -> list[Account]:
        with self._lock:
            return [a for a in self._accounts.values() if a.closed_at is not None and a.closed_at <= before]

    def delete_account(self, account_id: str) -> None:
        with self._lock:
            self._accounts.pop(account_id, None)
            for table in (self._sessions, self._keys):
                for k in [k for k, v in table.items() if v.account_id == account_id]:
                    del table[k]

    def list_accounts(self, limit: int = 100, offset: int = 0) -> list[Account]:
        with self._lock:
            ordered = sorted(self._accounts.values(), key=lambda a: -a.created_at)
        return ordered[offset : offset + limit]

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

    def put_key(self, record: KeyRecord) -> None:
        with self._lock:
            self._keys[record.id] = record

    def get_key_by_hash(self, key_hash: str) -> KeyRecord | None:
        with self._lock:
            return next((k for k in self._keys.values() if k.key_hash == key_hash), None)

    def list_keys(self, account_id: str) -> list[KeyRecord]:
        with self._lock:
            return sorted((k for k in self._keys.values() if k.account_id == account_id), key=lambda k: -k.created_at)

    def count_usable_keys(self, account_id: str, now: float) -> int:
        with self._lock:
            return sum(1 for k in self._keys.values() if k.account_id == account_id and k.usable(now))

    def revoke_key(self, account_id: str, key_id: str, now: float) -> KeyRecord | None:
        with self._lock:
            key = self._keys.get(key_id)
            if key is None or key.account_id != account_id:
                return None
            if key.revoked_at is None:
                key = self._keys[key_id] = replace(key, revoked_at=now)
            return key

    def touch_key(self, key_id: str, now: float) -> None:
        with self._lock:
            if key_id in self._keys:
                self._keys[key_id] = replace(self._keys[key_id], last_used_at=now)

    def revoke_keys_of(self, account_id: str, now: float) -> int:
        with self._lock:
            mine = [k for k in self._keys.values() if k.account_id == account_id and k.revoked_at is None]
            for k in mine:
                self._keys[k.id] = replace(k, revoked_at=now)
            return len(mine)

    def put_device(self, record: DeviceRecord) -> None:
        with self._lock:
            self._devices[record.device_hash] = record

    def get_device(self, device_hash: str) -> DeviceRecord | None:
        with self._lock:
            return self._devices.get(device_hash)

    def find_device(self, user_code: str, now: float) -> DeviceRecord | None:
        with self._lock:
            return next((d for d in self._devices.values() if d.user_code == user_code and d.expires_at > now), None)

    def decide_device(self, user_code: str, account_id: str, approved: bool, now: float) -> bool:
        with self._lock:
            for key, device in self._devices.items():
                if device.user_code == user_code and device.status == "pending" and device.expires_at > now:
                    status = "approved" if approved else "denied"
                    self._devices[key] = replace(device, status=status, account_id=account_id)
                    return True
            return False

    def consume_device(self, device_hash: str, now: float) -> DeviceRecord | None:
        with self._lock:
            device = self._devices.get(device_hash)
            if device is None or device.status != "approved" or device.expires_at <= now:
                return None
            self._devices[device_hash] = spent = replace(device, status="consumed")
            return spent

    def record_poll(self, device_hash: str, now: float, interval: int) -> None:
        with self._lock:
            if device_hash in self._devices:
                self._devices[device_hash] = replace(self._devices[device_hash], last_poll_at=now, interval=interval)
