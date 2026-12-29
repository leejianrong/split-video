"""The identity rules of hosted mode: sign in with a validated identity, hold a session, resolve it to a `Principal`.

The HTTP layer (`editor/auth_routes.py`, `editor/identity_auth.py`) only moves cookies and redirects; what a session
is, how long it lives, who may get an account and when an account is refused all live here, over an `IdentityStore`.
"""

from __future__ import annotations

import secrets
import time
import uuid
from collections.abc import Callable

from split_video.accounts import (
    Account,
    ClosedSignup,
    IdentityClaims,
    IdentityStore,
    SessionRecord,
    SignupGate,
    hash_secret,
)
from split_video.identity import Principal

SESSION_TTL_SECONDS = 14 * 24 * 3600


class IdentityError(Exception):
    """A refusal with a catalogue code (`error_catalogue.py`)."""

    def __init__(self, message: str, error_code: str) -> None:
        super().__init__(message)
        self.error_code = error_code


class SignupClosed(IdentityError):
    def __init__(self) -> None:
        super().__init__("this deployment is invite-only and the account has no invitation", "auth.signup_closed")


class AccountDisabled(IdentityError):
    def __init__(self) -> None:
        super().__init__("this account is disabled", "auth.account_disabled")


def principal_of(account: Account, *, credential: str, scopes: frozenset[str] | None = None) -> Principal:
    from split_video.identity import SCOPES

    return Principal(
        id=account.id,
        name=account.name or account.email,
        kind="user",
        scopes=frozenset(SCOPES) if scopes is None else scopes,
        credential=credential,
    )


class IdentityService:
    def __init__(
        self,
        store: IdentityStore,
        gate: SignupGate | None = None,
        *,
        clock: Callable[[], float] = time.time,
        session_ttl: float = SESSION_TTL_SECONDS,
    ) -> None:
        self.store = store
        self.gate = gate if gate is not None else ClosedSignup()
        self.clock = clock
        self.session_ttl = session_ttl

    # --- accounts -------------------------------------------------------------------

    def sign_in(self, claims: IdentityClaims) -> Account:
        """The account for a validated identity: an existing one (profile refreshed), or a new one if the gate admits."""
        account = self.store.find_account(claims.issuer, claims.subject)
        if account is None:
            if not self.gate.admits(claims):
                raise SignupClosed
            account = self.store.create_account(
                Account(
                    id=uuid.uuid4().hex,
                    issuer=claims.issuer,
                    subject=claims.subject,
                    email=claims.email,
                    name=claims.name,
                    created_at=self.clock(),
                )
            )
        elif (account.email, account.name) != (claims.email, claims.name):
            self.store.update_profile(account.id, claims.email, claims.name)
            account = self.store.get_account(account.id) or account
        if account.disabled:
            raise AccountDisabled
        return account

    def account(self, account_id: str) -> Account | None:
        account = self.store.get_account(account_id)
        return None if account is None or account.disabled else account

    def disable(self, account_id: str) -> None:
        """Lock an account out at once: it stays, its sessions go (keys are refused while disabled)."""
        self.store.set_disabled(account_id, True)
        self.store.delete_sessions_of(account_id)

    # --- sessions -------------------------------------------------------------------

    def start_session(self, account: Account) -> tuple[str, SessionRecord]:
        """A new session: the token (for the cookie, shown once) and its record (which holds only the hash)."""
        token = secrets.token_urlsafe(32)
        now = self.clock()
        record = SessionRecord(
            token_hash=hash_secret(token),
            account_id=account.id,
            csrf_token=secrets.token_urlsafe(24),
            created_at=now,
            expires_at=now + self.session_ttl,
        )
        self.store.put_session(record)
        return token, record

    def resolve_session(self, token: str) -> tuple[Account, SessionRecord] | None:
        record = self.store.get_session(hash_secret(token), self.clock())
        if record is None:
            return None
        account = self.account(record.account_id)
        return None if account is None else (account, record)

    def end_session(self, token: str) -> None:
        self.store.delete_session(hash_secret(token))
