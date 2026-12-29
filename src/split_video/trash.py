"""Trash and undo for deleted projects and assets (SPL-244, docs/hosted/trash.md). Hosted mode.

Deleting a project or an asset never removes data at once: it moves to the trash for `TRASH_DAYS` (7) days and can be
restored until then (`restore`); `admin sweep` removes what is older (`lifecycle.py`). A trashed item is hidden from every
list, and a trashed asset's file stays in the owner's prefix under `.split-video-trash/<item id>/` (never served, see
`service_areas.py`), so it **still counts against the storage quota** until it is purged. The owner may also empty an item
early (`purge`), which is the one way to free the room before the 7 days are up.

- A project goes to `sv_trash` with its document, undo log and revision, and comes back unchanged (`ProjectStore`
  capability `TrashingProjectStore`; Postgres and in-memory stores have it).
- An asset's file is moved (`MovableMediaStore.move`: a server-side copy on S3, no download) and its row leaves the asset
  table; restoring moves the file back (to a free name if the old one was taken) and registers it again, which gives the
  same content-derived asset id, so timelines that used it link up again. A project that uses a trashed asset keeps its
  clips; they are "unlinked" until the asset is restored.

The same JSON comes from the HTTP routes (`editor/trash_routes.py`), the MCP tools and `split-video trash`. Local
workspaces have no trash: nothing here is reachable there (`trash.unsupported_backend`, 501) and the editor does not delete.
"""

from __future__ import annotations

import posixpath
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from split_video import assets, media_import
from split_video.media_import import ImportError_
from split_video.media_store import MediaError, MediaStore, MovableMediaStore
from split_video.service_areas import TRASH_DIR
from split_video.timeline import ProjectExistsError

TRASH_DAYS = 7
DAY = 86400


class TrashError(ImportError_):
    """`trash.unsupported_backend` or `trash.not_found` (catalogue codes)."""


@dataclass(frozen=True)
class TrashItem:
    id: str
    kind: str  # `project` or `asset`
    name: str  # the project's name, or the asset's file name
    deleted_at: float
    size: int = 0  # bytes held in the object store (assets); 0 for a project (its document lives in the database)
    payload: dict[str, Any] = field(default_factory=dict)

    @property
    def expires_at(self) -> float:
        return self.deleted_at + TRASH_DAYS * DAY


@runtime_checkable
class TrashingProjectStore(Protocol):
    """What a project store adds for the trash. Postgres and in-memory stores have it; local files do not."""

    def trash_timeline(self, name: str, item: TrashItem) -> TrashItem:
        """Atomically take project `name` out of the project list into the trash as `item` (its `payload` is filled
        in with what is needed to restore it). `ProjectNotFoundError` if there is none."""
        ...

    def untrash_timeline(self, item_id: str) -> str:
        """Put the trashed project back under its own name and drop the item. `ProjectExistsError` if the name has
        been taken since; `KeyError` for an unknown item."""
        ...

    def trash_put(self, item: TrashItem) -> None: ...

    def trash_get(self, item_id: str) -> TrashItem | None: ...

    def trash_list(self) -> list[TrashItem]:
        """Newest deleted first."""
        ...

    def trash_remove(self, item_id: str) -> None: ...


def item_json(item: TrashItem) -> dict[str, Any]:
    return {
        "id": item.id,
        "kind": item.kind,
        "name": item.name,
        "deleted_at": item.deleted_at,
        "expires_at": item.expires_at,
        "size": item.size,
    }


def _new_id() -> str:
    return "t_" + secrets.token_hex(8)


def _capable(store: Any, media: MediaStore | None = None) -> TrashingProjectStore:
    if not isinstance(store, TrashingProjectStore) or (media is not None and not isinstance(media, MovableMediaStore)):
        raise TrashError(
            "deleting with undo exists on hosted workspaces only; this one is local files",
            "trash.unsupported_backend",
        )
    return store


def list_trash(store: Any) -> dict[str, Any]:
    items = _capable(store).trash_list()
    return {"items": [item_json(i) for i in items], "retention_days": TRASH_DAYS}


def delete_project(store: Any, name: str, now: float | None = None) -> dict[str, Any]:
    """Move project `name` to the trash. `ProjectNotFoundError` if it does not exist."""
    item = TrashItem(_new_id(), "project", name, time.time() if now is None else now)
    return item_json(_capable(store).trash_timeline(name, item))


def delete_asset(store: Any, media: MediaStore, asset_id: str, now: float | None = None) -> dict[str, Any]:
    """Move an asset's file to the trash and take it out of the asset table (`AssetNotFoundError` if unknown)."""
    s = _capable(store, media)
    assert isinstance(media, MovableMediaStore)
    item_id = _new_id()
    with assets.open_book(media) as book:
        asset = book.require(asset_id)
        if not media.is_file(asset.path):
            raise MediaError(f"the file of asset {asset_id} is not there: {asset.path}")
        held = f"{TRASH_DIR}/{item_id}/{posixpath.basename(asset.path)}"
        size = media.stat(asset.path).size
        media.move(asset.path, held)
        book.remove(asset_id)
        item = TrashItem(
            item_id,
            "asset",
            posixpath.basename(asset.path),
            time.time() if now is None else now,
            size,
            {"asset": asset_id, "media_id": asset.path, "held_id": held},
        )
        s.trash_put(item)
    return item_json(item)


def _item(store: TrashingProjectStore, item_id: str) -> TrashItem:
    item = store.trash_get(item_id)
    if item is None:
        raise TrashError(f"nothing in the trash has the id {item_id!r}", "trash.not_found", item_id=item_id)
    return item


def restore(store: Any, media: MediaStore, item_id: str) -> dict[str, Any]:
    """Bring an item back. A project returns under its name (`ProjectExistsError` if that name is taken now); an asset's
    file returns to its old place, or to a free name beside it, and is registered again."""
    s = _capable(store, media)
    assert isinstance(media, MovableMediaStore)
    item = _item(s, item_id)
    if item.kind == "project":
        try:
            s.untrash_timeline(item_id)
        except ProjectExistsError:
            raise TrashError(
                f"a project named {item.name!r} exists now; rename or delete it, then restore",
                "trash.name_taken",
                name=item.name,
            ) from None
        return {"item": item_json(item), "restored": {"kind": "project", "name": item.name}}
    original, held = item.payload["media_id"], item.payload["held_id"]
    target = original
    if media.exists(original):
        target = media_import.free_id(media, posixpath.dirname(original), posixpath.basename(original))
    media.move(held, target)
    with assets.open_book(media) as book:
        asset = book.register(target)
    s.trash_remove(item_id)
    return {"item": item_json(item), "restored": {"kind": "asset", "asset": asset.id, "media_id": target}}


def purge(store: Any, media: MediaStore, item_id: str) -> dict[str, Any]:
    """Delete an item for good now (frees its storage). Cannot be undone."""
    s = _capable(store, media)
    item = _item(s, item_id)
    if item.kind == "asset":
        media.delete(item.payload["held_id"])
    s.trash_remove(item_id)
    return {"item": item_json(item), "purged": True}
