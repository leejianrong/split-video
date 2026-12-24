"""Editing rules for a timeline `Project`.

Like `project.py` for the split editor, this is the one place the rules
live, so the web UI, the CLI and the MCP server can't disagree. Every
function is pure: it takes a `Project` and returns a new one; the caller
saves it. Bad input raises `TimelineError`.

A magnetic track (the main video track) stays gap-free: clips sit back to
back in list order, and a crossfade overlaps a clip with the one before it.
Any other track places clips at an explicit start time and refuses
overlaps. All of that layout lives in `normalize_track`. Tracks are stacked
in list order: a later video track draws over an earlier one.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from dataclasses import replace

from split_video import clip_links
from split_video.timeline import (
    CANVASES,
    CLIP_FITS,
    KEYFRAME_PROPERTIES,
    MAX_SPEED,
    MIN_SPEED,
    TRACK_KINDS,
    TRANSITIONS,
    Clip,
    Project,
    TimelineError,
    Track,
    new_id,
)

_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")

# Shortest clip the editor allows, so a trim can't produce a zero-length clip.
MIN_CLIP = 0.1

# Text size as a fraction of the frame height.
FONT_SIZE_RANGE = (0.01, 0.5)


class RuleViolation(TimelineError):
    """A `TimelineError` that also says which rule it broke, so a caller that reports many
    problems at once (`edit_plan.py`, `edit_ops.py`) can give each a stable code. `reason` is one of
    `in_negative`, `out_past_end`, `too_short`, `crossfade_first`, `crossfade_duration`,
    `crossfade_room`, `start_negative`, `overlap`, `magnetic_start`, `free_index`, `index_range`,
    `move_on_free`, `crossfade_free_track`, `text_target`, `not_text_clip`, `last_video_track`,
    `kind_mismatch`, `main_track_dest`, `crop_invalid`, `crop_not_applicable`, `fit_not_applicable`, `track_locked`,
    `main_track_hidden`, `split_point`, `split_in_fade`, `cut_needs_magnetic`, `fade_not_applicable`, `fade_too_long`,
    `sound_not_applicable`, `audio_tracks_invalid`, `audio_track_unknown`,
    `duck_not_applicable`, `loudness_range`, `ripple_required`, `range_invalid`, `range_empty`,
    `keyframes_invalid`, `keyframes_not_applicable`, `link_count`, `link_not_media`, `not_linked`, `detach_not_video`,
    `detach_not_media`, `already_detached`, `linked_range`, `linked_cut`."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


# --- lookup -----------------------------------------------------------------


def find_track(project: Project, track_id: str) -> Track:
    for track in project.tracks:
        if track.id == track_id:
            return track
    raise TimelineError(f"no track {track_id!r}")


def find_clip(project: Project, clip_id: str) -> tuple[Track, int]:
    """The track holding `clip_id` and the clip's index on it."""
    for track in project.tracks:
        for i, clip in enumerate(track.clips):
            if clip.id == clip_id:
                return track, i
    raise TimelineError(f"no clip {clip_id!r}")


def check_unlocked(track: Track) -> None:
    """Raise `RuleViolation("track_locked")` if the track is locked (a lane's lock toggle)."""
    if track.locked:
        raise RuleViolation("track_locked", f"track {track.id} is locked; unlock it to edit its clips")


def _replace_track(project: Project, track: Track) -> Project:
    return replace(project, tracks=tuple(track if t.id == track.id else t for t in project.tracks))


# --- layout -----------------------------------------------------------------


def normalize_track(track: Track) -> Track:
    """Make a track's layout legal. A free track is sorted by start and must
    not overlap; a magnetic track is laid out as described below.

    Magnetic: lay clips out back to back and make their transitions consistent.
    The first clip is always a cut. A crossfade is clamped so it never
    outlasts either neighbour, counting the fade a clip already spends on its
    other side. A crossfade of zero length becomes a cut.
    """
    if not track.magnetic:
        return _normalize_free_track(track)
    clips: list[Clip] = []
    prev: Clip | None = None
    for clip in track.clips:
        transition, duration = clip.transition, clip.transition_duration
        if prev is None or transition != "crossfade":
            transition, duration = "cut", 0.0
        else:
            duration = min(duration, clip.duration, prev.duration - prev.transition_duration)
            if duration <= 0:
                transition, duration = "cut", 0.0
        start = 0.0 if prev is None else prev.end - duration
        clip = replace(clip, start=start, transition=transition, transition_duration=duration)
        clips.append(clip)
        prev = clip
    return replace(track, clips=tuple(clips))


def _normalize_free_track(track: Track) -> Track:
    clips = sorted(track.clips, key=lambda c: c.start)
    prev: Clip | None = None
    for clip in clips:
        if clip.start < -1e-9:
            raise RuleViolation("start_negative", "a clip can't start before 0")
        if prev is not None and clip.start < prev.end - 1e-6:
            raise RuleViolation("overlap", f"clip would overlap another clip on the track (until {prev.end:g}s)")
        prev = clip
    # Crossfades are a magnetic-track feature; here every clip is a plain cut.
    clips = [replace(c, transition="cut", transition_duration=0.0) for c in clips]
    return replace(track, clips=tuple(clips))


def _with_clips(project: Project, track: Track, clips: list[Clip]) -> Project:
    """Replace `track`'s clips (every clip edit goes through here, so a locked track refuses all of them)."""
    check_unlocked(track)
    return _replace_track(project, normalize_track(replace(track, clips=tuple(clips))))


def _shown_on_main(project: Project, asset: str, source_time: float) -> bool:
    return any(
        c.kind == "media" and c.asset == asset and c.in_point <= source_time < c.out_point
        for t in project.tracks
        if t.id == _main_id(project)
        for c in t.clips
    )


