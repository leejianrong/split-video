"""Where projects live: the `ProjectStore` interface and an in-memory version.

The engine (`project.py`, `timeline_service.py`, the editor routes, CLI and
MCP server) only ever reads and writes projects through a `ProjectStore`, so
it never builds a project file path itself. `local_store.LocalProjectStore`
keeps today's on-disk layout (a sidecar next to each video for split
projects, `<name>.split-video-timeline.json` files in the workspace root for
timeline projects); a hosted deployment would supply a database-backed
implementation of the same interface. `InMemoryProjectStore` is the
reference implementation and what the unit tests run the engine against.

Source media, written outputs and the derived caches are not part of this
interface: they live behind `media_store.MediaStore`.

Revisions: every project carries a revision, a non-negative integer. A project
that was never saved (or whose file predates revisions) is revision 0 and every
successful write increments it by exactly 1. Writes take an optional
`base_revision`: given, it must equal the stored revision or the write fails
with `RevisionConflictError` and nothing changes (compare-and-swap); omitted,
the write is applied to whatever is stored. Either way the read-check-write is
atomic, including across processes for the local store. `update_*` is the
atomic read-modify-write that every edit goes through, so two writers that
don't pass a base revision still can't lose each other's changes.

History: every committed write of a timeline project (`save_timeline`, `update_timeline`, `update_video_timeline`)
also records one undo entry, named by its `label`, in a log that lives with the project (see `history.py`).
`history_state` reports it and `step_history` undoes or redoes as a new revision.
"""

from __future__ import annotations

import copy
import logging
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import Any, Generic, Literal, Protocol, TypeVar, runtime_checkable

from split_video import history, linked_tracks, timeline
from split_video.errors import RevisionConflictError
from split_video.timeline import Project, ProjectExistsError, ProjectNotFoundError

T = TypeVar("T")
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SavedSegment:
    start: float
    end: float
    # Added in format version 2 (#19/#18) — all optional so a version-1 file
    # (just start/end) still loads fine, with these at their defaults.
    label: str = ""
    color: str | None = None
    included: bool = True
    export_name: str | None = None


@dataclass(frozen=True)
class Versioned(Generic[T]):
    """A stored value together with the revision it was read at (or written as)."""

    value: T
    revision: int


# --- revision change hook ------------------------------------------------------
# The one place a revision bump is announced. Both stores call `announce_revision` after a write
# has been committed and the project's lock released; whatever wants to react (SPL-37's "project
# revision changed" event stream) subscribes here. Listeners run on the writer's thread and must
# not block or raise. Only writes made in this process are seen: another process (the CLI, the
# MCP server) editing the same files announces in its own process.


HistoryKind = Literal["split", "timeline"]  # a video's own timeline project, or a named one
CONFLICT_KINDS = {"split": "split project", "timeline": "timeline project"}  # `RevisionConflictError.kind`


@dataclass(frozen=True)
class RevisionChange:
    kind: HistoryKind
    project_id: str  # the video's id for a split project, the name for a timeline
    revision: int  # the new revision
    # The store instance that wrote it, so a listener can tell its own store's writes from another
    # instance's in the same process (SPL-37 labels the former `local`, the latter `external`).
    origin: object = field(default=None, compare=False, repr=False)


RevisionListener = Callable[[RevisionChange], None]
# Called on the writer's thread BEFORE it touches the stored project (so before the new revision can
# be seen by anyone reading the files), and again if that write fails instead of committing. Every
# `begin` is followed by exactly one `announce_revision` (the commit) or one `abort`.
WriteListener = Callable[[str, str, object], None]  # (kind, project_id, origin store)


@dataclass(frozen=True)
class _Subscription:
    listener: RevisionListener
    on_begin: WriteListener | None
    on_abort: WriteListener | None


_listeners: list[_Subscription] = []
_listeners_lock = threading.Lock()


def subscribe_revisions(
    listener: RevisionListener,
    *,
    on_begin: WriteListener | None = None,
    on_abort: WriteListener | None = None,
) -> Callable[[], None]:
    """Call `listener` after every committed write; returns a function that unsubscribes it.

    `on_begin`/`on_abort` additionally hear about a write before it happens and if it fails, so a
    watcher that sees the new revision on disk can tell it is a write whose announcement is still
    on its way (SPL-106)."""
    sub = _Subscription(listener, on_begin, on_abort)
    with _listeners_lock:
        _listeners.append(sub)

    def unsubscribe() -> None:
        with _listeners_lock:
            if sub in _listeners:
                _listeners.remove(sub)

    return unsubscribe


