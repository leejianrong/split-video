"""What an operator can do to accounts, invites and keys, with an audit entry for every action (SPL-241, SPL-242).

`AdminService` is the one implementation behind `split-video admin ...` (run on the server, with database access) and the
few admin HTTP routes (`editor/admin_routes.py`, for the invite screen). Both are thin: they build an `AdminService` with
the `actor` (an admin account id, or `cli:<os user>`) and print or return the dicts built here, so the JSON is the same.
The admin flag itself is set only through `set_admin`, which the CLI calls; no HTTP route can.

Nothing here returns a secret except `create_invite`, which returns the code once (only its hash is stored).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from split_video.accounts import Account
from split_video.audit import AuditEntry, AuditLog
from split_video.identity_service import IdentityError, IdentityService
from split_video.invites import InviteRecord, InviteStore, new_invite


class AdminError(IdentityError):
    """A refused admin action (`admin.user_not_found`, `invite.not_found`, ...; see `error_catalogue.py`)."""


def account_json(account: Account) -> dict[str, Any]:
    return {
        "id": account.id,
        "email": account.email,
        "name": account.name,
        "created_at": account.created_at,
        "suspended": account.disabled,
        "admin": account.admin,
    }


def invite_json(record: InviteRecord, now: float) -> dict[str, Any]:
    return {
        "id": record.id,
        "prefix": record.prefix,
        "email": record.email,
        "note": record.note,
        "status": record.status(now),
        "created_by": record.created_by,
        "created_at": record.created_at,
        "expires_at": record.expires_at,
        "used_at": record.used_at,
        "used_by": record.used_by,
        "revoked_at": record.revoked_at,
    }


def audit_json(entry: AuditEntry) -> dict[str, Any]:
    return {
        "id": entry.id,
        "at": entry.at,
        "actor": entry.actor,
        "action": entry.action,
        "target": entry.target,
        "details": entry.details,
    }


class AdminService:
    def __init__(
        self,
        identity: IdentityService,
        invites: InviteStore,
        audit: AuditLog,
        actor: str,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.identity = identity
        self.invites = invites
        self.audit = audit
        self.actor = actor
        self.clock = clock

    def record(self, action: str, target: str, **details: Any) -> None:
        self.audit.append(AuditEntry(self.clock(), self.actor, action, target, details))

    def account(self, account_id: str) -> Account:
        found = self.identity.store.get_account(account_id)
        if found is None:
            raise AdminError(f"no account {account_id!r}", "admin.user_not_found")
        return found

    # --- invites --------------------------------------------------------------------

    def create_invite(self, *, email: str | None = None, days: int | None = None, note: str = "") -> dict[str, Any]:
        """A new invite. The result carries `code`, which is not stored and cannot be shown again."""
        from split_video.invites import DEFAULT_INVITE_DAYS

        try:
            record, code = new_invite(
                self.actor, email=email, days=DEFAULT_INVITE_DAYS if days is None else days, note=note, now=self.clock()
            )
        except ValueError as exc:
            raise AdminError(str(exc), "request.invalid") from None
        self.invites.put(record)
        self.record("invite.create", record.id, email=record.email, expires_at=record.expires_at)
        return {**invite_json(record, self.clock()), "code": code}

    def list_invites(self) -> list[dict[str, Any]]:
        now = self.clock()
        return [invite_json(r, now) for r in self.invites.list()]

    def revoke_invite(self, invite_id: str) -> dict[str, Any]:
        record = self.invites.revoke(invite_id, self.clock())
        if record is None:
            raise AdminError(f"no invite {invite_id!r}", "invite.not_found")
        self.record("invite.revoke", record.id, status=record.status(self.clock()))
        return invite_json(record, self.clock())

    # --- accounts and keys ----------------------------------------------------------

    def list_users(self, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        return [account_json(a) for a in self.identity.store.list_accounts(limit, offset)]

    def suspend(self, account_id: str, reason: str = "") -> dict[str, Any]:
        """Lock the account out: its sessions end now and its keys and sessions are refused (403 `account.suspended`)."""
        account = self.account(account_id)
        self.identity.disable(account.id)
        self.record("user.suspend", account.id, reason=reason)
        return account_json(self.account(account.id))

    def unsuspend(self, account_id: str) -> dict[str, Any]:
        account = self.account(account_id)
        self.identity.enable(account.id)
        self.record("user.unsuspend", account.id)
        return account_json(self.account(account.id))

    def revoke_keys(self, account_id: str) -> dict[str, Any]:
        account = self.account(account_id)
        count = self.identity.store.revoke_keys_of(account.id, self.clock())
        self.record("keys.revoke", account.id, revoked=count)
        return {"account": account.id, "revoked": count}

    def set_admin(self, account_id: str, admin: bool) -> dict[str, Any]:
        account = self.account(account_id)
        self.identity.store.set_admin(account.id, admin)
        self.record("user.make_admin" if admin else "user.remove_admin", account.id)
        return account_json(self.account(account.id))

    def audit_log(self, limit: int = 100, action: str | None = None, target: str | None = None) -> list[dict[str, Any]]:
        return [audit_json(e) for e in self.audit.list(limit, action, target)]