def slide_chapters(before: Project, after: Project) -> Project:
    """`after` (a cut made to `before`) with each chapter whose moment the cut removed moved to the next kept moment
    of the same recording: the earliest second after it that a main-track clip of that asset still starts at (SPL-187).
    A chapter with nothing after it stays where it is (it is then `removed`, as before), and so does one that
    was not shown before the cut, so undoing an earlier cut still brings its chapter back."""
    if not after.chapters:
        return after
    main = _main_id(after)
    starts: dict[str, list[float]] = {}
    for t in after.tracks:
        if t.id == main:
            for c in t.clips:
                if c.kind == "media":
                    starts.setdefault(c.asset, []).append(c.in_point)
    moved = []
    for ch in after.chapters:
        if _shown_on_main(before, ch.asset, ch.at) and not _shown_on_main(after, ch.asset, ch.at):
            later = [x for x in starts.get(ch.asset, []) if x > ch.at]
            if later:
                ch = replace(ch, at=min(later))
        moved.append(ch)
    return replace(after, chapters=tuple(moved))


# --- operations -------------------------------------------------------------


def add_clip(
    project: Project,
    track_id: str,
    source: str,
    source_duration: float,
    *,
    in_point: float = 0.0,
    out_point: float | None = None,
    index: int | None = None,
    start: float | None = None,
    asset: str = "",
) -> tuple[Project, Clip]:
    """Insert a clip of `source` (which is `source_duration` long) on a track.
    `asset` is the source file's asset id (see `assets.py`); `source` is then its
    last known path, kept as a hint.

    On a magnetic track the clip goes at `index` (default: the end); on a free
    track at `start` seconds (default: after the last clip). Returns the new
    project and the new clip."""
    track = find_track(project, track_id)
    out = source_duration if out_point is None else out_point
    check_range(in_point, out, source_duration)
    clip = Clip(id=new_id(), source=source, in_point=in_point, out_point=out, asset=asset)
    clips = list(track.clips)
    if track.magnetic:
        if start is not None:
            raise RuleViolation("magnetic_start", "this track keeps its clips back to back; use index, not start")
        if index is None:
            index = len(clips)
        if not 0 <= index <= len(clips):
            raise RuleViolation("index_range", f"index {index} out of range (0..{len(clips)})")
        clips.insert(index, clip)
    else:
        if index is not None:
            raise RuleViolation("free_index", "this track places clips by start time; use start, not index")
        clips.append(replace(clip, start=track.end if start is None else start))
    new = _with_clips(project, track, clips)
    return new, find_clip_in(new, clip.id)


def find_clip_in(project: Project, clip_id: str) -> Clip:
    track, i = find_clip(project, clip_id)
    return track.clips[i]


def trim_clip(
    project: Project,
    clip_id: str,
    source_duration: float,
    *,
    in_point: float | None = None,
    out_point: float | None = None,
    linked: bool = True,
) -> Project:
    """Change which part of its source a clip uses. The clips linked to it are trimmed by the same amount (`linked`
    false: this clip alone, its link kept)."""
    track, i = find_clip(project, clip_id)
    clip = track.clips[i]
    new_in = clip.in_point if in_point is None else in_point
    new_out = clip.out_point if out_point is None else out_point
    check_range(new_in, new_out, source_duration)
    clips = list(track.clips)
    # On a free track, moving the left edge keeps the content where it is in time, so the clip's start follows the
    # in point. Not when it is linked to a clip on the main track: that one stays put and the rest closes up, and
    # the two must stay in step.
    ripples = linked and any(t.magnetic for t, _ in clip_links.partners(project, clip))
    start = clip.start if track.magnetic or ripples else clip.start + (new_in - clip.in_point) / clip.speed
    clips[i] = replace(clip, in_point=new_in, out_point=new_out, start=start)
    new = _with_clips(project, track, clips)
    return clip_links.follow(project, new) if linked else new


def move_clip(project: Project, clip_id: str, to_index: int, linked: bool = True) -> Project:
    """Move a clip to `to_index` (0-based) among its track's clips; the clips linked to it move with it."""
    track, i = find_clip(project, clip_id)
    if not track.magnetic:
        raise RuleViolation("move_on_free", "this track places clips by start time; use place_clip")
    clips = list(track.clips)
    if not 0 <= to_index < len(clips):
        raise RuleViolation("index_range", f"index {to_index} out of range (0..{len(clips) - 1})")
    clips.insert(to_index, clips.pop(i))
    new = _with_clips(project, track, clips)
    return clip_links.follow(project, new) if linked else new


def remove_clip(project: Project, clip_id: str, ripple: bool | None = None, linked: bool = True) -> Project:
    """Remove a clip. `ripple` says what happens to the time it leaves: True closes the gap (the clips after it
    shift left by its length), False leaves a hole. The default is the track's own behaviour: the main (magnetic)
    track always closes the gap, a free track leaves a hole. A hole on a magnetic track is refused
    (`ripple_required`). The clips linked to it are removed too (`linked` false: this clip alone)."""
    track, i = find_clip(project, clip_id)
    if ripple is False and track.magnetic:
        raise RuleViolation(
            "ripple_required", f"track {track.id} keeps its clips back to back, so a delete closes the gap"
        )
    clips = list(track.clips)
    gone = clips.pop(i)
    if ripple and not track.magnetic:
        clips = [replace(c, start=c.start - gone.duration) if c.start >= gone.end - 1e-9 else c for c in clips]
    new = _with_clips(project, track, clips)
    new = clip_links.follow(project, new) if linked else clip_links.clean(new)
    return slide_chapters(project, new)


def _cut_clips(
    track: Track,
    start: float,
    end: float,
    ripple: bool | None,
    *,
    only: set[str] | None = None,
    may_shift: Callable[[Clip], bool] | None = None,
    right_link: dict[str, str] | None = None,
) -> tuple[list[Clip], bool]:
    """The clips of `track` with the span `start`..`end` taken out (see `delete_range`), and whether any was cut.
    `only` limits the cutting to those clip ids and `may_shift` the clips a ripple moves (a lane of linked sound is
    cut for its picture's span only). A new right-hand piece of a linked clip joins `right_link[its group]`."""
    width = end - start
    clips: list[Clip] = []
    touched = False
    after_cut = False
    for clip in track.clips:
        outside = clip.end <= start + 1e-9 or clip.start >= end - 1e-9
        if outside or (only is not None and clip.id not in only):
            late = clip.start >= end - 1e-9
            shift = ripple and not track.magnetic and late and (may_shift is None or may_shift(clip))
            if after_cut and late and track.magnetic:
                clip, after_cut = replace(clip, transition="cut", transition_duration=0.0), False
            clips.append(replace(clip, start=clip.start - width) if shift else clip)
            continue
        touched = True
        after_cut = True
        pieces: list[Clip] = []
        if clip.start < start:
            pieces.append(replace(clip, out_point=clip.source_at(start), fade_out=0.0))
        if clip.end > end:
            right = replace(
                clip, in_point=clip.source_at(end), start=end, fade_in=0.0, export_name=None,
                transition="cut", transition_duration=0.0,
            )  # fmt: skip
            if pieces:
                right = replace(right, id=new_id())
                if right_link is not None and clip.link:
                    right = replace(right, link=right_link.setdefault(clip.link, new_id()))
            pieces.append(right)
        for piece in pieces:
            if piece.duration < MIN_CLIP - 1e-9:
                continue
            if not track.magnetic and ripple and piece.start >= end - 1e-9:
                piece = replace(piece, start=piece.start - width)
            clips.append(piece)
    return clips, touched


