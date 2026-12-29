"""What an operator can do to accounts, invites and keys, with an audit entry for every action (SPL-241, SPL-242).

`AdminService` is the one implementation behind `split-video admin ...` (run on the server, with database access) and the
few admin HTTP routes (`editor/admin_routes.py`, for the invite screen). Both are thin: they build an `AdminService` with
the `actor` (an admin account id, or `cli:<os user>`) and print or return the dicts built here, so the JSON is the same.
The admin flag itself is set only through `set_admin`, which the CLI calls; no HTTP route can.

The data commands (`purge_user`, `takedown`, `sweep`) are dry runs unless told to execute, and `confirm` must repeat the
account id or hash, so a slip of the keyboard removes nothing; they need a `Lifecycle` (`lifecycle.py`), which is only
built where the object store is configured. They are tested on fake, moto and test-database data only.

Nothing here returns a secret except `create_invite`, which returns the code once (only its hash is stored).
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import Any

from split_video.accounts import Account
from split_video.audit import AuditEntry, AuditLog
from split_video.identity_service import IdentityError, IdentityService
from split_video.invites import InviteRecord, InviteStore, new_invite
from split_video.lifecycle import Lifecycle
from split_video.quarantine import InMemoryQuarantine, Quarantine, entry_json
from split_video.reports import STATUSES, InMemoryReportStore, ReportError, ReportStore, new_report, report_json

_SHA256 = re.compile(r"[0-9a-f]{64}")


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
        lifecycle: Lifecycle | None = None,
        reports: ReportStore | None = None,
        quarantine: Quarantine | None = None,
    ) -> None:
        self.reports = reports if reports is not None else InMemoryReportStore()
        self.quarantine = quarantine if quarantine is not None else InMemoryQuarantine()
        self.lifecycle = lifecycle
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

    def reopen(self, account_id: str) -> dict[str, Any]:
        """Undo an account's closure (before its data is deleted)."""
        account = self.account(account_id)
        self.identity.store.set_closed(account.id, None)
        self.record("user.reopen", account.id)
        return account_json(self.account(account.id))

    # --- data: purge, takedown, retention ------------------------------------------------------

    def _lifecycle(self) -> Lifecycle:
        if self.lifecycle is None:
            raise AdminError("the object store is not configured", "auth.not_configured")
        return self.lifecycle

    @staticmethod
    def _confirmed(confirm: str | None, expected: str) -> bool:
        if confirm is None:
            return False
        if confirm != expected:
            raise AdminError(f"--confirm must repeat {expected!r} exactly", "admin.confirm_mismatch")
        return True

    def purge_user(self, account_id: str, confirm: str | None = None) -> dict[str, Any]:
        """Dry run by default: what deleting the account's objects, rows and the account would remove. With `confirm`
        equal to the account id it does it."""
        life, account = self._lifecycle(), self.account(account_id)
        if not self._confirmed(confirm, account.id):
            return {"dry_run": True, **life.purge_plan(account.id)}
        result = life.purge(account.id)
        self.record(
            "user.purge",
            account.id,
            **{k: v for k, v in result.items() if isinstance(v, int) and not isinstance(v, bool)},
        )
        return {"dry_run": False, **result}

    def takedown(self, sha256: str, confirm: str | None = None, reason: str = "") -> dict[str, Any]:
        """Dry run by default: which accounts hold a file with this SHA-256. With `confirm` equal to the hash it blocks
        the hash from being uploaded again and removes the media (and its derived files) for every user."""
        sha256 = sha256.strip().lower()
        if not _SHA256.fullmatch(sha256):
            raise AdminError("a content hash is 64 hexadecimal characters", "upload.invalid_hash")
        life = self._lifecycle()
        if not self._confirmed(confirm, sha256):
            return {"dry_run": True, **life.takedown_plan(sha256)}
        result = life.takedown(sha256, self.actor, reason)
        self.record(
            "media.takedown", sha256, accounts=len(result["accounts"]), objects=result["objects_deleted"], reason=reason
        )
        return {"dry_run": False, **result}

    def sweep(
        self,
        *,
        execute: bool = False,
        renders_days: int | None = None,
        derived_days: int | None = None,
        trash_days: int | None = None,
    ) -> dict[str, Any]:
        """The retention rules (renders and derived files 30 days, trash 7 days, closed accounts 30 days); a dry run
        unless `execute`."""
        from split_video.lifecycle import DERIVED_DAYS, RENDER_DAYS, TRASH_DAYS

        result = self._lifecycle().sweep(
            execute=execute,
            renders_days=RENDER_DAYS if renders_days is None else renders_days,
            derived_days=DERIVED_DAYS if derived_days is None else derived_days,
            trash_days=TRASH_DAYS if trash_days is None else trash_days,
        )
        if execute:
            self.record(
                "retention.sweep",
                "all",
                renders=result["renders"]["count"],
                derived=result["derived"]["count"],
                trash=result["trash"]["count"],
                accounts=len(result.get("purged_accounts", [])),
            )
        return result

    # --- reports and held uploads (SPL-233) ------------------------------------------------------

    def list_reports(self, status: str | None = "open", limit: int = 100) -> list[dict[str, Any]]:
        if status is not None and status not in STATUSES:
            raise AdminError(f"status must be one of {', '.join(STATUSES)} or all", "request.invalid")
        return [report_json(r, admin=True) for r in self.reports.list(status, None, limit)]

    def add_report(
        self, reason: str, details: str = "", sha256: str | None = None, media_id: str | None = None
    ) -> dict[str, Any]:
        """Record a complaint that reached the operator some other way (an email to the report address)."""
        try:
            report = new_report(self.actor, reason, details, sha256, media_id, self.clock())
        except ReportError as exc:
            raise AdminError(str(exc), exc.error_code) from None
        self.reports.add(report)
        self.record("report.add", report.id, reason=reason, sha256=report.sha256)
        return report_json(report, admin=True)

    def resolve_report(self, report_id: str, action: str, confirm: str | None = None, note: str = "") -> dict[str, Any]:
        """`action` `dismiss` closes the report. `takedown` is the SPL-242 takedown of the reported hash (blocks it and
        removes the media for every user): a dry run that shows the plan unless `confirm` repeats the hash. Either way
        the report is resolved only when something was done, and each step is in the audit log."""
        report = self.reports.get(report_id)
        if report is None:
            raise AdminError(f"no report {report_id!r}", "report.not_found")
        if report.status != "open":
            raise AdminError(f"report {report_id} is already {report.status}", "report.already_resolved")
        if action == "dismiss":
            done = self.reports.resolve(report_id, "dismissed", "dismissed", self.actor, self.clock(), note)
            self.record("report.resolve", report_id, resolution="dismissed", note=note)
            return {"dry_run": False, "report": report_json(done, admin=True)}  # type: ignore[arg-type]
        if action != "takedown":
            raise AdminError("action must be `dismiss` or `takedown`", "request.invalid")
        if not report.sha256:
            raise AdminError(f"report {report_id} names no content hash", "report.no_content_hash")
        outcome = self.takedown(report.sha256, confirm, f"report {report_id} ({report.reason}) {note}".strip())
        if outcome["dry_run"]:
            return {"dry_run": True, "report": report_json(report, admin=True), "takedown": outcome}
        done = self.reports.resolve(report_id, "resolved", "takedown", self.actor, self.clock(), note)
        self.record("report.resolve", report_id, resolution="takedown", sha256=report.sha256, note=note)
        return {"dry_run": False, "report": report_json(done, admin=True), "takedown": outcome}  # type: ignore[arg-type]

    def list_quarantine(self, status: str | None = "held") -> list[dict[str, Any]]:
        return [entry_json(e) for e in self.quarantine.list(status)]

    def delete_quarantined(self, entry_id: str, confirm: str | None = None) -> dict[str, Any]:
        """Remove a held upload's bytes for good. A dry run unless `confirm` repeats the upload id."""
        entry = self.quarantine.get(entry_id)
        if entry is None:
            raise AdminError(f"no held upload {entry_id!r}", "quarantine.not_found")
        if not self._confirmed(confirm, entry.id):
            return {"dry_run": True, **entry_json(entry)}
        if entry.status == "held":
            self._lifecycle().media_for(entry.tenant).delete(entry.held_id)
            self.quarantine.set_status(entry.id, "deleted")
            self.record("quarantine.delete", entry.id, account=entry.tenant, sha256=entry.sha256, bytes=entry.size)
        done = self.quarantine.get(entry.id)
        return {"dry_run": False, **entry_json(done)}  # type: ignore[arg-type]

    def audit_log(self, limit: int = 100, action: str | None = None, target: str | None = None) -> list[dict[str, Any]]:
        return [audit_json(e) for e in self.audit.list(limit, action, target)]