def announce_revision(change: RevisionChange) -> None:
    with _listeners_lock:
        listeners = [sub.listener for sub in _listeners]
    for listener in listeners:
        try:
            listener(change)
        except Exception:
            log.exception("revision listener failed")


def _announce_write(kind: str, project_id: str, origin: object, phase: str) -> None:
    with _listeners_lock:
        calls = [getattr(sub, phase) for sub in _listeners]
    for call in calls:
        if call is None:
            continue
        try:
            call(kind, project_id, origin)
        except Exception:
            log.exception("revision listener failed")


@contextmanager
def announcing_write(kind: str, project_id: str, origin: object) -> Iterator[None]:
    """Wrap a store write (lock, read, commit): subscribers hear `on_begin` before it starts and
    `on_abort` if it raises. On success the caller must then `announce_revision` the commit."""
    _announce_write(kind, project_id, origin, "on_begin")
    try:
        yield
    except BaseException:
        _announce_write(kind, project_id, origin, "on_abort")
        raise


def check_base_revision(kind: str, project_id: str, current: int, base_revision: int | None) -> None:
    """Raise `RevisionConflictError` unless `base_revision` is None or equals `current`."""
    if base_revision is not None and base_revision != current:
        raise RevisionConflictError(project_id, current, base_revision, kind)