def delete_range(
    project: Project,
    start: float,
    end: float,
    track_id: str | None = None,
    ripple: bool | None = None,
    linked: bool = True,
) -> Project:
    """Delete the timeline span `start`..`end` (seconds) from one track, cutting clips at its edges. A clip wholly
    inside goes, a clip across an edge keeps the part outside, a clip across both is split in two. A leftover piece
    shorter than `MIN_CLIP` is dropped. `ripple` as in `remove_clip`: the main track (default `track_id`) always
    closes the gap; on a free track True shifts everything after `end` left by `end - start` and False (the
    default) leaves a hole. Of a split clip the first half keeps the id, the second is new, a plain cut with no
    fade in and no export name. The clips linked to the cut ones are cut at the same span, and move with their
    pictures when the gap closes (`linked` false: only this track is touched)."""
    if not (0 <= start < end) or not (math.isfinite(start) and math.isfinite(end)):
        raise RuleViolation("range_invalid", f"the range {start:g}s..{end:g}s needs 0 <= start < end")
    if track_id is None:
        track_id = _main_id(project)
        if track_id is None:
            raise RuleViolation("range_empty", "the project has no video track")
    track = find_track(project, track_id)
    if ripple is False and track.magnetic:
        raise RuleViolation(
            "ripple_required", f"track {track.id} keeps its clips back to back, so a delete closes the gap"
        )
    right_link: dict[str, str] = {}
    clips, touched = _cut_clips(track, start, end, ripple, right_link=right_link)
    if not touched:
        raise RuleViolation("range_empty", f"no clip of track {track.id} is playing between {start:g}s and {end:g}s")
    new = _with_clips(project, track, clips)
    if linked:
        new = _cut_partners(project, new, track, start, end, bool(ripple) or track.magnetic, right_link)
    return slide_chapters(project, new)


def _cut_partners(
    before: Project, after: Project, track: Track, start: float, end: float, closes: bool, right_link: dict[str, str]
) -> Project:
    """Cut the span out of the clips linked to those `delete_range` cut on `track`, on their own tracks, and close
    the gap there too when the first track closed it."""
    cut = [c for c in track.clips if c.end > start + 1e-9 and c.start < end - 1e-9 and c.link]
    late_groups = {c.link for c in track.clips if c.link and c.start >= end - 1e-9} | {c.link for c in cut}
    by_track: dict[str, set[str]] = {}
    for c in cut:
        for t, p in clip_links.partners(before, c):
            by_track.setdefault(t.id, set()).add(p.id)
    for tid, ids in by_track.items():
        other = find_track(after, tid)
        clips, _ = _cut_clips(
            other, start, end, closes or other.magnetic, only=ids, may_shift=lambda c: c.link in late_groups,
            right_link=right_link,
        )  # fmt: skip
        after = _with_clips(after, other, clips)
    return clip_links.clean(after)


def split_clip(project: Project, clip_id: str, at: float, linked: bool = True) -> tuple[Project, Clip]:
    """Cut a clip in two at `at` (timeline seconds). The left half keeps the id, the clip's start, its crossfade in
    and every property; the right half starts where the left ends, uses the source from where it stops, and is a
    plain cut with no export name. Neither half may be shorter than `MIN_CLIP`, and on the main track the cut may
    not fall inside a crossfade (the track would shift). The clips linked to it are cut at the same time (those the
    time falls inside; the others are left as they are), and the right halves are linked to each other (`linked`
    false: this clip alone). Returns the new project and the right half."""
    new, right = _split_one(project, clip_id, at)
    group = find_clip_in(project, clip_id).link
    if not (linked and group):
        new = clip_links._relink(new, {right.id: ""})
        return clip_links.clean(new), find_clip_in(new, right.id)
    joined = {right.id: new_id()}
    for _, partner in clip_links.partners(project, find_clip_in(project, clip_id)):
        if partner.start + MIN_CLIP <= at <= partner.end - MIN_CLIP:
            new, p_right = _split_one(new, partner.id, at)
            joined[p_right.id] = joined[right.id]
    new = clip_links._relink(new, joined)
    return clip_links.clean(new), find_clip_in(new, right.id)


def _split_one(project: Project, clip_id: str, at: float) -> tuple[Project, Clip]:
    track, i = find_clip(project, clip_id)
    clip = track.clips[i]
    if not clip.start + MIN_CLIP <= at <= clip.end - MIN_CLIP:
        raise RuleViolation(
            "split_point",
            f"the cut at {at:g}s must be inside the clip ({clip.start:g}s..{clip.end:g}s), "
            f"at least {MIN_CLIP:g}s from each edge",
        )
    middle = clip.source_at(at)
    right = replace(
        clip, id=new_id(), in_point=middle, start=at, transition="cut", transition_duration=0.0, fade_in=0.0,
        export_name=None,
    )  # fmt: skip
    clips = list(track.clips)
    clips[i : i + 1] = [replace(clip, out_point=middle, fade_out=0.0), right]
    new = _with_clips(project, track, clips)
    if abs(find_track(new, track.id).end - track.end) > 1e-6:
        raise RuleViolation("split_in_fade", f"the cut at {at:g}s falls inside a crossfade; cut before or after it")
    return new, find_clip_in(new, right.id)


