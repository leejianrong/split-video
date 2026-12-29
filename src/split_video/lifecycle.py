"""The data lifecycle of a hosted account: export, retention, closure, purge and takedown (SPL-215, SPL-242).

Everything destructive here **plans first**: `sweep`, `purge` and `takedown` return what they would remove and only remove
it when told to (`execute=True`; on the CLI the default is a dry run and `--confirm` carries the id or hash). Each
works through the stores (`ListingMediaStore` for objects, `TenantData` for database rows), never a path, and is tested on
fake and test-database data only.

- `export_manifest(...)`: the user's projects, unchanged, in the sidecar format (`split-video db export` writes the
  same documents as files), and every original and render with a presigned download link. Derived files (proxies,
  thumbnails, caches) are left out: they are rebuilt from the originals.
- `sweep(...)`: renders older than 30 days, derived files not written for 30 days (the object store records no reads, so
  "unused" means "not rebuilt or rewritten"; they are rebuilt on demand), and accounts closed 30 days ago
  (docs/hosted/capacity-model.md).
- `purge(account)`: all of one account's objects and rows, and the account.
- `takedown(sha256)`: block a content hash and remove its media (and derived files, and unfinished uploads) for all users.
"""

from __future__ import annotations

import json
import posixpath
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from split_video.accounts import Account, IdentityStore
from split_video.blocklist import BlockedHash, Blocklist
from split_video.local_media_store import CACHE_DIR_NAME
from split_video.local_store import sidecar_filename
from split_video.media_store import (
    ListingMediaStore,
    MediaError,
    MediaStore,
    MultipartMediaStore,
    PresigningMediaStore,
    StoredObject,
)
from split_video.project_documents import ProjectDocument
from split_video.resumable_upload import STATE_DIR
from split_video.service_areas import is_service_area

RENDER_DAYS = 30
TRASH_DAYS = 7  # `trash.TRASH_DAYS`; not imported here (trash.py needs the asset table, lifecycle does not)
DERIVED_DAYS = 30
CLOSED_DAYS = 30
SAMPLE = 50  # how many items a dry run lists
EXPORT_LINK_SECONDS = 3600
_PAGE = 500


@dataclass(frozen=True)
class RenderRecord:
    tenant: str
    media_id: str
    finished_at: float


@dataclass(frozen=True)
class TrashRecord:
    tenant: str
    id: str
    kind: str
    name: str
    deleted_at: float
    size: int = 0
    held_id: str | None = None  # the file of a trashed asset, which the sweep deletes with the row


@runtime_checkable
class TenantData(Protocol):
    """A tenant's database rows (projects, jobs) and the finished renders on record."""

    def counts(self, tenant: str) -> dict[str, int]: ...

    def delete(self, tenant: str) -> dict[str, int]: ...

    def expired_renders(self, before: float) -> list[RenderRecord]:
        """Done render jobs finished before `before`, with the media id each one wrote."""
        ...

    def expired_trash(self, before: float) -> list[TrashRecord]:
        """Trash items deleted before `before` (7 days ago for the retention rule)."""
        ...

    def delete_trash(self, tenant: str, item_id: str) -> None: ...


class LifecycleError(MediaError):
    def __init__(self, message: str, error_code: str, **details: Any) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.details = details


def is_derived(media_id: str) -> bool:
    return f"{CACHE_DIR_NAME}/" in f"/{media_id}"


def is_state(media_id: str) -> bool:
    return media_id.startswith(f"{STATE_DIR}/")


def is_hidden(media_id: str) -> bool:
    """The service's own objects (upload state, held uploads, trash): never exported or served (`service_areas.py`)."""
    return is_service_area(media_id)


def _bytes(objects: list[StoredObject]) -> int:
    return sum(o.size for o in objects)


