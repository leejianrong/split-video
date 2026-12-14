"""Chapters stored inside a media file, imported as markers (SPL-171).

OBS, Matroska and MP4 tools can write chapter marks into the recording while it is made ("hotkey: add chapter"), so the
moments the creator flagged are already in the file. `read` lists them with `ffprobe`; `import_markers` turns them into
named markers (`markers.py`) on the video's own timeline, anchored to the recording (`asset` and `source_at`), so they
follow their content through cuts like any marker and never reach the export.

When it runs: once per file, when the file first enters the library: by `library.scan` (the CLI, MCP `scan_library` and
the editor's scan job) and by an upload (`media_import`), for a video asset that is new. A file already in the library is
not read again, so a marker you removed stays removed (and an upload of bytes already in the library adds nothing); a file without chapters is not touched at all (no timeline is
written, nothing is added to the scan report). A chapter without a title is named `Chapter N`; a title over the marker
limit is cut. At most `MAX_CHAPTERS` are imported.
"""

from __future__ import annotations

from typing import Any

from split_video import assets, edit_ops, markers, project
from split_video.ffmpeg import ExtractError, ProbeError, probe_chapters
from split_video.media_store import MediaStore
from split_video.store import ProjectStore

MAX_CHAPTERS = 500


def read(media: MediaStore, asset: assets.Asset) -> list[dict[str, Any]]:
    """The container chapters of the asset's file as `[{"name", "at"}]` (seconds into the file), with the names made
    usable as marker names. Empty for a file without chapters or an audio-only asset."""
    if not asset.has_video:
        return []
    with media.local_path(asset.path) as path:
        found = probe_chapters(path)
    return [
        {"name": " ".join(title.split())[: markers.MAX_NAME_LENGTH] or f"Chapter {i}", "at": round(at, 3)}
        for i, (at, title) in enumerate(found[:MAX_CHAPTERS], 1)
        if 0 <= at <= asset.duration
    ]


def import_markers(store: ProjectStore, media: MediaStore, asset: assets.Asset) -> dict[str, Any] | None:
    """Add the asset's container chapters as markers on its video timeline (one revision, one undo step). None when the
    file has no chapters (nothing is written). Otherwise `{"asset", "path", "imported"}`, or with `"error"` set instead of
    `imported` when they could not be read or added: a scan goes on, the file stays registered."""
    try:
        found = read(media, asset)
        if not found:
            return None
        target = project.video_ops_target(store, media, asset.path)
        if any(m.asset == asset.id for m in target.load().markers):
            return None  # an upload of bytes that are already in the library: the markers were imported then
        doc = {
            "schema_version": edit_ops.SCHEMA_VERSION,
            "project": asset.path,
            "ops": [
                {"op": "add_marker", "id": f"ch{i}", "name": c["name"], "asset": asset.id, "source_at": c["at"]}
                for i, c in enumerate(found, 1)
            ],
        }
        edit_ops.apply_ops(media, store, doc, target=target)
    except (ProbeError, ExtractError, edit_ops.OpsInvalidError, OSError, ValueError) as exc:
        return {"asset": asset.id, "path": asset.path, "error": str(exc)[:200]}
    return {"asset": asset.id, "path": asset.path, "imported": len(found)}