def remove_source_ranges(
    project: Project,
    track_id: str,
    asset: str,
    ranges: list[tuple[float, float]],
    asset_of: Callable[[Clip], str] = lambda c: c.asset,
    make_id: Callable[[], str] = new_id,
    linked: bool = True,
) -> tuple[Project, list[dict[str, float | str]], list[dict[str, float | str]]]:
    """Cut the source seconds in `ranges` (`(lo, hi)` pairs) out of every media clip of `asset` on the magnetic track
    `track_id`, splitting clips as needed and closing the gaps (the track is re-laid out back to back). A clip keeps
    its id for the first piece that is left; the other pieces are new clips (plain cuts, no export name) with the
    clip's properties. A clip wholly inside a range is removed. A leftover piece shorter than `MIN_CLIP` is dropped
    too (the editor cannot hold it). One edit: all clips are rewritten at once.

    Returns `(project, removed, dropped)`: `removed` lists `{clip, start, end}` (source seconds taken out of that clip
    by the ranges) and `dropped` the slivers `{clip, start, end}` that went with them.

    The clips linked to a cut clip are cut the same way (`linked` false: not), and the pieces stay in step with their
    pictures; that needs them to play the same source range at the same speed (`linked_cut`: unlink, or edit them
    alone, when a sound has been trimmed or offset against its picture)."""
    track = find_track(project, track_id)
    if not track.magnetic:
        raise RuleViolation("cut_needs_magnetic", f"track {track.id} places clips by start time; cut on the main track")
    cuts: list[list[float]] = []
    for lo, hi in sorted(ranges):
        if cuts and lo <= cuts[-1][1]:
            cuts[-1][1] = max(cuts[-1][1], hi)
        else:
            cuts.append([lo, hi])
    removed: list[dict[str, float | str]] = []
    dropped: list[dict[str, float | str]] = []
    clips: list[Clip] = []
    made_by: dict[str, list[Clip]] = {}  # a cut clip's id -> the pieces it became (none: it is gone)
    pair_link: dict[tuple[str, int], str] = {}
    for clip in track.clips:
        if clip.kind != "media" or asset_of(clip) != asset:
            clips.append(clip)
            continue
        pieces: list[tuple[float, float]] = []
        cursor = clip.in_point
        touched = False
        for lo, hi in cuts:
            lo, hi = max(lo, clip.in_point), min(hi, clip.out_point)
            if hi - lo <= 1e-9:
                continue
            touched = True
            removed.append({"clip": clip.id, "start": lo, "end": hi})
            if lo > cursor:
                pieces.append((cursor, lo))
            cursor = max(cursor, hi)
        if not touched:
            clips.append(clip)
            continue
        if cursor < clip.out_point:
            pieces.append((cursor, clip.out_point))
        for a, b in pieces:
            if (b - a) / clip.speed < MIN_CLIP - 1e-9:
                dropped.append({"clip": clip.id, "start": a, "end": b})
        kept = [(a, b) for a, b in pieces if (b - a) / clip.speed >= MIN_CLIP - 1e-9]
        made_by[clip.id] = []
        for n, (a, b) in enumerate(kept):
            # the fade in belongs to the first piece and the fade out to the last, so a cut never ramps the middle
            fade_out = clip.fade_out if n == len(kept) - 1 else 0.0
            if n == 0:
                piece = replace(clip, in_point=a, out_point=b, fade_out=fade_out)
            else:
                piece = replace(
                    clip, id=make_id(), in_point=a, out_point=b, transition="cut", transition_duration=0.0,
                    fade_in=0.0, fade_out=fade_out, export_name=None,
                    link=pair_link.setdefault((clip.id, n), new_id()) if clip.link else "",
                )  # fmt: skip
            clips.append(piece)
            made_by[clip.id].append(piece)
    mirrored: dict[str, list[tuple[Clip, Clip]]] = {}  # a cut clip's id -> (its partner, the leader clip's original)
    if linked:
        for clip in track.clips:
            for _, partner in clip_links.partners(project, clip) if clip.id in made_by else []:
                if (partner.in_point, partner.out_point, partner.speed, partner.asset) != (
                    clip.in_point, clip.out_point, clip.speed, clip.asset
                ):  # fmt: skip
                    raise RuleViolation(
                        "linked_cut",
                        f"clip {clip.id!r} is linked to {partner.id!r}, which does not play the same part of the recording "
                        "(it was trimmed or offset): unlink them first",
                    )
                mirrored.setdefault(clip.id, []).append((partner, clip))
    new = _with_clips(project, track, clips)
    if mirrored:
        starts = {c.id: c.start for c in find_track(new, track_id).clips}
        for lid, pairs in mirrored.items():
            for partner, leader in pairs:
                lane = find_track(new, find_clip(new, partner.id)[0].id)
                made = made_by[lid]
                pieces_out = [
                    replace(
                        partner,
                        id=partner.id if n == 0 else make_id(),
                        in_point=lp.in_point,
                        out_point=lp.out_point,
                        start=starts[lp.id] + partner.start - leader.start,
                        fade_in=partner.fade_in if n == 0 else 0.0,
                        fade_out=partner.fade_out if n == len(made) - 1 else 0.0,
                        link=lp.link,
                    )
                    for n, lp in enumerate(made)
                ]
                kept = [c for c in lane.clips if c.id != partner.id]
                new = _with_clips(new, lane, [*kept, *pieces_out])
    if linked:
        new = clip_links.follow(project, new)
    return slide_chapters(project, new), removed, dropped


def set_transition(project: Project, clip_id: str, transition: str, duration: float = 0.0) -> Project:
    """Set how `clip_id` joins the clip before it. Unlike the clamping done by
    `normalize_track`, a request that can't be honoured is an error."""
    if transition not in TRANSITIONS:
        raise TimelineError(f"unknown transition {transition!r}; choose from {', '.join(TRANSITIONS)}")
    track, i = find_clip(project, clip_id)
    clip = track.clips[i]
    if not track.magnetic:
        raise RuleViolation("crossfade_free_track", "crossfades are only available on the main track")
    if transition == "cut":
        duration = 0.0
    else:
        prev_room = None if i == 0 else track.clips[i - 1].duration - track.clips[i - 1].transition_duration
        next_fade = track.clips[i + 1].transition_duration if i + 1 < len(track.clips) else 0.0
        check_crossfade(duration, clip.duration, prev_room, next_fade)
    clips = list(track.clips)
    clips[i] = replace(clip, transition=transition, transition_duration=duration)
    return _with_clips(project, track, clips)


