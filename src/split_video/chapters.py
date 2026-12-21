"""Chapters of the finished video (SPL-153).

A chapter is a title at a moment of a recording (`timeline.Chapter`: an asset and a second into it). Where it
falls in the finished video is not stored: `resolve` finds the main-track clip that shows that moment and gives
`clip.timeline_at(moment)`. So a chapter moves with its content when clips before it are cut,
reordered or trimmed, and an agent can pick chapters from the transcript (source times) before it has decided
what to keep. A moment no clip shows any more (its span was cut) is `removed`: it stays in the file, so undoing
the cut brings it back, and it is left out of the chapter list that is published (`published`).

A clip played faster or slower (SPL-121) keeps its chapters at the right place: `Clip.timeline_at` and `source_at`
divide and multiply by its speed.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from split_video.split_model import main_track_index
from split_video.timeline import Chapter, Clip, Project, ms
from split_video.timeline_ops import RuleViolation

MIN_YOUTUBE_CHAPTERS = 3  # YouTube ignores a chapter list with fewer
MIN_YOUTUBE_SECONDS = 10.0  # ... or with a chapter shorter than this
MAX_TITLE_LENGTH = 100  # YouTube shows about this much of a chapter title
STATUS_OK = "ok"
STATUS_REMOVED = "removed"


@dataclass(frozen=True)
class ResolvedChapter:
    id: str
    title: str
    asset: str
    at: float  # seconds into the asset
    start: float | None  # seconds into the finished video; None when the moment was cut
    status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "asset": self.asset,
            "at": ms(self.at),
            "start": None if self.start is None else ms(self.start),
            "status": self.status,
        }


def _main_clips(project: Project) -> list[Clip]:
    index = main_track_index(project)
    if index is None:
        return []
    return [c for c in project.tracks[index].clips if c.kind == "media"]


def _timeline_time(clip: Clip, source_time: float) -> float:
    return clip.timeline_at(source_time)


def _shows(clip: Clip, asset: str, source_time: float) -> bool:
    return clip.asset == asset and clip.in_point <= source_time < clip.out_point


def timeline_time_of(project: Project, asset: str, source_time: float) -> float | None:
    """Where `source_time` of `asset` is in the finished video: the first main-track clip showing it, else None."""
    for clip in _main_clips(project):
        if _shows(clip, asset, source_time):
            return _timeline_time(clip, source_time)
    return None


def source_moment_at(project: Project, timeline_time: float) -> tuple[str, float] | None:
    """The `(asset, source second)` the finished video shows at `timeline_time`, else None (past the end, or a gap)."""
    for clip in _main_clips(project):
        if clip.start <= timeline_time < clip.end:
            return clip.asset, clip.source_at(timeline_time)
    return None


def resolve(project: Project) -> list[ResolvedChapter]:
    """Every chapter with its place in the finished video: those still shown in order of time, then the removed ones
    in the order they were added."""
    shown: list[ResolvedChapter] = []
    removed: list[ResolvedChapter] = []
    for c in project.chapters:
        start = timeline_time_of(project, c.asset, c.at)
        (shown if start is not None else removed).append(
            ResolvedChapter(c.id, c.title, c.asset, c.at, start, STATUS_OK if start is not None else STATUS_REMOVED)
        )
    shown.sort(key=lambda r: (r.start or 0.0, r.id))
    return shown + removed


def moved(before: Project, after: Project) -> list[dict[str, Any]]:
    """The chapters a cut moved to the next kept moment of their recording (`timeline_ops.slide_chapters`):
    `{id, title, asset, from, to}`, seconds of the recording. What a dry run reports as `chapters_moved`."""
    was = {c.id: c for c in before.chapters}
    return [
        {"id": c.id, "title": c.title, "asset": c.asset, "from": ms(was[c.id].at), "to": ms(c.at)}
        for c in after.chapters
        if c.id in was and was[c.id].at != c.at
    ]


def moved_note(items: list[dict[str, Any]]) -> str:
    return (
        f"{len(items)} chapter(s) pointed at cut seconds and moved to the next kept moment of their recording: "
        + ", ".join(f"{m['title']!r} {m['from']:g}s to {m['to']:g}s" for m in items)
    )


def published(project: Project) -> list[ResolvedChapter]:
    """The chapters that are in the finished video, in order: what a chapter list is made from."""
    return [r for r in resolve(project) if r.status == STATUS_OK]


# --- the YouTube chapter list ----------------------------------------------------------------------------------


def timestamp(seconds: float, hours: bool) -> str:
    """`m:ss`, or `h:mm:ss` when `hours` (the whole list uses one form, as YouTube's own do). Whole seconds, rounded
    down: a chapter never starts before its content."""
    whole = int(seconds)
    h, rest = divmod(whole, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if hours else f"{m}:{s:02d}"


def export(project: Project, intro_title: str | None = None) -> dict[str, Any]:
    """The finished video's chapters as a paste-ready YouTube list, with what YouTube would ignore it for.

    `{ok, text, duration, chapters: [{start, timestamp, title, duration}], problems: [{code, message, chapter}],
    dropped}`. `text` is one `<timestamp> <title>` line per chapter, whether or not `ok`; `ok` is false while any
    of YouTube's rules is broken: the first chapter at 0:00 (`chapters.first_not_zero`), at least 3 chapters
    (`chapters.too_few`), each at least 10 s long (`chapters.too_short`, naming the chapter) and no two at the same
    second (`chapters.same_second`). `intro_title` adds a chapter of that name at 0:00 when the first one starts later
    (the usual fix). `dropped` lists the ids of chapters left out because their moment was cut."""
    duration = project.duration
    shown = published(project)
    rows: list[dict[str, Any]] = [{"id": r.id, "start": r.start or 0.0, "title": r.title} for r in shown]
    if intro_title is not None and (not rows or rows[0]["start"] >= 1.0):
        rows.insert(0, {"id": None, "start": 0.0, "title": _title(intro_title)})
    hours = duration >= 3600
    out: list[dict[str, Any]] = []
    for i, row in enumerate(rows):
        end = rows[i + 1]["start"] if i + 1 < len(rows) else duration
        out.append(
            {
                "start": ms(row["start"]),
                "timestamp": timestamp(row["start"], hours),
                "title": row["title"],
                "duration": ms(max(0.0, end - row["start"])),
                "id": row["id"],
            }
        )
    problems: list[dict[str, Any]] = []
    if out and int(out[0]["start"]) != 0:
        problems.append(
            {
                "code": "chapters.first_not_zero",
                "chapter": out[0]["title"],
                "message": f"the first chapter starts at {out[0]['timestamp']}, not 0:00: YouTube ignores the list",
            }
        )
    if len(out) < MIN_YOUTUBE_CHAPTERS:
        problems.append(
            {
                "code": "chapters.too_few",
                "chapter": None,
                "message": f"{len(out)} chapter(s): YouTube needs at least {MIN_YOUTUBE_CHAPTERS}",
            }
        )
    for i, c in enumerate(out):
        if i and c["timestamp"] == out[i - 1]["timestamp"]:
            problems.append(
                {
                    "code": "chapters.same_second",
                    "chapter": c["title"],
                    "message": f"{c['title']!r} starts at the same second ({c['timestamp']}) as {out[i - 1]['title']!r}",
                }
            )
        elif c["duration"] < MIN_YOUTUBE_SECONDS:
            problems.append(
                {
                    "code": "chapters.too_short",
                    "chapter": c["title"],
                    "message": f"{c['title']!r} at {c['timestamp']} lasts {c['duration']:g}s: YouTube needs "
                    f"{MIN_YOUTUBE_SECONDS:g}s",
                }
            )
    return {
        "ok": not problems,
        "text": "\n".join(f"{c['timestamp']} {c['title']}" for c in out),
        "duration": ms(duration),
        "chapters": out,
        "problems": problems,
        "dropped": [r.id for r in resolve(project) if r.status == STATUS_REMOVED],
    }


# --- editing ---------------------------------------------------------------------------------------------------


def _title(title: str) -> str:
    title = " ".join(title.split())
    if not title:
        raise RuleViolation("chapter_title", "a chapter needs a title")
    if len(title) > MAX_TITLE_LENGTH:
        raise RuleViolation("chapter_title", f"a chapter title is at most {MAX_TITLE_LENGTH} characters")
    return title


def _anchor(project: Project, at: float | None, asset: str | None, source_at: float | None) -> tuple[str, float]:
    """The `(asset, source second)` a chapter is given either as a time in the finished video (`at`) or as a moment
    of a recording (`asset` and `source_at`; `asset` may be left out when the main track shows one recording)."""
    if (at is None) == (source_at is None):
        raise RuleViolation("chapter_anchor", "give either `at` (seconds in the finished video) or `source_at`")
    if at is not None:
        found = source_moment_at(project, at)
        if found is None:
            raise RuleViolation("chapter_anchor", f"the main track shows nothing at {at:g}s: pick a time inside a clip")
        return found
    assert source_at is not None
    if source_at < 0:
        raise RuleViolation("chapter_anchor", "`source_at` can't be negative")
    if asset is None:
        assets_shown = {c.asset for c in _main_clips(project)}
        if len(assets_shown) != 1:
            raise RuleViolation(
                "chapter_anchor", "name the `asset`: the main track does not show exactly one recording"
            )
        asset = next(iter(assets_shown))
    return asset, source_at


def add_chapter(
    project: Project,
    chapter_id: str,
    title: str,
    *,
    at: float | None = None,
    asset: str | None = None,
    source_at: float | None = None,
) -> Project:
    """Add a chapter. A moment that no clip shows yet is allowed when given as `source_at` (it is `removed` until a clip
    shows it); a time in the finished video (`at`) must fall inside a main-track clip."""
    where_asset, where = _anchor(project, at, asset, source_at)
    chapter = Chapter(chapter_id, _title(title), where_asset, where)
    return replace(project, chapters=(*project.chapters, chapter))


def _find(project: Project, chapter_id: str) -> Chapter:
    for c in project.chapters:
        if c.id == chapter_id:
            return c
    raise RuleViolation("chapter_not_found", f"no chapter {chapter_id!r}")


def set_chapter(
    project: Project,
    chapter_id: str,
    *,
    title: str | None = None,
    at: float | None = None,
    asset: str | None = None,
    source_at: float | None = None,
) -> Project:
    """Change a chapter's title and/or move it (to a time in the finished video, or a moment of a recording)."""
    current = _find(project, chapter_id)
    if title is None and at is None and source_at is None:
        raise RuleViolation("chapter_anchor", "nothing to change: give `title`, `at` or `source_at`")
    new_title = current.title if title is None else _title(title)
    new_asset, new_at = current.asset, current.at
    if at is not None or source_at is not None:
        new_asset, new_at = _anchor(project, at, asset, source_at)
    changed = Chapter(chapter_id, new_title, new_asset, new_at)
    return replace(project, chapters=tuple(changed if c.id == chapter_id else c for c in project.chapters))


def remove_chapter(project: Project, chapter_id: str) -> Project:
    _find(project, chapter_id)
    return replace(project, chapters=tuple(c for c in project.chapters if c.id != chapter_id))
