"""Publish metadata: the title, description and tags a recording is published with (SPL-155).

An agent can draft them from the transcript, but they need somewhere to live before somebody uploads. One document per
asset, stored through `MediaStore.save_cache(<asset media id>, "publish-metadata", ...)`: a sidecar next to the video
(like the highlight reviews), so it survives the `make dev` container and a changed file starts afresh. It is revisioned
like a project: `revision` is 0 when nothing was saved and each write adds 1; writes take `base_revision` and a stale one
is a `RevisionConflictError` with nothing written. Nothing here calls a platform API.

The document (version 1)
------------------------
    {"version": 1, "revision": 3, "asset": "a_...",
     "metadata": {"title": "How the cache works", "description": "...", "tags": ["cache", "python"],
                  "chapters": {"timeline": "launch-cut"}}}

`title` (at most `MAX_TITLE` characters), `description` (at most `MAX_DESCRIPTION`), `tags` (at most `MAX_TAGS`, each at
most `MAX_TAG` characters, `MAX_TAGS_TOTAL` in all, no duplicates ignoring case) and `chapters`: null, or a reference
`{"timeline": <name>}` to the timeline project whose chapters (`chapters.py`, `compose chapters`) are published with
this metadata (the recording's own timeline is its video path). The reference is not checked against the projects: the
timeline may be made later. The limits are YouTube's.

`set_metadata` takes the fields to change; a field that is not given is kept, `null` for `chapters` clears it.
"""

from __future__ import annotations

import threading
from typing import Any

from split_video import assets
from split_video import store as store_module
from split_video.media_store import MediaStore
from split_video.timeline import TimelineError

VERSION = 1
CACHE_NAME = "publish-metadata"
FIELDS = ("title", "description", "tags", "chapters")
MAX_TITLE = 100
MAX_DESCRIPTION = 5000
MAX_TAGS = 30
MAX_TAG = 50
MAX_TAGS_TOTAL = 500
MAX_REFERENCE = 255

_LOCK = threading.Lock()


class MetadataError(TimelineError):
    """The metadata is refused (an unknown field, a value over its limit)."""


def _defaults() -> dict[str, Any]:
    return {"title": "", "description": "", "tags": [], "chapters": None}


def _doc(asset_id: str, revision: int, metadata: dict[str, Any]) -> dict[str, Any]:
    return {"version": VERSION, "revision": revision, "asset": asset_id, "metadata": metadata}


def load(media: MediaStore, asset_id: str) -> dict[str, Any]:
    """The asset's metadata document (empty fields, revision 0, when nothing was saved). `AssetNotFoundError` for an
    unknown id."""
    asset = assets.get_asset(media, asset_id)
    stored = media.load_cache(asset.path, CACHE_NAME)
    if not isinstance(stored, dict) or stored.get("version") != VERSION or not isinstance(stored.get("metadata"), dict):
        return _doc(asset.id, 0, _defaults())
    metadata = {**_defaults(), **{k: v for k, v in stored["metadata"].items() if k in FIELDS}}
    return _doc(asset.id, int(stored.get("revision", 0)), metadata)


def _text(name: str, value: Any, limit: int) -> str:
    if not isinstance(value, str):
        raise MetadataError(f"{name} must be text")
    text = value.strip()
    if len(text) > limit:
        raise MetadataError(f"{name} is {len(text)} characters; at most {limit}")
    return text


def _tags(value: Any) -> list[str]:
    if not isinstance(value, list | tuple):
        raise MetadataError("tags must be a list of words or phrases")
    out: list[str] = []
    seen: set[str] = set()
    for raw in value:
        tag = " ".join(_text("a tag", raw, MAX_TAG).split())
        if not tag or tag.lower() in seen:
            continue
        seen.add(tag.lower())
        out.append(tag)
    if len(out) > MAX_TAGS:
        raise MetadataError(f"{len(out)} tags; at most {MAX_TAGS}")
    if sum(len(t) for t in out) > MAX_TAGS_TOTAL:
        raise MetadataError(f"the tags are {sum(len(t) for t in out)} characters together; at most {MAX_TAGS_TOTAL}")
    return out


def _chapters(value: Any) -> dict[str, str] | None:
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"timeline"}:
        raise MetadataError('chapters must be null or {"timeline": <name of the timeline project>}')
    name = _text("chapters.timeline", value["timeline"], MAX_REFERENCE)
    if not name:
        raise MetadataError("chapters.timeline must not be empty")
    return {"timeline": name}


def set_metadata(
    media: MediaStore, asset_id: str, changes: dict[str, Any], *, base_revision: int | None = None
) -> dict[str, Any]:
    """Change the given fields of the asset's metadata and return the new document (revision + 1). Fields not in
    `changes` are kept. `MetadataError` for an unknown field or a value over its limit, `RevisionConflictError` for a
    stale `base_revision` (nothing written), `AssetNotFoundError` for an unknown asset."""
    unknown = sorted(set(changes) - set(FIELDS))
    if unknown:
        raise MetadataError(f"unknown field(s): {', '.join(unknown)}; valid: {', '.join(FIELDS)}")
    clean: dict[str, Any] = {}
    for key, value in changes.items():
        if key == "title":
            clean[key] = _text("title", value, MAX_TITLE)
        elif key == "description":
            clean[key] = _text("description", value, MAX_DESCRIPTION)
        elif key == "tags":
            clean[key] = _tags(value)
        else:
            clean[key] = _chapters(value)
    asset = assets.get_asset(media, asset_id)
    with _LOCK:
        current = load(media, asset.id)
        store_module.check_base_revision("publish metadata", asset.id, current["revision"], base_revision)
        doc = _doc(asset.id, current["revision"] + 1, {**current["metadata"], **clean})
        media.save_cache(asset.path, CACHE_NAME, doc)
    return doc