def check_crossfade(duration: float, clip_duration: float, prev_room: float | None, next_fade: float) -> None:
    """Raise `RuleViolation` unless a crossfade of `duration` seconds can join a clip (`clip_duration` long,
    whose own next-clip fade is `next_fade`) to the one before it. `prev_room` is how much of that previous
    clip is not already spent on its own fade, or None for the first clip on the track."""
    if prev_room is None:
        raise RuleViolation("crossfade_first", "the first clip on a track has nothing to crossfade from")
    if duration <= 0:
        raise RuleViolation("crossfade_duration", "a crossfade needs a duration above zero")
    room = min(prev_room, clip_duration - next_fade)
    if duration > room + 1e-9:
        raise RuleViolation(
            "crossfade_room",
            f"crossfade of {duration:g}s is longer than the room the neighbouring clips leave ({room:g}s)",
        )


# Settable per-clip properties and their allowed (low, high) range. Everything
# here is a plain number except `muted`.
CLIP_PROPERTY_RANGES: dict[str, tuple[float, float]] = {
    "gain": (0.0, 4.0),
    "x": (0.0, 1.0),
    "y": (0.0, 1.0),
    "scale": (0.05, 4.0),
    "opacity": (0.0, 1.0),
    "brightness": (-1.0, 1.0),
    "contrast": (0.0, 3.0),
    "saturation": (0.0, 3.0),
    "fade_in": (0.0, 10.0),
    "fade_out": (0.0, 10.0),
    "denoise": (0.0, 1.0),
    "duck": (0.0, 18.0),
    "speed": (MIN_SPEED, MAX_SPEED),
}

# Most audio streams a clip can name: a recording with more than this is not something a person mixes by hand.
MAX_AUDIO_TRACKS = 16

# The integrated loudness (LUFS) a project may be normalised to: from very quiet to the loudest anyone masters to.
LOUDNESS_RANGE = (-40.0, -5.0)


# --- crop (SPL-51) -----------------------------------------------------------

# Smallest width or height of a crop, as a fraction of the source frame: below this the picture is a
# few pixels and the render would be scaling noise.
CROP_MIN = 0.02
_CROP_TOLERANCE = 1e-6  # float rounding allowed when x+w or y+h reaches the frame edge
CROP_ERROR = (
    f"crop must have x and y between 0 and 1, w and h between {CROP_MIN:g} and 1, "
    "and x+w and y+h at most 1 (fractions of the source frame, origin top-left)"
)
CROP_HINT = (
    "regions are fractions of the frame (0 to 1), not pixels: divide pixels by the frame width and height; "
    'the bottom-right quarter is {"x": 0.5, "y": 0.5, "w": 0.5, "h": 0.5}; crop_for_aspect computes one'
)


def check_crop(x: object, y: object, w: object, h: object) -> dict[str, float]:
    """The one crop validator. Returns the crop as `{"x","y","w","h"}` floats, or raises `RuleViolation`
    (`crop_invalid`) with the stable message `CROP_ERROR`. An overshoot of up to 1e-6 past the frame edge
    (float rounding) is accepted and trimmed to the edge."""
    values = (x, y, w, h)
    if any(isinstance(v, bool) or not isinstance(v, int | float) or not math.isfinite(v) for v in values):
        raise RuleViolation("crop_invalid", CROP_ERROR)
    fx, fy, fw, fh = (float(v) for v in values)  # type: ignore[arg-type]
    tol = _CROP_TOLERANCE
    if not (
        -tol <= fx <= 1 and -tol <= fy <= 1 and CROP_MIN - tol <= fw <= 1 + tol and CROP_MIN - tol <= fh <= 1 + tol
    ):
        raise RuleViolation("crop_invalid", CROP_ERROR)
    fx, fy = max(fx, 0.0), max(fy, 0.0)
    fw, fh = max(fw, CROP_MIN), max(fh, CROP_MIN)
    if fx + fw > 1 + tol or fy + fh > 1 + tol:
        raise RuleViolation("crop_invalid", CROP_ERROR)
    return {"x": fx, "y": fy, "w": min(fw, 1 - fx), "h": min(fh, 1 - fy)}


def crop_for_aspect(
    source_w: float,
    source_h: float,
    aspect_w: float,
    aspect_h: float,
    center_x: float = 0.5,
    center_y: float = 0.5,
    zoom: float = 1.0,
) -> dict[str, float]:
    """The largest crop of a `source_w` x `source_h` frame with the aspect ratio `aspect_w`:`aspect_h`
    (for a 9:16 short from a 16:9 recording: 9, 16), centred on (`center_x`, `center_y`) (fractions of the
    frame) and moved inside the frame if it would stick out. `zoom` >= 1 shrinks the rectangle by that factor.
    Returns `{"x","y","w","h"}` as fractions of the source frame, rounded to 6 places, ready for `set_clip_crop`.
    Rendering a clip with this crop at an output of the same aspect fills the frame with no bars."""
    for name, value in (
        ("source size", source_w),
        ("source size", source_h),
        ("aspect", aspect_w),
        ("aspect", aspect_h),
    ):
        if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
            raise TimelineError(f"{name} must be above zero")
    for name, value in (("center_x", center_x), ("center_y", center_y)):
        if isinstance(value, bool) or not 0 <= value <= 1:
            raise TimelineError(f"{name} must be between 0 and 1")
    if isinstance(zoom, bool) or not math.isfinite(zoom) or zoom < 1:
        raise TimelineError("zoom must be 1 or more (1 = the largest rectangle, 2 = half as wide)")
    target = aspect_w / aspect_h
    if source_w / source_h > target:  # the source is wider than the target: full height, narrower
        h, w = 1.0, source_h * target / source_w
    else:  # taller than the target: full width, shorter
        w, h = 1.0, source_w / target / source_h
    w, h = w / zoom, h / zoom
    x = min(max(center_x - w / 2, 0.0), 1 - w)
    y = min(max(center_y - h / 2, 0.0), 1 - h)
    w, h = round(w, 6), round(h, 6)
    x, y = round(min(x, 1 - w), 6), round(min(y, 1 - h), 6)
    try:
        return check_crop(x, y, w, h)
    except RuleViolation:
        raise TimelineError(
            f"zoom {zoom:g} makes the crop smaller than the minimum ({CROP_MIN:g} of the frame)"
        ) from None


