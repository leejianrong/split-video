"""Named markers on the project timeline (SPL-79).

A marker is a name at a moment of a recording (`timeline.Marker`: an asset and a second into it), stored exactly like
a chapter (`chapters.py`): where it falls in the finished video is worked out from the clips, so a marker follows its
content through cuts, moves and trims. A moment no clip shows any more is `removed`; it stays in the file so undoing
the cut brings it back. Unlike a chapter a marker is only a flag for the editor (agents and people use them to mark
"fix this", "good take"): it never reaches the export.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from split_video import chapters
from split_video.timeline import Marker, Project, ms
from split_video.timeline_ops import RuleViolation

MAX_NAME_LENGTH = 100
STATUS_OK = chapters.STATUS_OK
STATUS_REMOVED = chapters.STATUS_REMOVED


@dataclass(frozen=True)
class ResolvedMarker:
    id: str
    name: str
    asset: str
    at: float  # seconds into the asset
    start: float | None  # seconds into the finished video; None when the moment was cut
    status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "asset": self.asset,
            "at": ms(self.at),
            "start": None if self.start is None else ms(self.start),
            "status": self.status,
        }


def resolve(project: Project) -> list[ResolvedMarker]:
    """Every marker with its place in the finished video: those still shown in order of time, then the removed ones
    in the order they were added."""
    shown: list[ResolvedMarker] = []
    removed: list[ResolvedMarker] = []
    for m in project.markers:
        start = chapters.timeline_time_of(project, m.asset, m.at)
        (shown if start is not None else removed).append(
            ResolvedMarker(m.id, m.name, m.asset, m.at, start, STATUS_OK if start is not None else STATUS_REMOVED)
        )
    shown.sort(key=lambda r: (r.start or 0.0, r.id))
    return shown + removed


def _name(name: str) -> str:
    name = " ".join(name.split())
    if not name:
        raise RuleViolation("marker_name", "a marker needs a name")
    if len(name) > MAX_NAME_LENGTH:
        raise RuleViolation("marker_name", f"a marker name is at most {MAX_NAME_LENGTH} characters")
    return name


def _anchor(project: Project, at: float | None, asset: str | None, source_at: float | None) -> tuple[str, float]:
    try:
        return chapters._anchor(project, at, asset, source_at)
    except RuleViolation as exc:
        raise RuleViolation("marker_anchor", str(exc)) from None


def add_marker(
    project: Project,
    marker_id: str,
    name: str,
    *,
    at: float | None = None,
    asset: str | None = None,
    source_at: float | None = None,
) -> Project:
    """Add a marker at a time in the finished video (`at`, inside a main-track clip) or at a moment of a recording
    (`source_at`, which may be one no clip shows yet)."""
    where_asset, where = _anchor(project, at, asset, source_at)
    return replace(project, markers=(*project.markers, Marker(marker_id, _name(name), where_asset, where)))


def _find(project: Project, marker_id: str) -> Marker:
    for m in project.markers:
        if m.id == marker_id:
            return m
    raise RuleViolation("marker_not_found", f"no marker {marker_id!r}")


def set_marker(
    project: Project,
    marker_id: str,
    *,
    name: str | None = None,
    at: float | None = None,
    asset: str | None = None,
    source_at: float | None = None,
) -> Project:
    """Rename a marker and/or move it."""
    current = _find(project, marker_id)
    if name is None and at is None and source_at is None:
        raise RuleViolation("marker_anchor", "nothing to change: give `name`, `at` or `source_at`")
    new_asset, new_at = current.asset, current.at
    if at is not None or source_at is not None:
        new_asset, new_at = _anchor(project, at, asset, source_at)
    changed = Marker(marker_id, current.name if name is None else _name(name), new_asset, new_at)
    return replace(project, markers=tuple(changed if m.id == marker_id else m for m in project.markers))


def remove_marker(project: Project, marker_id: str) -> Project:
    _find(project, marker_id)
    return replace(project, markers=tuple(m for m in project.markers if m.id != marker_id))