def export_manifest(
    media: MediaStore,
    account_id: str,
    project_documents: Iterable[ProjectDocument],
    expires_in: int = EXPORT_LINK_SECONDS,
    now: float | None = None,
) -> dict[str, Any]:
    """The account's data as one JSON: `projects` (each the sidecar file's `filename`, its `document` unchanged and the
    undo `history`) and `media` (originals and renders, each with a presigned `url` that works for `expires_in` seconds).
    Derived files and upload state are left out."""
    if not isinstance(media, ListingMediaStore):
        raise LifecycleError("this store cannot list its objects", "request.invalid")
    if not 1 <= expires_in <= EXPORT_LINK_SECONDS:
        raise ValueError(f"expires_in must be between 1 and {EXPORT_LINK_SECONDS} seconds")
    files = []
    for obj in sorted(media.iter_objects(), key=lambda o: o.media_id):
        if is_derived(obj.media_id) or is_hidden(obj.media_id):
            continue
        entry: dict[str, Any] = {"media_id": obj.media_id, "size": obj.size, "modified": obj.modified}
        if isinstance(media, PresigningMediaStore):
            name = posixpath.basename(obj.media_id)
            entry["url"] = media.presign_get(obj.media_id, expires_in, content_disposition=_attachment(name)).url
        files.append(entry)
    projects = [
        {
            "kind": d.kind,
            "project_id": d.project_id,
            "filename": sidecar_filename(d),
            "document": d.data,
            "history": d.history,
        }
        for d in project_documents
    ]
    return {
        "account": account_id,
        "generated_at": time.time() if now is None else now,
        "expires_in": expires_in,
        "projects": projects,
        "media": files,
        "media_bytes": sum(f["size"] for f in files),
        "note": "Project documents are the sidecar files, unchanged. Download links expire; ask again for fresh ones.",
    }