def parse_aspect(text: str) -> tuple[float, float]:
    """`"9:16"` (or `"1.5:1"`) as (9.0, 16.0); `TimelineError` for anything else."""
    parts = text.strip().split(":") if isinstance(text, str) else []
    try:
        a, b = (float(p) for p in parts)
    except ValueError:
        a = b = 0.0
    if len(parts) != 2 or not (math.isfinite(a) and math.isfinite(b)) or a <= 0 or b <= 0:
        raise TimelineError(f"aspect must look like 9:16, not {text!r}")
    return a, b


def _crop_changes(track: Track, clip: Clip, crop: object) -> dict[str, float]:
    """The `Clip` field changes for `crop` (a dict, or None for the full frame) on `clip`."""
    if clip.kind == "text":
        raise RuleViolation("crop_not_applicable", "a text clip has no picture to crop")
    if track.kind == "audio":
        raise RuleViolation("crop_not_applicable", "an audio clip has no picture to crop")
    if crop is None:
        return {"crop_x": 0.0, "crop_y": 0.0, "crop_w": 1.0, "crop_h": 1.0}
    if not isinstance(crop, dict) or set(crop) != {"x", "y", "w", "h"}:
        raise RuleViolation("crop_invalid", CROP_ERROR)
    c = check_crop(crop["x"], crop["y"], crop["w"], crop["h"])
    return {"crop_x": c["x"], "crop_y": c["y"], "crop_w": c["w"], "crop_h": c["h"]}


def _fit_changes(track: Track, clip: Clip, fit: object) -> dict[str, str]:
    if clip.kind == "text" or track.kind == "audio":
        raise RuleViolation("fit_not_applicable", "only a picture clip has a canvas fit")
    if fit not in CLIP_FITS:
        raise TimelineError(f"fit must be one of {', '.join(CLIP_FITS)}, not {fit!r}")
    return {"fit": str(fit)}


def check_fades(clip: Clip, fade_in: float, fade_out: float) -> None:
    """Raise `RuleViolation` unless `clip` (a media clip) can take these fades: together at most its length."""
    if clip.kind != "media":
        raise RuleViolation("fade_not_applicable", "only a media clip fades; a title has no source to ramp")
    if fade_in + fade_out > clip.duration + 1e-9:
        raise RuleViolation(
            "fade_too_long",
            f"fade in {fade_in:g}s and fade out {fade_out:g}s do not fit in a clip {clip.duration:g}s long",
        )


def check_audio_tracks(tracks: object, available: int | None = None) -> tuple[int, ...]:
    """`tracks` (a list of 1-based audio stream numbers, or None for all of them) as a tuple, sorted. Raises
    `RuleViolation`: `audio_tracks_invalid` unless they are distinct whole numbers from 1, and `audio_track_unknown` when
    `available` (how many audio streams the source has, if known) is lower than one of them."""
    if tracks is None:
        return ()
    ok = isinstance(tracks, (list, tuple)) and 0 < len(tracks) <= MAX_AUDIO_TRACKS
    ok = ok and all(isinstance(n, int) and not isinstance(n, bool) and n >= 1 for n in tracks)  # type: ignore[union-attr]
    if not ok or len(set(tracks)) != len(tracks):  # type: ignore[arg-type]
        raise RuleViolation(
            "audio_tracks_invalid",
            f"audio_tracks must be 1 to {MAX_AUDIO_TRACKS} distinct whole numbers from 1 (the audio stream numbers), or null for all",
        )
    chosen = tuple(sorted(tracks))  # type: ignore[arg-type]
    if available is not None and chosen[-1] > available:
        raise RuleViolation(
            "audio_track_unknown",
            f"the source has {available} audio stream{'s' if available != 1 else ''}, so there is no audio track {chosen[-1]}",
        )
    return chosen


def set_clip_properties(
    project: Project,
    clip_id: str,
    *,
    audio_streams: int | None = None,
    **properties: float | bool | dict[str, float] | list[int] | None,
) -> Project:
    """Change a clip's gain/mute, overlay placement, colour adjustment, fades, crop or canvas `fit` (one of
    `CLIP_FITS`). `fade_in` and `fade_out` (seconds, 0 to 10) ramp the picture and the sound at the clip's ends; together
    they may not be longer than the clip (`check_fades`). `speed` (0.25 to 4, media clips) plays the clip's source
    stretch that many times as fast: the clip's length on the timeline becomes `(out - in) / speed`, the clips after it
    on a magnetic track move, and a clip that would then overlap a neighbour on a free track is refused.

    Only the names in `CLIP_PROPERTY_RANGES` plus `muted` and `crop` are accepted, and a
    value outside its range is an error rather than being clamped. `crop` is a dict
    `{"x","y","w","h"}` (see `check_crop`) or None to remove the crop.
    """
    if not properties:
        raise TimelineError("no properties given")
    track, i = find_clip(project, clip_id)
    changes: dict[str, float | bool] = {}
    for name, value in properties.items():
        if name == "muted":
            changes[name] = bool(value)
        elif name == "crop":
            changes.update(_crop_changes(track, track.clips[i], value))
        elif name == "fit":
            changes.update(_fit_changes(track, track.clips[i], value))
        elif name == "audio_tracks":
            changes[name] = check_audio_tracks(value, audio_streams)  # type: ignore[assignment]
        elif name in CLIP_PROPERTY_RANGES:
            low, high = CLIP_PROPERTY_RANGES[name]
            if isinstance(value, bool) or not low <= value <= high:
                raise TimelineError(f"{name} must be between {low:g} and {high:g}")
            changes[name] = float(value)
        else:
            valid = ", ".join(["muted", "crop", "fit", "audio_tracks", *CLIP_PROPERTY_RANGES])
            raise TimelineError(f"unknown clip property {name!r}; choose from {valid}")
    if "fade_in" in changes or "fade_out" in changes:
        clip = track.clips[i]
        fade_in, fade_out = changes.get("fade_in", clip.fade_in), changes.get("fade_out", clip.fade_out)
        if fade_in or fade_out:  # clearing the fades of a title (a "reset") is not an error
            check_fades(clip, fade_in, fade_out)
    if (changes.get("denoise") or changes.get("audio_tracks")) and track.clips[i].kind != "media":
        raise RuleViolation("sound_not_applicable", "only a media clip has sound to clean or choose tracks of")
    if "speed" in changes and changes["speed"] != 1.0 and track.clips[i].kind != "media":
        raise RuleViolation(
            "speed_not_applicable", "only a media clip can be sped up or slowed down; a title lasts as set"
        )
    if changes.get("duck") and track.clips[i].kind != "media":
        raise RuleViolation("duck_not_applicable", "only a media clip has sound to duck; a title is silent")
    clips = list(track.clips)
    clips[i] = replace(clips[i], **changes)
    return _with_clips(project, track, clips)


