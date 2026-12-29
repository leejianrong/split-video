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
    DeviceRecord,
    IdentityClaims,
    IdentityStore,
    KeyRecord,
    OpenSignup,
    SessionRecord,
    SignupGate,
    hash_secret,
)
from split_video.identity import SCOPES, Principal
from split_video.invites import InviteGate

SESSION_TTL_SECONDS = 14 * 24 * 3600
KEY_PREFIX = "svk_"
DEFAULT_KEY_DAYS = 90
MAX_KEY_DAYS = 365
MAX_ACTIVE_KEYS = 50
KEY_TOUCH_SECONDS = 60.0  # `last_used_at` is written at most this often per key, so reads do not turn into writes
DEVICE_TTL_SECONDS = 600
DEVICE_INTERVAL_SECONDS = 5
USER_CODE_ALPHABET = "BCDFGHJKLMNPQRSTVWXZ"  # no vowels (no words) and no look-alike digits


class IdentityError(Exception):
    """A refusal with a catalogue code (`error_catalogue.py`)."""

    def __init__(self, message: str, error_code: str, **details: object) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.details = details


class SignupClosed(IdentityError):
    def __init__(self) -> None:
        super().__init__("this deployment is invite-only and the account has no invitation", "auth.signup_closed")


class AccountSuspended(IdentityError):
    """The credential is genuine but its account was suspended by an operator: 403 on every route and MCP call."""

    def __init__(self) -> None:
        super().__init__("this account is suspended", "account.suspended")


class AccountClosed(IdentityError):
    """The owner closed the account; it is refused until an operator reopens it, and its data goes after 30 days."""

    def __init__(self) -> None:
        super().__init__("this account was closed", "account.closed")


class InviteInvalid(IdentityError):
    """The invite code is unknown, already used, expired, revoked, or bound to another email (one answer for all of
    them, so a wrong code teaches nothing)."""

    def __init__(self) -> None:
        super().__init__("that invite code is not valid", "invite.invalid")


class DeviceError(Exception):
    """An RFC 8628 token-endpoint refusal; `error` is the standard name (authorization_pending, slow_down, ...)."""

    def __init__(self, error: str) -> None:
        super().__init__(error)
        self.error = error


def normalise_user_code(value: str) -> str:
    return "".join(c for c in value.upper() if c.isalnum())


def _refuse_if_unusable(account: Account) -> None:
    if account.closed_at is not None:
        raise AccountClosed
    if account.disabled:
        raise AccountSuspended


