"""Content hashes that may not be uploaded again (takedown, SPL-242).

`admin takedown HASH` adds a SHA-256 here and removes the media with that hash for every user (`lifecycle.py`). An
upload is refused (`upload.blocked`) when the hash it announces is listed, and again when the stored file's real hash
is, so a client that lies about its hash gains nothing. Implementations: `InMemoryBlocklist`,
`postgres_lifecycle.PostgresBlocklist`.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Protocol, runtime_checkable


@dataclass(frozen=True)
class BlockedHash:
    sha256: str
    blocked_by: str
    blocked_at: float
    reason: str = ""


@runtime_checkable
class Blocklist(Protocol):
    def is_blocked(self, sha256: str) -> bool: ...

    def block(self, entry: BlockedHash) -> None:
        """Add (idempotent: the first entry for a hash stays)."""
        ...

    def list(self) -> list[BlockedHash]: ...


class InMemoryBlocklist:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, BlockedHash] = {}

    def is_blocked(self, sha256: str) -> bool:
        with self._lock:
            return sha256 in self._entries

    def block(self, entry: BlockedHash) -> None:
        with self._lock:
            self._entries.setdefault(entry.sha256, entry)

    def list(self) -> list[BlockedHash]:
        with self._lock:
            return sorted(self._entries.values(), key=lambda e: -e.blocked_at)
