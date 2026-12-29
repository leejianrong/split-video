"""Per-user storage quota (SPL-215, docs/hosted/capacity-model.md: 50 GB per user by default).

A user's used storage is every byte under their prefix of the object store (originals, renders, derived files and the
small state files) plus the declared size of their unfinished resumable uploads, which are reserved the moment they are
started (their parts are not objects until they are joined, so nothing is counted twice). `StorageQuota.check` is asked
when an upload is started, when part URLs are requested and again before the parts are joined; over the limit it raises
`QuotaExceeded` (`quota.storage_exceeded`, with `used`, `limit` and `requested` in its details). The same numbers are in
the usage report (`storage_report`: `GET /api/v1/usage`, the MCP `get_usage` tool, `split-video keys usage`).

The limit comes from `SPLIT_VIDEO_QUOTA_STORAGE_BYTES` (0 turns it off). Deleting files (or the retention sweep, see
`lifecycle.py`) frees room at once, because usage is counted from the store each time, not from a counter that could
drift.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from split_video.media_import import ImportError_
from split_video.media_store import ListingMediaStore, MediaStore
from split_video.resumable_upload import STATE_DIR

STORAGE_ENV = "SPLIT_VIDEO_QUOTA_STORAGE_BYTES"
DEFAULT_STORAGE_BYTES = 50 * 1024**3


class QuotaExceeded(ImportError_):
    def __init__(self, used: int, limit: int, requested: int) -> None:
        super().__init__(
            f"this upload needs {requested} bytes and the account has {max(0, limit - used)} of its {limit} bytes of storage left",
            "quota.storage_exceeded",
            used=used,
            limit=limit,
            requested=requested,
        )


@dataclass(frozen=True)
class StorageUsage:
    stored: int  # bytes of objects in the store
    reserved: int  # declared size of unfinished uploads

    @property
    def used(self) -> int:
        return self.stored + self.reserved


def measure(media: MediaStore, exclude_upload: str | None = None) -> StorageUsage:
    """What the store holds now. `media` must list its objects (an object store; local files have no quota)."""
    if not isinstance(media, ListingMediaStore):
        return StorageUsage(0, 0)
    stored = reserved = 0
    sessions = f"{STATE_DIR}/"
    skip = f"{exclude_upload}.json" if exclude_upload else None
    for obj in media.iter_objects():
        stored += obj.size
        rest = obj.media_id.removeprefix(sessions)
        if obj.media_id.startswith(sessions) and "/" not in rest and rest != skip:
            try:
                with media.open_read(obj.media_id) as f:
                    session = json.loads(f.read())
            except (OSError, ValueError):
                continue
            if isinstance(session, dict) and session.get("status") == "uploading":
                reserved += int(session.get("size", 0))
    return StorageUsage(stored, reserved)


class StorageQuota:
    def __init__(self, limit_bytes: int) -> None:
        if limit_bytes < 0:
            raise ValueError("the storage quota cannot be negative")
        self.limit_bytes = limit_bytes

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> StorageQuota:
        raw = env.get(STORAGE_ENV, "").strip()
        if not raw:
            return cls(DEFAULT_STORAGE_BYTES)
        try:
            return cls(int(raw))
        except ValueError:
            raise ValueError(
                f"{STORAGE_ENV} must be a whole number of bytes (0 turns the quota off), got {raw!r}"
            ) from None

    def check(self, media: MediaStore, additional: int, exclude_upload: str | None = None) -> None:
        """Raise `QuotaExceeded` unless `additional` more bytes fit. `exclude_upload` is an unfinished upload whose own
        reservation is replaced by `additional` (asking again about an upload that is already counted)."""
        if not self.limit_bytes:
            return
        used = measure(media, exclude_upload).used
        if used + additional > self.limit_bytes:
            raise QuotaExceeded(used, self.limit_bytes, additional)

    def report(self, media: MediaStore) -> dict[str, Any]:
        usage = measure(media)
        limit = self.limit_bytes or None
        return {
            "used_bytes": usage.used,
            "uploading_bytes": usage.reserved,
            "limit_bytes": limit,
            "remaining_bytes": None if limit is None else max(0, limit - usage.used),
            "percent": None if limit is None else round(100 * usage.used / limit, 1),
        }
