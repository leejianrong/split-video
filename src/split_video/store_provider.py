"""The stores to use for a given principal.

Routes ask a `StoreProvider` for the `ProjectStore` and `MediaStore` of the principal making the
request instead of holding one global pair. Local mode uses `SharedStoreProvider`: the same two
stores for everyone (there is only one user). A hosted deployment supplies a provider that
returns per-user (or per-tenant) stores: `TenantStoreProvider`.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Protocol, runtime_checkable

from split_video.identity import Principal
from split_video.media_store import MediaStore
from split_video.store import ProjectStore


@runtime_checkable
class StoreProvider(Protocol):
    def project_store(self, principal: Principal) -> ProjectStore: ...

    def media_store(self, principal: Principal) -> MediaStore: ...


class SharedStoreProvider:
    """The same stores for every principal."""

    def __init__(self, store: ProjectStore, media: MediaStore) -> None:
        self._store = store
        self._media = media

    def project_store(self, principal: Principal) -> ProjectStore:
        return self._store

    def media_store(self, principal: Principal) -> MediaStore:
        return self._media


class TenantStoreProvider:
    """One pair of stores per principal, built by the factories from the principal's id (the tenant).

    Hosted mode builds `PostgresProjectStore(pool, tenant)` and an `S3MediaStore` under the tenant's own prefix, so a
    store physically cannot name another tenant's project or object; the routes never pass an owner around. The id
    is the only input: callers must give it a principal the authenticator vouched for."""

    def __init__(
        self, project_factory: Callable[[str], ProjectStore], media_factory: Callable[[str], MediaStore]
    ) -> None:
        self._project_factory = project_factory
        self._media_factory = media_factory
        self._lock = threading.Lock()
        self._projects: dict[str, ProjectStore] = {}
        self._media: dict[str, MediaStore] = {}

    def project_store(self, principal: Principal) -> ProjectStore:
        with self._lock:
            if principal.id not in self._projects:
                self._projects[principal.id] = self._project_factory(principal.id)
            return self._projects[principal.id]

    def media_store(self, principal: Principal) -> MediaStore:
        with self._lock:
            if principal.id not in self._media:
                self._media[principal.id] = self._media_factory(principal.id)
            return self._media[principal.id]