@runtime_checkable
class ProjectStore(Protocol):
    """Load and save timeline projects, by name or as a video's own, and read legacy split-point projects."""

    # --- legacy split-point projects, keyed by the video's root-relative path --
    # Since SPL-116 the engine reads these only to migrate them into the video's timeline project and never
    # writes them; `save_split` and `update_split` remain to author legacy files in tests.

    def load_split(self, project_id: str) -> list[SavedSegment] | None:
        """The saved segments for the video `project_id`, or None if there
        aren't any or they can't be read. Never raises for a missing or
        corrupt project: that falls back to fresh detection."""
        ...

    def load_split_versioned(self, project_id: str) -> Versioned[list[SavedSegment] | None]:
        """Like `load_split`, with the stored revision (0 if nothing is saved)."""
        ...

    def save_split(self, project_id: str, segments: list[SavedSegment], base_revision: int | None = None) -> int:
        """Replace the saved segments for `project_id` and return the new revision. Atomic: a
        concurrent `load_split` sees the old or the new list, never a partial one. With
        `base_revision`, raises `RevisionConflictError` (writing nothing) if it isn't the stored one."""
        ...

    def update_split(
        self,
        project_id: str,
        change: Callable[[list[SavedSegment] | None], list[SavedSegment]],
        base_revision: int | None = None,
    ) -> Versioned[list[SavedSegment]]:
        """Atomic read-modify-write: `change` gets the stored segments (None if nothing is saved) and
        returns the new ones, which are saved as the next revision. Nothing is written if `change`
        raises. Holds the project's write lock while `change` runs, so it must not call back into
        the store for the same project."""
        ...

    # --- a video's timeline project, keyed by the video's id (SPL-116) --------

    def load_video_timeline(self, project_id: str) -> Versioned[Project | None]:
        """The timeline project of the video `project_id` (its splits are the main track's clips), or None if
        there is none yet or it can't be read. The revision is the one writes are checked against: the
        project's own, or, while there is no timeline project yet, the legacy split project's (0 if neither
        exists), so numbering continues across the migration. Never raises for a missing or damaged file."""
        ...

    def update_video_timeline(
        self,
        project_id: str,
        change: Callable[[Project | None], Project],
        base_revision: int | None = None,
        label: str = "Edit",
        initial: Callable[[], Project] | None = None,
    ) -> Versioned[Project]:
        """Atomic read-modify-write of the video's timeline project: `change` gets the stored one (None if
        there is none yet, whatever a legacy split project holds: the engine migrates that) and returns the new
        one, saved as the revision after the one `load_video_timeline` reports. Nothing is written if `change`
        raises. Holds the write lock while `change` runs: it may read the store but not write the project.
        Records an undo entry named `label`; `initial` (called only while nothing is stored) is the project the
        caller showed for that, which the first undo goes back to."""
        ...

    # --- timeline projects, keyed by name -------------------------------------

    def list_timelines(self) -> list[str]:
        """Names of all timeline projects, sorted (a video's own timeline project is not listed)."""
        ...

    def timeline_exists(self, name: str) -> bool: ...

    def load_timeline(self, name: str) -> Project:
        """The project `name`, stamped with its stored revision (`Project.revision`); an empty
        revision-0 project if it is missing or damaged (use `timeline_exists` or
        `load_existing_timeline` to tell)."""
        ...

    def load_existing_timeline(self, name: str) -> Project:
        """Like `load_timeline`, but raises `ProjectNotFoundError` if `name`
        doesn't exist."""
        ...

    def save_timeline(self, name: str, project: Project, base_revision: int | None = None, label: str = "Edit") -> int:
        """Replace timeline project `name`, atomically, and return the new revision. With
        `base_revision`, raises `RevisionConflictError` (writing nothing) if it isn't the stored one."""
        ...

    def update_timeline(
        self, name: str, change: Callable[[Project], Project], base_revision: int | None = None, label: str = "Edit"
    ) -> Project:
        """Atomic read-modify-write of an existing project: `change` gets the stored project and
        returns the new one, which is saved as the next revision and returned (stamped with it).
        `ProjectNotFoundError` if `name` doesn't exist; nothing is written if `change` raises. The
        project's write lock is held while `change` runs."""
        ...

    def create_timeline(self, name: str) -> Project:
        """Create an empty timeline project at revision 0; `ProjectExistsError` if `name`
        is taken. Atomic with respect to other creators."""
        ...

    # --- undo and redo (history.py) --------------------------------------------

    def history_state(self, kind: HistoryKind, project_id: str) -> history.HistoryState:
        """What can be undone or redone for the project (`kind` "split": the video `project_id`'s own timeline)."""
        ...

    def step_history(
        self, kind: HistoryKind, project_id: str, step: history.Step, base_revision: int | None = None
    ) -> Project:
        """Undo or redo the latest edit by saving the earlier or later state as the next revision, returned stamped
        with it. `history.HistoryEmptyError` if there is nothing to step to; `RevisionConflictError` if
        `base_revision` is not the stored one; `ProjectNotFoundError` for a missing named project."""
        ...

    def peek_revisions(self, split_ids: Iterable[str] = ()) -> dict[tuple[str, str], int]:
        """Cheaply read the current revision of every timeline project and of each split project in
        `split_ids`, keyed `("timeline", name)` / `("split", project_id)` (the revision `load_video_timeline`
        reports). A split project with nothing saved is revision 0; an id the store can't use is left out. Never raises for
        damaged files. This is how a server notices edits made by other processes (the CLI, the MCP
        server), which `announce_revision` can't tell it about; it takes no write lock."""
        ...


