"""The project documents every `ProjectStore` persists, as plain JSON, and how they are read and written.

A document is exactly what the local store keeps in a sidecar file: the same keys, the same `version`, plus a
`revision` key. The Postgres store keeps these documents in a `jsonb` column, so a project moves between a sidecar
file and the database without conversion and the public formats are unchanged. Nothing here touches a file or a
database; it is the part of the stores that does not depend on where the bytes live.
"""

from __future__ import annotations

import posixpath
from dataclasses import dataclass, replace
from typing import Any, Literal

from split_video import timeline
from split_video.store import SavedSegment
from split_video.timeline import Project

SPLIT_FORMAT_VERSION = 2

# The three kinds of project a store holds: a video's legacy split points, a video's own timeline project, and a
# named timeline project.
DocumentKind = Literal["split", "video", "timeline"]


@dataclass(frozen=True)
class ProjectDocument:
    """One stored project as it travels between stores (import and export)."""

    kind: DocumentKind
    project_id: str  # the video's id (kind "split" and "video") or the project's name (kind "timeline")
    data: dict[str, Any]  # the sidecar document, including its `revision`
    history: dict[str, Any] | None = None  # the undo log (`history.py`), if there is one


def revision_of(data: object) -> int:
    """The `revision` key of a parsed project file; 0 if it is absent or not a non-negative integer."""
    value = data.get("revision", 0) if isinstance(data, dict) else 0
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def normalise_video_id(project_id: str) -> str:
    """A video's project id in canonical form (root-relative, POSIX); `ValueError` if it can't be one."""
    rel = posixpath.normpath(project_id.lstrip("/")) if project_id.strip("/") else ""
    if not rel or rel == "." or rel == ".." or rel.startswith("../"):
        raise ValueError(f"invalid project id {project_id!r}")
    return rel


def parse_split(data: Any) -> list[SavedSegment] | None:
    try:
        return [
            SavedSegment(
                start=float(s["start"]),
                end=float(s["end"]),
                label=str(s.get("label", "")),
                color=s.get("color"),
                included=bool(s.get("included", True)),
                export_name=s.get("export_name"),
            )
            for s in data["segments"]
        ]
    except (KeyError, TypeError, ValueError):
        return None


def split_document(video_name: str, segments: list[SavedSegment], revision: int) -> dict[str, Any]:
    return {
        "version": SPLIT_FORMAT_VERSION,
        "revision": revision,
        "source_file": video_name,
        "segments": [
            {
                "start": s.start,
                "end": s.end,
                "label": s.label,
                "color": s.color,
                "included": s.included,
                "export_name": s.export_name,
            }
            for s in segments
        ],
    }


def timeline_document(project: Project, revision: int) -> dict[str, Any]:
    body = timeline.to_dict(project)
    return {"version": body.pop("version"), "revision": revision, **body}


def read_timeline(data: Any) -> Project:
    """The project in a document, stamped with the document's revision; an empty one if it can't be read (a damaged
    document opens as a blank project and keeps its revision, so revisions never go backwards)."""
    revision = revision_of(data)
    try:
        return replace(timeline.from_dict(data), revision=revision)
    except (KeyError, TypeError, ValueError, AttributeError):
        return replace(timeline.empty_project(), revision=revision)


def usable_log(saved: Any) -> dict[str, Any] | None:
    """The undo log in `saved`, or None if it is absent or damaged (the next write starts a new one)."""
    try:
        return saved if saved["states"][saved["cursor"]]["revision"] >= 0 else None
    except (KeyError, IndexError, TypeError):
        return None