class Lifecycle:
    def __init__(
        self,
        identity: IdentityStore,
        data: TenantData,
        media_for: Callable[[str], MediaStore],
        blocklist: Blocklist,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.identity = identity
        self.data = data
        self.media_for = media_for
        self.blocklist = blocklist
        self.clock = clock

    def _listing(self, tenant: str) -> ListingMediaStore:
        media = self.media_for(tenant)
        if not isinstance(media, ListingMediaStore):
            raise LifecycleError("this store cannot list its objects", "request.invalid")
        return media

    def _accounts(self) -> Iterator[Account]:
        offset = 0
        while page := self.identity.list_accounts(_PAGE, offset):
            yield from page
            offset += _PAGE

    # --- purge ----------------------------------------------------------------------------------

    def purge_plan(self, account_id: str) -> dict[str, Any]:
        media = self._listing(account_id)
        objects = list(media.iter_objects())
        return {
            "account": account_id,
            "objects": len(objects),
            "bytes": _bytes(objects),
            **{f"db_{k}": v for k, v in self.data.counts(account_id).items()},
        }

    def purge(self, account_id: str) -> dict[str, Any]:
        """Delete the account's objects, rows and the account itself (sessions, keys and usage go with it). Suspends the
        account first so nothing new arrives while it runs."""
        plan = self.purge_plan(account_id)
        self.identity.set_disabled(account_id, True)
        deleted = self._listing(account_id).delete_all()
        rows = self.data.delete(account_id)
        self.identity.delete_account(account_id)
        return {**plan, "deleted": True, "objects_deleted": deleted, **{f"db_{k}_deleted": v for k, v in rows.items()}}

    # --- takedown -------------------------------------------------------------------------------

    def _holdings(self, sha256: str) -> list[tuple[str, dict[str, Any], list[StoredObject]]]:
        """(tenant, the upload record, the objects to remove) for every account that holds a file with this hash."""
        found = []
        for account in self._accounts():
            media = self._listing(account.id)
            records = []
            for obj in media.iter_objects():
                if not is_state(obj.media_id):
                    continue
                try:
                    with media.open_read(obj.media_id) as f:
                        record = json.loads(f.read())
                except (OSError, ValueError, MediaError):
                    continue
                if isinstance(record, dict) and record.get("sha256") == sha256:
                    records.append((obj, record))
            if not records:
                continue
            doomed: dict[str, StoredObject] = {}
            everything = {o.media_id: o for o in media.iter_objects()}
            for state_obj, record in records:
                doomed[state_obj.media_id] = state_obj
                media_id = record.get("media_id")
                if media_id in everything:
                    doomed[media_id] = everything[media_id]
                    folder, name = posixpath.split(media_id)
                    prefix = posixpath.join(folder, CACHE_DIR_NAME, name + ".")
                    for key, obj in everything.items():
                        if key.startswith(prefix):
                            doomed[key] = obj
            found.append((account.id, records[0][1], list(doomed.values())))
        return found

    def takedown_plan(self, sha256: str) -> dict[str, Any]:
        holdings = self._holdings(sha256)
        return {
            "sha256": sha256,
            "already_blocked": self.blocklist.is_blocked(sha256),
            "accounts": [t for t, _, _ in holdings],
            "objects": sum(len(o) for _, _, o in holdings),
            "bytes": sum(_bytes(o) for _, _, o in holdings),
        }

    def takedown(self, sha256: str, by: str, reason: str = "") -> dict[str, Any]:
        """Block the hash first (so nothing can come back while this runs), then remove it everywhere, aborting any
        unfinished upload of it."""
        self.blocklist.block(BlockedHash(sha256, by, self.clock(), reason))
        holdings = self._holdings(sha256)
        removed = 0
        for tenant, _, objects in holdings:
            media = self.media_for(tenant)
            for state_obj in (o for o in objects if is_state(o.media_id)):
                try:
                    with media.open_read(state_obj.media_id) as f:
                        record = json.loads(f.read())
                except (OSError, ValueError, MediaError):
                    record = {}
                if record.get("status") == "uploading" and isinstance(media, MultipartMediaStore):
                    media.multipart_abort(record["media_id"], record["token"])
            for obj in objects:
                media.delete(obj.media_id)
                removed += 1
        return {
            "sha256": sha256,
            "blocked": True,
            "accounts": [t for t, _, _ in holdings],
            "objects_deleted": removed,
            "bytes": sum(_bytes(o) for _, _, o in holdings),
        }

    # --- retention ------------------------------------------------------------------------------

    def sweep(
        self,
        *,
        execute: bool = False,
        renders_days: int = RENDER_DAYS,
        derived_days: int = DERIVED_DAYS,
        closed_days: int = CLOSED_DAYS,
        trash_days: int = TRASH_DAYS,
    ) -> dict[str, Any]:
        """Apply the retention rules, or with `execute=False` (the default) only report what they would remove."""
        now = self.clock()
        cut = {
            k: now - d * 86400
            for k, d in (
                ("renders", renders_days),
                ("derived", derived_days),
                ("closed", closed_days),
                ("trash", trash_days),
            )
        }
        closed = self.identity.list_closed(cut["closed"])
        closed_ids = {a.id for a in closed}

        renders: list[tuple[str, StoredObject]] = []
        for record in self.data.expired_renders(cut["renders"]):
            if record.tenant in closed_ids:
                continue  # the whole account goes below
            media = self.media_for(record.tenant)
            try:
                if media.is_file(record.media_id):
                    renders.append(
                        (
                            record.tenant,
                            StoredObject(record.media_id, media.stat(record.media_id).size, record.finished_at),
                        )
                    )
            except MediaError:
                continue

        derived: list[tuple[str, StoredObject]] = []
        for account in self._accounts():
            if account.id in closed_ids:
                continue
            for obj in self._listing(account.id).iter_objects():
                if is_derived(obj.media_id) and obj.modified < cut["derived"]:
                    derived.append((account.id, obj))

        trash = [r for r in self.data.expired_trash(cut["trash"]) if r.tenant not in closed_ids]
        report: dict[str, Any] = {
            "dry_run": not execute,
            "cutoffs": {k: v for k, v in cut.items()},
            "renders": _section(renders),
            "derived": _section(derived),
            "trash": {
                "count": len(trash),
                "bytes": sum(r.size for r in trash),
                "items": [
                    {"account": r.tenant, "id": r.id, "kind": r.kind, "name": r.name, "size": r.size}
                    for r in trash[:SAMPLE]
                ],
            },
            "closed_accounts": {"count": len(closed), "accounts": [a.id for a in closed][:SAMPLE]},
        }
        if execute:
            for tenant, obj in renders + derived:
                self.media_for(tenant).delete(obj.media_id)
            for record in trash:
                if record.held_id:
                    self.media_for(record.tenant).delete(record.held_id)
                self.data.delete_trash(record.tenant, record.id)
            report["purged_accounts"] = [self.purge(a.id)["account"] for a in closed]
        return report


def _section(items: list[tuple[str, StoredObject]]) -> dict[str, Any]:
    return {
        "count": len(items),
        "bytes": sum(o.size for _, o in items),
        "items": [{"account": t, "media_id": o.media_id, "size": o.size} for t, o in items[:SAMPLE]],
    }


def _attachment(name: str) -> str:
    safe = "".join(c if c.isalnum() or c in " ._-" else "_" for c in name) or "download"
    return f'attachment; filename="{safe}"'
