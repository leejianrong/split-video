"""The audit log of admin actions (SPL-242): who did what to what, and when. Append-only: there is no update or delete.

Every `admin` command and admin route writes one entry (`AdminService`, `admin.py`). Entries name accounts and
invites by id and hold counts and reasons, never a token, a key or a file's content. In Postgres the table also
refuses UPDATE and DELETE (a trigger), so the guarantee does not depend on this code.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class AuditEntry:
    at: float
    actor: str  # an admin account id, or `cli:<os user>`
    action: str  # `invite.create`, `user.suspend`, `keys.revoke`, `user.purge`, `media.takedown`, ...
    target: str  # the account, invite or content hash acted on
    details: dict[str, Any] = field(default_factory=dict)
    id: int | None = None


@runtime_checkable
class AuditLog(Protocol):
    def append(self, entry: AuditEntry) -> None: ...

    def list(self, limit: int = 100, action: str | None = None, target: str | None = None) -> list[AuditEntry]:
        """Newest first."""
        ...


class InMemoryAuditLog:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: list[AuditEntry] = []

    def append(self, entry: AuditEntry) -> None:
        with self._lock:
            self._entries.append(
                AuditEntry(entry.at, entry.actor, entry.action, entry.target, entry.details, len(self._entries) + 1)
            )

    def list(self, limit: int = 100, action: str | None = None, target: str | None = None) -> list[AuditEntry]:
        with self._lock:
            found = [
                e
                for e in self._entries
                if (action is None or e.action == action) and (target is None or e.target == target)
            ]
        return list(reversed(found))[:limit]