# Most keyframes one property of one clip can have: more is a curve better drawn some other way.
MAX_KEYFRAMES = 32


def check_keyframes(prop: str, points: object) -> tuple[tuple[float, float], ...]:
    """Validate one property's keyframes: a list of `{at, value}`, `at` seconds into the source (at least 0, strictly
    increasing), `value` within the range of the static property (`volume` is the range of `gain`)."""
    if prop not in KEYFRAME_PROPERTIES:
        raise RuleViolation(
            "keyframes_invalid", f"cannot animate {prop!r}; choose from {', '.join(KEYFRAME_PROPERTIES)}"
        )
    if not isinstance(points, (list, tuple)) or len(points) > MAX_KEYFRAMES:
        raise RuleViolation("keyframes_invalid", f"keyframes must be a list of at most {MAX_KEYFRAMES} points")
    low, high = CLIP_PROPERTY_RANGES["gain" if prop == "volume" else prop]
    out: list[tuple[float, float]] = []
    for n, point in enumerate(points):
        try:
            at, value = point["at"], point["value"]
        except (KeyError, TypeError):
            raise RuleViolation("keyframes_invalid", f"keyframe {n} needs `at` and `value`") from None
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in (at, value)):
            raise RuleViolation("keyframes_invalid", f"keyframe {n}: `at` and `value` must be numbers")
        if at < 0:
            raise RuleViolation("keyframes_invalid", f"keyframe {n}: `at` {at:g} is before the start of the source")
        if out and at <= out[-1][0]:
            raise RuleViolation(
                "keyframes_invalid", f"keyframe {n}: `at` {at:g} must be later than the one before ({out[-1][0]:g})"
            )
        if not low <= value <= high:
            raise RuleViolation(
                "keyframes_invalid", f"keyframe {n}: {prop} {value:g} must be between {low:g} and {high:g}"
            )
        out.append((float(at), float(value)))
    return tuple(out)


def set_keyframes(project: Project, clip_id: str, prop: str, points: object) -> Project:
    """Replace the keyframes of one property of a clip (an empty list removes them). Picture properties need a clip
    on a video track, `volume` a media clip."""
    checked = check_keyframes(prop, points)
    track, i = find_clip(project, clip_id)
    clip = track.clips[i]
    if checked:
        if prop == "volume" and clip.kind != "media":
            raise RuleViolation("keyframes_not_applicable", "only a media clip has sound to animate")
        if prop == "scale" and clip.kind != "media":
            raise RuleViolation("keyframes_not_applicable", "a title has no picture to scale; animate its position")
        if prop != "volume" and track.kind != "video":
            raise RuleViolation("keyframes_not_applicable", f"{prop} is a picture property; an audio track has none")
    rows = tuple(r for r in clip.keyframes if r[0] != prop) + tuple((prop, at, v) for at, v in checked)
    rows = tuple(sorted(rows, key=lambda r: (KEYFRAME_PROPERTIES.index(r[0]), r[1])))
    clips = list(track.clips)
    clips[i] = replace(clip, keyframes=rows)
    return _with_clips(project, track, clips)


def add_text_clip(
    project: Project,
    track_id: str,
    text: str,
    duration: float,
    *,
    start: float = 0.0,
    font_size: float = 0.08,
    color: str = "#ffffff",
    x: float = 0.5,
    y: float = 0.85,
) -> tuple[Project, Clip]:
    """Put a text title on a free video track, drawn for `duration` seconds from `start`."""
    track = find_track(project, track_id)
    if track.kind != "video" or track.magnetic:
        raise RuleViolation("text_target", "text goes on an overlay video track, not the main or an audio track")
    if duration < MIN_CLIP:
        raise RuleViolation("too_short", f"a clip must be at least {MIN_CLIP:g}s long")
    clip = Clip(id=new_id(), source="", in_point=0.0, out_point=duration, start=start, kind="text", x=x, y=y)
    clip = _text_properties(clip, text=text, font_size=font_size, color=color)
    new = _with_clips(project, track, [*track.clips, clip])
    return new, find_clip_in(new, clip.id)


def _text_properties(
    clip: Clip, *, text: str | None = None, font_size: float | None = None, color: str | None = None
) -> Clip:
    changes: dict[str, str | float] = {}
    if text is not None:
        if not text.strip():
            raise TimelineError("text can't be empty")
        changes["text"] = text
    if font_size is not None:
        if not FONT_SIZE_RANGE[0] <= font_size <= FONT_SIZE_RANGE[1]:
            raise TimelineError("font_size must be between 0.01 and 0.5 (a fraction of the frame height)")
        changes["font_size"] = float(font_size)
    if color is not None:
        if not _COLOR_RE.match(color):
            raise TimelineError("color must look like #rrggbb")
        changes["color"] = color
    return replace(clip, **changes)


def set_text_properties(
    project: Project,
    clip_id: str,
    *,
    text: str | None = None,
    font_size: float | None = None,
    color: str | None = None,
) -> Project:
    track, i = find_clip(project, clip_id)
    if track.clips[i].kind != "text":
        raise RuleViolation("not_text_clip", "only text clips have text properties")
    if text is None and font_size is None and color is None:
        raise TimelineError("no properties given")
    clips = list(track.clips)
    clips[i] = _text_properties(clips[i], text=text, font_size=font_size, color=color)
    return _with_clips(project, track, clips)


