"""Invites: the sign-up gate that lets a person in with a single-use code (SPL-241, docs/hosted/invites.md).

An operator creates an invite (`split-video admin invite create`, or an admin's browser session); the code is shown
once and only its SHA-256 is stored, like every other secret here. A code works once, until it expires, unless it is
revoked, and may be bound to one verified email. `InviteGate` wraps the deployment's other gate: someone the inner gate
admits (the email allow-list, open sign-up) needs no invite; anyone else needs a code that `InviteStore.redeem` accepts.

`redeem` is the only place a code is spent and it is one atomic step, so two people racing on the same code cannot both
get in. It runs when a NEW account is about to be created; a person who already has an account signs in without it.
This module imports no web framework and no database driver.
"""

from __future__ import annotations

import secrets
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Protocol, runtime_checkable

from split_video.accounts import IdentityClaims, SignupGate, hash_secret

INVITE_PREFIX = "svi_"
DEFAULT_INVITE_DAYS = 7
MAX_INVITE_DAYS = 90


@dataclass(frozen=True)
class InviteRecord:
    """An invite as stored. The code itself is never kept: `token_hash` is its SHA-256 and `prefix` its first characters."""

    id: str
    token_hash: str
    prefix: str  # to tell invites apart in a list
    email: str | None  # lower case; when set, only a person whose provider-verified email matches may use it
    note: str
    created_by: str  # the admin account id, or `cli:<os user>`
    created_at: float
    expires_at: float
    used_at: float | None = None
    used_by: str | None = None  # `<issuer>#<subject>` of the identity that redeemed it
    revoked_at: float | None = None

    def status(self, now: float) -> str:
        if self.revoked_at is not None:
            return "revoked"
        if self.used_at is not None:
            return "used"
        return "expired" if now >= self.expires_at else "open"


@runtime_checkable
class InviteStore(Protocol):
    def put(self, record: InviteRecord) -> None: ...

    def get(self, invite_id: str) -> InviteRecord | None: ...

    def list(self, limit: int = 200) -> list[InviteRecord]:
        """Newest first, whatever their status."""
        ...

    def revoke(self, invite_id: str, now: float) -> InviteRecord | None:
        """Revoke (idempotent; a used invite stays used) and return it, or None if there is no such invite."""
        ...

    def redeem(self, token_hash: str, email: str | None, who: str, now: float) -> InviteRecord | None:
        """Spend the invite with this hash, atomically: it must exist, be unused, unrevoked and unexpired, and, when it is
        bound to an email, `email` (the person's verified email, lower case, or None) must equal it. Returns the spent
        record, or None. Exactly one of any number of concurrent callers gets it."""
        ...


class InMemoryInviteStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: dict[str, InviteRecord] = {}

    def put(self, record: InviteRecord) -> None:
        with self._lock:
            self._records[record.id] = record

    def get(self, invite_id: str) -> InviteRecord | None:
        with self._lock:
            return self._records.get(invite_id)

    def list(self, limit: int = 200) -> list[InviteRecord]:
        with self._lock:
            return sorted(self._records.values(), key=lambda r: -r.created_at)[:limit]

    def revoke(self, invite_id: str, now: float) -> InviteRecord | None:
        with self._lock:
            record = self._records.get(invite_id)
            if record is None:
                return None
            if record.revoked_at is None and record.used_at is None:
                record = self._records[invite_id] = replace(record, revoked_at=now)
            return record

    def redeem(self, token_hash: str, email: str | None, who: str, now: float) -> InviteRecord | None:
        with self._lock:
            record = next((r for r in self._records.values() if r.token_hash == token_hash), None)
            if record is None or record.status(now) != "open" or (record.email and record.email != email):
                return None
            spent = self._records[record.id] = replace(record, used_at=now, used_by=who)
            return spent


def new_invite(
    created_by: str,
    *,
    email: str | None = None,
    days: int = DEFAULT_INVITE_DAYS,
    note: str = "",
    now: float | None = None,
) -> tuple[InviteRecord, str]:
    """A fresh invite: its record (to store) and the code (to show once). Raises `ValueError` for a bad email or lifetime."""
    if not 1 <= days <= MAX_INVITE_DAYS:
        raise ValueError(f"an invite lasts 1 to {MAX_INVITE_DAYS} days")
    email = (email or "").strip().lower() or None
    if email is not None and ("@" not in email or len(email) > 254 or any(c.isspace() for c in email)):
        raise ValueError("that does not look like an email address")
    if len(note) > 200:
        raise ValueError("a note is at most 200 characters")
    moment = time.time() if now is None else now
    code = INVITE_PREFIX + secrets.token_urlsafe(18)
    record = InviteRecord(
        id=uuid.uuid4().hex,
        token_hash=hash_secret(code),
        prefix=code[:8],
        email=email,
        note=note.strip(),
        created_by=created_by,
        created_at=moment,
        expires_at=moment + days * 86400,
    )
    return record, code


def normalise_code(code: str | None) -> str | None:
    """What a person typed or pasted, trimmed; None when empty."""
    code = (code or "").strip()
    return code or None


class InviteGate:
    """Admits whoever `inner` admits, and anyone else who presents a code that `store.redeem` accepts."""

    def __init__(self, inner: SignupGate, store: InviteStore, clock: Callable[[], float] = time.time) -> None:
        self.inner = inner
        self.store = store
        self._clock = clock

    def admits(self, claims: IdentityClaims, invite: str | None = None) -> bool:
        if self.inner.admits(claims):
            return True
        code = normalise_code(invite)
        if code is None:
            return False
        email = claims.email.lower() if claims.email and claims.email_verified else None
        return (
            self.store.redeem(hash_secret(code), email, f"{claims.issuer}#{claims.subject}", self._clock()) is not None
        )
