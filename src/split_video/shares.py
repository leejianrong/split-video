"""Share links: open one project to someone without an account, for a while (SPL-223, docs/hosted/sharing.md).

An owner makes a link for one of their projects with a role (`view` or `edit`) and a lifetime (default 7 days, at most 90).
The token is shown once; only its SHA-256 is stored, like an API key or an invite. Presenting it as
`Authorization: Bearer svs_...` makes the request a `Principal` with `credential="share"` that is the owner's tenant but
may only reach the `/api/v1/share/*` routes, which see that one project (`editor/share_routes.py`, enforced in
`editor/auth.py`). A link stops working when it expires, is revoked, or its owner is suspended or closed.

The HTTP routes, MCP tools and CLI return the dicts built here, so the JSON is the same everywhere. This module imports
no web framework and no database driver.
"""

from __future__ import annotations

import secrets
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, Protocol, runtime_checkable

from split_video.accounts import hash_secret
from split_video.identity import Principal
from split_video.identity_service import IdentityError, IdentityService
from split_video.store import ProjectStore
from split_video.timeline import Project, ProjectNotFoundError

SHARE_PREFIX = "svs_"
ROLES = ("view", "edit")
DEFAULT_SHARE_DAYS = 7
MAX_SHARE_DAYS = 90
MAX_ACTIVE_PER_PROJECT = 20
# Ops that would bring a recording the project does not already use into reach of a link holder.
OPS_REFUSED_FOR_LINKS = frozenset({"add_clip"})


class ShareError(IdentityError):
    """A refused share action (`share.invalid`, `share.not_found`, `share.op_not_allowed`; see `error_catalogue.py`)."""


@dataclass(frozen=True)
class ShareRecord:
    """A link as stored. The token is never kept: `token_hash` is its SHA-256 and `prefix` its first characters."""

    id: str
    token_hash: str
    prefix: str  # to tell links apart in a list
    owner: str  # the account id (the tenant)
    project: str
    role: str
    created_at: float
    expires_at: float
    revoked_at: float | None = None

    def status(self, now: float) -> str:
        if self.revoked_at is not None:
            return "revoked"
        return "expired" if now >= self.expires_at else "active"


@runtime_checkable
class ShareStore(Protocol):
    def put(self, record: ShareRecord) -> None: ...

    def find(self, token_hash: str) -> ShareRecord | None: ...

    def list(self, owner: str, project: str) -> list[ShareRecord]:
        """Newest first, whatever their status."""
        ...

    def revoke(self, owner: str, project: str, share_id: str, now: float) -> ShareRecord | None:
        """Revoke (idempotent) and return the link, or None if `owner` has no such link on `project`."""
        ...


class InMemoryShareStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: dict[str, ShareRecord] = {}

    def put(self, record: ShareRecord) -> None:
        with self._lock:
            self._records[record.id] = record

    def find(self, token_hash: str) -> ShareRecord | None:
        with self._lock:
            return next((r for r in self._records.values() if r.token_hash == token_hash), None)

    def list(self, owner: str, project: str) -> list[ShareRecord]:
        with self._lock:
            mine = [r for r in self._records.values() if r.owner == owner and r.project == project]
        return sorted(mine, key=lambda r: -r.created_at)

    def revoke(self, owner: str, project: str, share_id: str, now: float) -> ShareRecord | None:
        with self._lock:
            record = self._records.get(share_id)
            if record is None or record.owner != owner or record.project != project:
                return None
            if record.revoked_at is None:
                record = self._records[share_id] = replace(record, revoked_at=now)
            return record


def share_json(record: ShareRecord, now: float) -> dict[str, Any]:
    return {
        "id": record.id,
        "project": record.project,
        "role": record.role,
        "prefix": record.prefix,
        "status": record.status(now),
        "created_at": record.created_at,
        "expires_at": record.expires_at,
        "revoked_at": record.revoked_at,
    }


class ShareService:
    def __init__(self, store: ShareStore, identity: IdentityService, clock: Callable[[], float] = time.time) -> None:
        self.store = store
        self.identity = identity
        self.clock = clock

    def create(
        self, owner: str, projects: ProjectStore, project: str, role: str = "view", days: int = DEFAULT_SHARE_DAYS
    ) -> dict[str, Any]:
        """A new link for `owner`'s `project`: the listing fields plus `token`, which is returned only here."""
        if role not in ROLES:
            raise ShareError(f"role must be one of {list(ROLES)}", "share.invalid")
        if not 1 <= days <= MAX_SHARE_DAYS:
            raise ShareError(f"a link lasts 1 to {MAX_SHARE_DAYS} days", "share.invalid")
        self._require_project(projects, project)
        now = self.clock()
        if sum(r.status(now) == "active" for r in self.store.list(owner, project)) >= MAX_ACTIVE_PER_PROJECT:
            raise ShareError(f"at most {MAX_ACTIVE_PER_PROJECT} active links per project", "share.invalid")
        token = SHARE_PREFIX + secrets.token_urlsafe(24)
        record = ShareRecord(
            id=uuid.uuid4().hex,
            token_hash=hash_secret(token),
            prefix=token[:8],
            owner=owner,
            project=project,
            role=role,
            created_at=now,
            expires_at=now + days * 86400,
        )
        self.store.put(record)
        return {**share_json(record, now), "token": token}

    def list(self, owner: str, projects: ProjectStore, project: str) -> dict[str, Any]:
        self._require_project(projects, project)
        now = self.clock()
        return {"shares": [share_json(r, now) for r in self.store.list(owner, project)]}

    def revoke(self, owner: str, projects: ProjectStore, project: str, share_id: str) -> dict[str, Any]:
        self._require_project(projects, project)
        record = self.store.revoke(owner, project, share_id, self.clock())
        if record is None:
            raise ShareError("unknown share link", "share.not_found")
        return share_json(record, self.clock())

    def principal_for(self, token: str) -> Principal | None:
        """The principal a bearer link token stands for, or None (unknown, expired, revoked, or its owner is
        suspended or closed). It is the owner's tenant, confined to one project by `editor/auth.py`."""
        if not token.startswith(SHARE_PREFIX):
            return None
        record = self.store.find(hash_secret(token))
        if record is None or record.status(self.clock()) != "active":
            return None
        if self.identity.account(record.owner) is None:
            return None
        return Principal(
            id=record.owner,
            name="Shared link",
            kind="user",
            scopes=frozenset({"read", "write"} if record.role == "edit" else {"read"}),
            credential="share",
            share_id=record.id,
            share_project=record.project,
        )

    @staticmethod
    def _require_project(projects: ProjectStore, project: str) -> None:
        if not projects.timeline_exists(project):
            raise ProjectNotFoundError(f"no project named {project!r}")


def refuse_ops_outside_project(ops_doc: Any) -> None:
    """An edit link may rearrange and trim the shared project but not add recordings from the owner's library."""
    ops = ops_doc.get("ops") if isinstance(ops_doc, dict) else None
    for op in ops if isinstance(ops, list) else []:
        name = op.get("op") if isinstance(op, dict) else None
        if name in OPS_REFUSED_FOR_LINKS:
            raise ShareError(f"a share link cannot use `{name}`", "share.op_not_allowed", op=name)


def asset_ids_of(project: Project) -> set[str]:
    return {c.asset for t in project.tracks for c in t.clips if c.kind == "media" and c.asset}