class InMemoryProjectStore:
    """A `ProjectStore` that keeps everything in dicts; nothing touches disk."""

    def __init__(self) -> None:
        self._splits: dict[str, tuple[list[SavedSegment], int]] = {}
        self._timelines: dict[str, tuple[Project, int]] = {}
        self._video_timelines: dict[str, tuple[Project, int]] = {}
        self._logs: dict[tuple[str, str], history.Log] = {}
        self._trash: dict[str, tuple[Any, Any]] = {}  # item id -> (TrashItem, (project, revision, log) for a project)
        # Re-entrant so `change` callbacks can read (never write) the project they are editing.
        self._lock = threading.RLock()

    # --- split projects ---------------------------------------------------------

    def load_split(self, project_id: str) -> list[SavedSegment] | None:
        return self.load_split_versioned(project_id).value

    def load_split_versioned(self, project_id: str) -> Versioned[list[SavedSegment] | None]:
        with self._lock:
            found = self._splits.get(project_id)
        return Versioned(None, 0) if found is None else Versioned(list(found[0]), found[1])

    def save_split(self, project_id: str, segments: list[SavedSegment], base_revision: int | None = None) -> int:
        with announcing_write("split", project_id, self), self._lock:
            revision = self._commit_split(project_id, list(segments), base_revision)
        announce_revision(RevisionChange("split", project_id, revision, self))
        return revision

    def update_split(
        self,
        project_id: str,
        change: Callable[[list[SavedSegment] | None], list[SavedSegment]],
        base_revision: int | None = None,
    ) -> Versioned[list[SavedSegment]]:
        with announcing_write("split", project_id, self), self._lock:
            found = self._splits.get(project_id)
            current = 0 if found is None else found[1]
            check_base_revision("split project", project_id, current, base_revision)
            segments = list(change(None if found is None else list(found[0])))
            revision = self._commit_split(project_id, segments, None)
        announce_revision(RevisionChange("split", project_id, revision, self))
        return Versioned(segments, revision)

    def _commit_split(self, project_id: str, segments: list[SavedSegment], base_revision: int | None) -> int:
        found = self._splits.get(project_id)
        current = 0 if found is None else found[1]
        check_base_revision("split project", project_id, current, base_revision)
        self._splits[project_id] = (segments, current + 1)
        return current + 1

    # --- a video's timeline project ---------------------------------------------------

    def _video_revision(self, project_id: str) -> int:
        found = self._video_timelines.get(project_id)
        if found is not None:
            return found[1]
        legacy = self._splits.get(project_id)
        return 0 if legacy is None else legacy[1]

    def load_video_timeline(self, project_id: str) -> Versioned[Project | None]:
        with self._lock:
            found = self._video_timelines.get(project_id)
            revision = self._video_revision(project_id)
        if found is None:
            return Versioned(None, revision)
        return Versioned(replace(copy.deepcopy(found[0]), revision=revision), revision)

    def update_video_timeline(
        self,
        project_id: str,
        change: Callable[[Project | None], Project],
        base_revision: int | None = None,
        label: str = "Edit",
        initial: Callable[[], Project] | None = None,
    ) -> Versioned[Project]:
        with announcing_write("split", project_id, self), self._lock:
            found = self._video_timelines.get(project_id)
            current = self._video_revision(project_id)
            check_base_revision("split project", project_id, current, base_revision)
            new = linked_tracks.sync(
                change(None if found is None else replace(copy.deepcopy(found[0]), revision=current))
            )
            before = found[0] if found is not None else initial() if initial is not None else None
            self._video_timelines[project_id] = (new, current + 1)
            self._record(("split", project_id), before, current, new, current + 1, label)
        announce_revision(RevisionChange("split", project_id, current + 1, self))
        return Versioned(replace(new, revision=current + 1), current + 1)

    # --- timeline projects --------------------------------------------------------

    def list_timelines(self) -> list[str]:
        with self._lock:
            return sorted(self._timelines)

    def timeline_exists(self, name: str) -> bool:
        timeline.validate_name(name)
        with self._lock:
            return name in self._timelines

    def load_timeline(self, name: str) -> Project:
        timeline.validate_name(name)
        with self._lock:
            found = self._timelines.get(name)
        if found is None:
            return timeline.empty_project()
        return replace(copy.deepcopy(found[0]), revision=found[1])

    def load_existing_timeline(self, name: str) -> Project:
        if not self.timeline_exists(name):
            raise ProjectNotFoundError(f"no project named {name!r}")
        return self.load_timeline(name)

    def save_timeline(self, name: str, project: Project, base_revision: int | None = None, label: str = "Edit") -> int:
        timeline.validate_name(name)
        with announcing_write("timeline", name, self), self._lock:
            found = self._timelines.get(name)
            project = linked_tracks.sync(project)
            revision = self._commit_timeline(name, project, base_revision)
            self._record(("timeline", name), found and found[0], revision - 1, project, revision, label)
        announce_revision(RevisionChange("timeline", name, revision, self))
        return revision

    def update_timeline(
        self, name: str, change: Callable[[Project], Project], base_revision: int | None = None, label: str = "Edit"
    ) -> Project:
        timeline.validate_name(name)
        with announcing_write("timeline", name, self), self._lock:
            found = self._timelines.get(name)
            if found is None:
                raise ProjectNotFoundError(f"no project named {name!r}")
            check_base_revision("timeline project", name, found[1], base_revision)
            new = linked_tracks.sync(change(replace(copy.deepcopy(found[0]), revision=found[1])))
            revision = self._commit_timeline(name, new, None)
            self._record(("timeline", name), found[0], found[1], new, revision, label)
        announce_revision(RevisionChange("timeline", name, revision, self))
        return replace(new, revision=revision)

    def _commit_timeline(self, name: str, project: Project, base_revision: int | None) -> int:
        found = self._timelines.get(name)
        current = 0 if found is None else found[1]
        check_base_revision("timeline project", name, current, base_revision)
        self._timelines[name] = (project, current + 1)
        return current + 1

    # --- trash (SPL-244, `trash.py`) -------------------------------------------------------

    def trash_timeline(self, name: str, item: Any) -> Any:
        timeline.validate_name(name)
        with self._lock:
            if name not in self._timelines:
                raise ProjectNotFoundError(f"no project named {name!r}")
            project, revision = self._timelines.pop(name)
            self._trash[item.id] = (item, (project, revision, self._logs.pop(("timeline", name), None)))
        return item

    def untrash_timeline(self, item_id: str) -> str:
        with self._lock:
            item, (project, revision, log) = self._trash[item_id]
            if item.name in self._timelines:
                raise ProjectExistsError(f"project {item.name!r} already exists")
            self._timelines[item.name] = (project, revision)
            if log is not None:
                self._logs[("timeline", item.name)] = log
            del self._trash[item_id]
        return str(item.name)

    def trash_put(self, item: Any) -> None:
        with self._lock:
            self._trash[item.id] = (item, None)

    def trash_get(self, item_id: str) -> Any:
        with self._lock:
            found = self._trash.get(item_id)
        return found[0] if found else None

    def trash_list(self) -> list[Any]:
        with self._lock:
            return sorted((i for i, _ in self._trash.values()), key=lambda i: -i.deleted_at)

    def trash_remove(self, item_id: str) -> None:
        with self._lock:
            self._trash.pop(item_id, None)

    def create_timeline(self, name: str) -> Project:
        timeline.validate_name(name)
        with announcing_write("timeline", name, self), self._lock:
            if name in self._timelines:
                raise ProjectExistsError(f"project {name!r} already exists")
            project = timeline.empty_project()
            self._timelines[name] = (project, 0)
            self._logs.pop(("timeline", name), None)
        announce_revision(RevisionChange("timeline", name, 0, self))
        return project

    # --- undo and redo -----------------------------------------------------------

    def _record(
        self, key: tuple[str, str], before: Project | None, before_rev: int, after: Project, after_rev: int, label: str
    ) -> None:
        self._logs[key] = history.record(
            self._logs.get(key),
            None if before is None else timeline.to_dict(before),
            before_rev,
            timeline.to_dict(after),
            after_rev,
            label,
        )

    def _head(self, kind: HistoryKind, project_id: str) -> int:
        if kind == "split":
            return self._video_revision(project_id)
        found = self._timelines.get(project_id)
        if found is None:
            raise ProjectNotFoundError(f"no project named {project_id!r}")
        return found[1]

    def history_state(self, kind: HistoryKind, project_id: str) -> history.HistoryState:
        with self._lock:
            return history.state_of(self._logs.get((kind, project_id)), self._head(kind, project_id))

    def step_history(
        self, kind: HistoryKind, project_id: str, step: history.Step, base_revision: int | None = None
    ) -> Project:
        with announcing_write(kind, project_id, self), self._lock:
            current = self._head(kind, project_id)
            check_base_revision(CONFLICT_KINDS[kind], project_id, current, base_revision)
            data, log = history.step(self._logs.get((kind, project_id)), step, current, current + 1)
            project = timeline.from_dict(data)
            (self._timelines if kind == "timeline" else self._video_timelines)[project_id] = (project, current + 1)
            self._logs[(kind, project_id)] = log
        announce_revision(RevisionChange(kind, project_id, current + 1, self))
        return replace(project, revision=current + 1)

    def peek_revisions(self, split_ids: Iterable[str] = ()) -> dict[tuple[str, str], int]:
        with self._lock:
            found: dict[tuple[str, str], int] = {("timeline", n): rev for n, (_, rev) in self._timelines.items()}
            for project_id in split_ids:
                found[("split", project_id)] = self._video_revision(project_id)
        return found
