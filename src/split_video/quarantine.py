"""Uploads held back by a failed content scan (SPL-233).

When the scanner says `infected` the file is copied to `.split-video-quarantine/<upload_id>/<name>` in the owner's
prefix, the original and the upload record are deleted, and one `QuarantineEntry` is recorded here for the operator
(`split-video admin quarantine list`). The held copy is never served, listed, exported or downloadable: the media
routes and the export refuse that area (`lifecycle.is_hidden`), the user's asset table never sees it, and it still
counts against their storage until an operator deletes it (`admin quarantine delete`). Implementations:
`InMemoryQuarantine`, `postgres_safety.PostgresQuarantine`.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, replace
from typing import Protocol, runtime_checkable

from split_video.service_areas import QUARANTINE_DIR  # noqa: F401  (the area the held copies live in)


@dataclass(frozen=True)
class QuarantineEntry:
    id: str  # the upload id
    tenant: str  # the owning account
    name: str
    held_id: str  # where the copy is, inside the tenant's store
    sha256: str
    size: int
    scanner: str
    detail: str
    created_at: float
    status: str = "held"  # `held`, or `deleted` once an operator removed the copy


@runtime_checkable
class Quarantine(Protocol):
    def add(self, entry: QuarantineEntry) -> None: ...

    def get(self, entry_id: str) -> QuarantineEntry | None: ...

    def list(self, status: str | None = "held") -> list[QuarantineEntry]:
        """Newest first; `status` None lists all."""
        ...

    def set_status(self, entry_id: str, status: str) -> QuarantineEntry | None: ...


class InMemoryQuarantine:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, QuarantineEntry] = {}

    def add(self, entry: QuarantineEntry) -> None:
        with self._lock:
            self._entries[entry.id] = entry

    def get(self, entry_id: str) -> QuarantineEntry | None:
        with self._lock:
            return self._entries.get(entry_id)

    def list(self, status: str | None = "held") -> list[QuarantineEntry]:
        with self._lock:
            found = [e for e in self._entries.values() if status is None or e.status == status]
        return sorted(found, key=lambda e: -e.created_at)

    def set_status(self, entry_id: str, status: str) -> QuarantineEntry | None:
        with self._lock:
            entry = self._entries.get(entry_id)
            if entry is None:
                return None
            self._entries[entry_id] = entry = replace(entry, status=status)
            return entry


def entry_json(entry: QuarantineEntry) -> dict[str, object]:
    return {
        "id": entry.id,
        "account": entry.tenant,
        "name": entry.name,
        "sha256": entry.sha256,
        "size": entry.size,
        "scanner": entry.scanner,
        "detail": entry.detail,
        "created_at": entry.created_at,
        "status": entry.status,
    }