def add_track(project: Project, kind: str, *, magnetic: bool = False) -> tuple[Project, Track]:
    """Append a new empty track on top of the stack. Extra tracks are free
    (clips placed by start time) unless `magnetic` is asked for."""
    if kind not in TRACK_KINDS:
        raise TimelineError(f"unknown track kind {kind!r}; choose from {', '.join(TRACK_KINDS)}")
    track = Track(id=new_id(), kind=kind, magnetic=magnetic)
    return replace(project, tracks=(*project.tracks, track)), track


def remove_track(project: Project, track_id: str) -> Project:
    track = find_track(project, track_id)
    check_unlocked(track)
    if track.kind == "video" and sum(t.kind == "video" for t in project.tracks) == 1:
        raise RuleViolation("last_video_track", "a project needs at least one video track")
    return replace(project, tracks=tuple(t for t in project.tracks if t.id != track_id))


def move_track(project: Project, track_id: str, to_index: int) -> Project:
    """Reorder tracks; list order is stacking order (later draws on top)."""
    find_track(project, track_id)
    tracks = list(project.tracks)
    if not 0 <= to_index < len(tracks):
        raise RuleViolation("index_range", f"index {to_index} out of range (0..{len(tracks) - 1})")
    tracks.insert(to_index, tracks.pop(next(i for i, t in enumerate(tracks) if t.id == track_id)))
    return replace(project, tracks=tuple(tracks))


def place_clip(
    project: Project,
    clip_id: str,
    *,
    start: float | None = None,
    track_id: str | None = None,
    linked: bool = True,
) -> Project:
    """Put a clip at `start` seconds on a free track, optionally moving it to another free track of the same kind.
    Refuses overlaps. The linked clips on free tracks move by the same amount; one on the main track stays where it is
    (so placing the sound of a main-track clip changes its offset, a J or L cut). `linked` false: this clip alone."""
    src, i = find_clip(project, clip_id)
    clip = src.clips[i]
    dest = src if track_id is None else find_track(project, track_id)
    if dest.kind != src.kind:
        raise RuleViolation("kind_mismatch", f"can't move a {src.kind} clip onto a {dest.kind} track")
    if dest.magnetic:
        raise RuleViolation("main_track_dest", "the main track keeps its clips back to back; use move_clip or add_clip")
    moved = replace(clip, start=clip.start if start is None else start)
    if dest.id == src.id:
        clips = [moved if c.id == clip_id else c for c in src.clips]
        new = _with_clips(project, src, clips)
    else:
        new = _with_clips(project, src, [c for c in src.clips if c.id != clip_id])
        dest = find_track(new, dest.id)
        new = _with_clips(new, dest, [*dest.clips, moved])
    return clip_links.follow(project, new) if linked else new


def check_range(in_point: float, out_point: float, source_duration: float) -> None:
    """Raise `RuleViolation` unless `in_point`..`out_point` is a legal part of a source `source_duration` long."""
    if in_point < 0:
        raise RuleViolation("in_negative", "in point can't be negative")
    if out_point > source_duration + 1e-6:
        raise RuleViolation(
            "out_past_end", f"out point {out_point:g}s is past the end of the source ({source_duration:g}s)"
        )
    if out_point - in_point < MIN_CLIP:
        raise RuleViolation("too_short", f"a clip must be at least {MIN_CLIP:g}s long")


# --- track flags (lane header toggles) -------------------------------------


def set_track_flags(
    project: Project,
    track_id: str,
    *,
    locked: bool | None = None,
    hidden: bool | None = None,
    muted: bool | None = None,
) -> Project:
    """Set a track's `locked`, `hidden` and `muted` flags; a flag left as None is unchanged. Allowed on a locked
    track (that is how it is unlocked). The main track (the first video track) cannot be hidden: the picture would
    be gone from the export, which is what deleting its clips is for."""
    track = find_track(project, track_id)
    if locked is None and hidden is None and muted is None:
        raise TimelineError("no flags given")
    if hidden and track.kind == "video" and track_id == _main_id(project):
        raise RuleViolation("main_track_hidden", "the main video track cannot be hidden")
    if hidden and track.kind == "audio":
        raise RuleViolation("hidden_audio_track", "only video tracks can be hidden; mute an audio track instead")
    changes = {k: v for k, v in (("locked", locked), ("hidden", hidden), ("muted", muted)) if v is not None}
    return _replace_track(project, replace(track, **changes))


def set_canvas(project: Project, ratio: str) -> Project:
    """Set the project's output ratio (a key of `timeline.CANVASES`). Clips are kept as they are, locked tracks
    included; `timeline_service.canvas_view` says which of them no longer match the new ratio."""
    if ratio not in CANVASES:
        raise TimelineError(f"unknown canvas {ratio!r}; valid canvases: {', '.join(CANVASES)}")
    return replace(project, canvas=ratio)


def set_loudness(project: Project, target: float | None) -> Project:
    """Set the integrated loudness (LUFS) the render normalises the mix to, or None to leave the levels as mixed."""
    if target is not None:
        low, high = LOUDNESS_RANGE
        if isinstance(target, bool) or not isinstance(target, (int, float)) or not low <= target <= high:
            raise RuleViolation("loudness_range", f"the loudness target must be between {low:g} and {high:g} LUFS")
        target = float(target)
    return replace(project, loudness=target)


def main_track_id(project: Project) -> str:
    return _main_id(project) or ""


def _main_id(project: Project) -> str | None:
    return next((t.id for t in project.tracks if t.kind == "video"), None)


def for_render(project: Project) -> Project:
    """The project as the export sees it: hidden tracks are left out and the clips of a muted track are muted (a
    muted clip contributes silence, see `render._gain`). A project without flags comes back unchanged."""
    if not any(t.hidden or t.muted for t in project.tracks):
        return project
    tracks = []
    for t in project.tracks:
        if t.hidden:
            continue
        if t.muted:
            t = replace(t, clips=tuple(replace(c, muted=True) for c in t.clips))
        tracks.append(t)
    return replace(project, tracks=tuple(tracks))