def principal_of(
    account: Account, *, credential: str, scopes: frozenset[str] | None = None, key_id: str = ""
) -> Principal:
    return Principal(
        id=account.id,
        name=account.name or account.email,
        kind="user",
        scopes=frozenset(SCOPES) if scopes is None else scopes,
        credential=credential,
        key_id=key_id,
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

    def signup_mode(self) -> str:
        """`invite` (a code is accepted), `open` (the provider is the gate) or `closed` (allow-list or nobody)."""
        if isinstance(self.gate, InviteGate):
            return "invite"
        return "open" if isinstance(self.gate, OpenSignup) else "closed"

    def sign_in(self, claims: IdentityClaims, invite: str | None = None) -> Account:
        """The account for a validated identity: an existing one (profile refreshed), or a new one if the gate admits
        (`invite` is the code the person presented, spent only when a new account is made)."""
        account = self.store.find_account(claims.issuer, claims.subject)
        if account is None:
            if not self.gate.admits(claims, invite):
                raise InviteInvalid if invite and invite.strip() and self.signup_mode() == "invite" else SignupClosed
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
        _refuse_if_unusable(account)
        return account

    def account(self, account_id: str) -> Account | None:
        account = self.store.get_account(account_id)
        return None if account is None or account.disabled or account.closed_at is not None else account

    def disable(self, account_id: str) -> None:
        """Suspend an account at once. Its sessions and keys are kept but refused with 403 `account.suspended` (so a
        browser sees why, not a bare sign-in), and work again if the suspension is lifted."""
        self.store.set_disabled(account_id, True)

    def close_account(self, account: Account) -> None:
        """The owner closes their account: sessions and keys end now, every credential is refused (403
        `account.closed`), and the sweep deletes the data 30 days later (`lifecycle.py`) unless an operator reopens it."""
        self.store.set_closed(account.id, self.clock())
        self.store.revoke_keys_of(account.id, self.clock())
        self.store.delete_sessions_of(account.id)

    def enable(self, account_id: str) -> None:
        self.store.set_disabled(account_id, False)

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
        account = self._active(record.account_id)
        return None if account is None else (account, record)

    def _active(self, account_id: str) -> Account | None:
        """The account behind a genuine credential; raises `AccountSuspended` if an operator suspended it."""
        account = self.store.get_account(account_id)
        if account is not None:
            _refuse_if_unusable(account)
        return account

    def end_session(self, token: str) -> None:
        self.store.delete_session(hash_secret(token))

    # --- API keys -------------------------------------------------------------------

    def create_key(
        self, account: Account, name: str, scopes: list[str], days: int = DEFAULT_KEY_DAYS
    ) -> tuple[KeyRecord, str]:
        """A new key for `account`: its record and the secret, which is returned only here and never stored."""
        name = name.strip()
        chosen = tuple(sorted(set(scopes)))
        if not name or len(name) > 80:
            raise IdentityError("a key needs a name of 1 to 80 characters", "auth.invalid_key")
        if not chosen or not set(chosen) <= set(SCOPES):
            raise IdentityError(f"scopes must be a non-empty subset of {list(SCOPES)}", "auth.invalid_key")
        if not 1 <= days <= MAX_KEY_DAYS:
            raise IdentityError(f"a key lasts 1 to {MAX_KEY_DAYS} days", "auth.invalid_key")
        now = self.clock()
        if self.store.count_usable_keys(account.id, now) >= MAX_ACTIVE_KEYS:
            raise IdentityError(f"at most {MAX_ACTIVE_KEYS} active keys per account", "auth.invalid_key")
        secret = f"{KEY_PREFIX}{secrets.token_hex(4)}_{secrets.token_urlsafe(32)}"
        record = KeyRecord(
            id=uuid.uuid4().hex,
            account_id=account.id,
            name=name,
            prefix=secret[:12],
            key_hash=hash_secret(secret),
            scopes=chosen,
            created_at=now,
            expires_at=now + days * 86400,
        )
        self.store.put_key(record)
        return record, secret

    def list_keys(self, account: Account) -> list[KeyRecord]:
        return self.store.list_keys(account.id)

    def revoke_key(self, account: Account, key_id: str) -> KeyRecord:
        """Revoke one of the account's own keys; another account's key id is simply unknown (404 upstream)."""
        record = self.store.revoke_key(account.id, key_id, self.clock())
        if record is None:
            raise IdentityError("unknown key", "auth.key_not_found")
        return record

    def resolve_key(self, secret: str) -> tuple[Account, KeyRecord] | None:
        if not secret.startswith(KEY_PREFIX):
            return None
        record = self.store.get_key_by_hash(hash_secret(secret))
        now = self.clock()
        if record is None or not record.usable(now):
            return None
        account = self._active(record.account_id)
        if account is None:
            return None
        if record.last_used_at is None or now - record.last_used_at >= KEY_TOUCH_SECONDS:
            self.store.touch_key(record.id, now)
        return account, record

    def principal_for_key(self, secret: str) -> Principal | None:
        """The principal a bearer API key stands for, or None. Shared by the HTTP API and the MCP server (`mcp_hosted.py`)."""
        found = self.resolve_key(secret)
        if found is None:
            return None
        account, record = found
        return principal_of(account, credential="key", scopes=frozenset(record.scopes), key_id=record.id)

    # --- device authorization (RFC 8628) -------------------------------------------

    def start_device(self, name: str, scopes: list[str]) -> tuple[str, DeviceRecord]:
        """Begin a device authorization for a CLI: the device code (secret, returned once) and the record to show
        (`user_code` is what the person types or confirms in the browser)."""
        chosen = tuple(sorted(set(scopes))) or tuple(sorted(SCOPES))
        if not set(chosen) <= set(SCOPES):
            raise IdentityError(f"scopes must be a subset of {list(SCOPES)}", "auth.invalid_key")
        device_code = secrets.token_urlsafe(32)
        now = self.clock()
        record = DeviceRecord(
            device_hash=hash_secret(device_code),
            user_code="".join(secrets.choice(USER_CODE_ALPHABET) for _ in range(8)),
            name=(name.strip() or "command line")[:80],
            scopes=chosen,
            status="pending",
            created_at=now,
            expires_at=now + DEVICE_TTL_SECONDS,
            interval=DEVICE_INTERVAL_SECONDS,
        )
        self.store.put_device(record)
        return device_code, record

    def device_for_code(self, user_code: str) -> DeviceRecord | None:
        return self.store.find_device(normalise_user_code(user_code), self.clock())

    def decide_device(self, account: Account, user_code: str, approve: bool) -> bool:
        return self.store.decide_device(normalise_user_code(user_code), account.id, approve, self.clock())

    def poll_device(self, device_code: str) -> tuple[KeyRecord, str]:
        """The CLI asks whether the person approved. Returns a freshly minted key, once; otherwise raises
        `DeviceError` with the RFC 8628 error name."""
        device_hash = hash_secret(device_code)
        device = self.store.get_device(device_hash)
        now = self.clock()
        if device is None or device.status == "consumed":
            raise DeviceError("invalid_grant")
        if device.expires_at <= now:
            raise DeviceError("expired_token")
        if device.last_poll_at is not None and now - device.last_poll_at < device.interval:
            self.store.record_poll(device_hash, now, device.interval + 5)  # polling too fast costs 5 more seconds
            raise DeviceError("slow_down")
        self.store.record_poll(device_hash, now, device.interval)
        if device.status == "denied":
            raise DeviceError("access_denied")
        if device.status == "pending":
            raise DeviceError("authorization_pending")
        spent = self.store.consume_device(device_hash, now)
        account = self.account(spent.account_id) if spent is not None and spent.account_id else None
        if spent is None or account is None:
            raise DeviceError("invalid_grant")
        return self.create_key(account, f"CLI: {spent.name}", list(spent.scopes))
