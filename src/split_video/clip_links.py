"""Linked clips (SPL-197, SPL-198): the picture and the sound of one recording as two clips that are edited together.

Clips that share a non-empty `Clip.link` belong together. `detach_audio` splits a video clip into its picture (the
clip, now silent) and its sound (a new clip on an audio track), linked. `link_clips` and `unlink_clips` make and break
such groups by hand. While clips are linked, the edits of `timeline_ops` (trim, move, cut, delete) are carried over to
the others by `follow`, and a cut splits every member; `linked=False` on an edit touches one clip only, which is how
the sound gets an offset or a J/L cut. A group of one is not a group: `clean` drops its `link`.

This is not `linked_tracks.py` (a separate camera file, kept in sync by an offset): those clips are derived.

Pure functions on a `Project`, like `timeline_ops`, which they use (imported inside the functions: `timeline_ops`
imports this module).
"""

from __future__ import annotations

from dataclasses import replace

from split_video.timeline import Clip, Project, TimelineError, Track, new_id

MAX_LINKED = 16  # clips in one `link_clips` call

_PICTURE = {
    "x": 0.5,
    "y": 0.5,
    "scale": 1.0,
    "opacity": 1.0,
    "brightness": 0.0,
    "contrast": 1.0,
    "saturation": 1.0,
    "crop_x": 0.0,
    "crop_y": 0.0,
    "crop_w": 1.0,
    "crop_h": 1.0,
    "fit": "default",
    "label": "",
    "label_color": None,
    "included": True,
    "export_name": None,
    "transition": "cut",
    "transition_duration": 0.0,
}


def _ops():  # the other half of an import cycle: `timeline_ops` imports this module at the top
    from split_video import timeline_ops

    return timeline_ops


def _violation(reason: str, message: str) -> TimelineError:
    return _ops().RuleViolation(reason, message)


def partners(project: Project, clip: Clip) -> list[tuple[Track, Clip]]:
    """The other clips of `clip`'s link group, each with its track (empty: the clip is not linked)."""
    if not clip.link:
        return []
    return [(t, c) for t in project.tracks for c in t.clips if c.link == clip.link and c.id != clip.id]


def clean(project: Project) -> Project:
    """The project with the `link` of every clip that is alone in its group cleared."""
    counts: dict[str, int] = {}
    for t in project.tracks:
        for c in t.clips:
            if c.link:
                counts[c.link] = counts.get(c.link, 0) + 1
    if all(n > 1 for n in counts.values()):
        return project
    return replace(
        project,
        tracks=tuple(
            replace(t, clips=tuple(replace(c, link="") if c.link and counts[c.link] < 2 else c for c in t.clips))
            for t in project.tracks
        ),
    )


def _relink(project: Project, link_by_clip: dict[str, str]) -> Project:
    return replace(
        project,
        tracks=tuple(
            replace(t, clips=tuple(replace(c, link=link_by_clip[c.id]) if c.id in link_by_clip else c for c in t.clips))
            for t in project.tracks
        ),
    )


def link_clips(project: Project, clip_ids: list[str], link_id: str | None = None) -> Project:
    """Link the clips `clip_ids` (at least two) into one group. A clip that was in another group brings that group's
    other clips along, so groups merge rather than split. A text clip has nothing to link, and a title is refused."""
    ops = _ops()
    ids = list(dict.fromkeys(clip_ids))
    if len(ids) < 2 or len(ids) > MAX_LINKED:
        raise _violation("link_count", f"link 2 to {MAX_LINKED} different clips, not {len(ids)}")
    chosen = [ops.find_clip_in(project, i) for i in ids]
    if any(c.kind != "media" for c in chosen):
        raise _violation(
            "link_not_media", "only media clips can be linked; a title has no recording to stay in sync with"
        )
    groups = {c.link for c in chosen if c.link}
    group = link_id or (min(groups) if groups else new_id())
    members = {c.id for t in project.tracks for c in t.clips if c.link and c.link in groups} | set(ids)
    return _relink(project, {i: group for i in members})


def unlink_clips(project: Project, clip_ids: list[str]) -> Project:
    """Take the clips `clip_ids` out of their groups; a clip left alone in its group is unlinked too."""
    ops = _ops()
    ids = list(dict.fromkeys(clip_ids))
    for i in ids:
        ops.find_clip_in(project, i)
    linked = [i for i in ids if ops.find_clip_in(project, i).link]
    if not linked:
        raise _violation(
            "not_linked",
            f"clip {ids[0]!r} is not linked to anything" if len(ids) == 1 else "none of those clips is linked",
        )
    return clean(_relink(project, {i: "" for i in linked}))


def _audio_lane(project: Project, clip: Clip, audio_track: str | None) -> tuple[Project, str]:
    """The audio track the detached sound goes on: the one asked for, else the first one that is free for the clip's
    span and holds only linked clips (a lane for detached sound), else a new track on top. Returns the project (with a
    new track if one was needed) and the track's id."""
    ops = _ops()
    if audio_track is not None:
        track = ops.find_track(project, audio_track)
        if track.kind != "audio":
            raise _violation(
                "kind_mismatch", f"track {audio_track!r} is a {track.kind} track; the sound goes on an audio track"
            )
        return project, track.id
    for t in project.tracks:
        if t.kind != "audio" or t.magnetic or t.locked:
            continue
        if all(c.link for c in t.clips) and all(
            c.end <= clip.start + 1e-6 or c.start >= clip.end - 1e-6 for c in t.clips
        ):
            return project, t.id
    project, track = ops.add_track(project, "audio")
    return project, track.id


def detach_audio(
    project: Project,
    clip_id: str,
    *,
    audio_clip_id: str | None = None,
    audio_track: str | None = None,
    link: bool = True,
) -> tuple[Project, Clip]:
    """Give the media clip `clip_id` (on a video track) its sound as a clip of its own on an audio track: the same
    source range, start, speed, gain, mute, fades, noise reduction, ducking, audio streams and volume keyframes. The
    video clip keeps its picture and goes silent (`gain` 0, no volume keyframes, no ducking). With `link` the two are
    linked, so they move, trim and cut together until `unlink_clips`. The audio clip is on `audio_track`, or a lane
    chosen by `_audio_lane`. Returns the project and the audio clip."""
    ops = _ops()
    track, i = ops.find_clip(project, clip_id)
    clip = track.clips[i]
    if track.kind != "video":
        raise _violation("detach_not_video", f"clip {clip_id!r} is on an audio track: it is only sound already")
    if clip.kind != "media":
        raise _violation("detach_not_media", f"clip {clip_id!r} is a title; it has no sound to detach")
    if any(t.kind == "audio" for t, _ in partners(project, clip)):
        raise _violation(
            "already_detached",
            f"clip {clip_id!r} is already linked to a sound clip: unlink_clips first to detach again",
        )
    ops.check_unlocked(track)
    project, lane_id = _audio_lane(project, clip, audio_track)
    group = clip.link or new_id()
    sound_keys = tuple(k for k in clip.keyframes if k[0] == "volume")
    sound = replace(
        clip,
        id=audio_clip_id or new_id(),
        link=group if link else "",
        keyframes=sound_keys,
        **_PICTURE,
    )
    picture = replace(
        clip,
        gain=0.0,
        denoise=0.0,
        duck=0.0,
        audio_tracks=(),
        keyframes=tuple(k for k in clip.keyframes if k[0] != "volume"),
        link=group if link else clip.link,
    )
    lane = ops.find_track(project, lane_id)
    project = ops._with_clips(project, lane, [*lane.clips, sound])
    track = ops.find_track(project, track.id)
    project = ops._with_clips(project, track, [picture if c.id == clip_id else c for c in track.clips])
    return project, ops.find_clip_in(project, sound.id)


# --- carrying an edit over to the linked clips --------------------------------------------------------------------------


def _geometry(c: Clip) -> tuple[float, float, float]:
    return (c.start, c.in_point, c.out_point)


def _carried(partner: Clip, before: Clip, after: Clip) -> Clip:
    """`partner` with the change that took `before` to `after` applied: the same shift in time and the same amount cut
    from the start and the end of the source (in timeline seconds, so clips of another speed stay in step)."""
    ops = _ops()
    d_in = (after.in_point - before.in_point) / before.speed * partner.speed
    d_out = (after.out_point - before.out_point) / before.speed * partner.speed
    new_in, new_out = partner.in_point + d_in, partner.out_point + d_out
    if new_in < -1e-9 or new_out - new_in < ops.MIN_CLIP - 1e-9:
        raise _violation(
            "linked_range",
            f"the same edit would leave the linked clip {partner.id!r} outside its source or shorter than {ops.MIN_CLIP:g}s; "
            "edit one clip alone (linked false) or unlink them",
        )
    return replace(
        partner,
        start=max(0.0, partner.start + after.start - before.start),
        in_point=max(0.0, new_in),
        out_point=new_out,
    )


def follow(before: Project, after: Project) -> Project:
    """`after` (the result of an edit of `before`) with every linked clip that was not itself changed brought along:
    clips whose start, in or out moved pull the unchanged clips of their group by the same amount, and a removed clip
    takes the others of its group with it. One pass can change more clips (a ripple on the main track moves the clips
    after it, whose sound follows), so it repeats on what it changed; each group is carried over once."""
    ops = _ops()
    done: set[str] = set()
    for _ in range(4):
        old = {c.id: c for t in before.tracks for c in t.clips}
        new = {c.id: c for t in after.tracks for c in t.clips}
        groups: dict[str, list[str]] = {}
        for c in old.values():
            if c.link:
                groups.setdefault(c.link, []).append(c.id)
        edits: dict[str, Clip | None] = {}
        for group, ids in groups.items():
            if group in done:
                continue
            moved = [i for i in ids if i not in new or _geometry(new[i]) != _geometry(old[i])]
            if not moved:
                continue
            done.add(group)
            lead = next((i for i in moved if i in new), None)
            for i in ids:
                if i in new and i not in moved:
                    edits[i] = None if lead is None else _carried(new[i], old[lead], new[lead])
        if not edits:
            return clean(after)
        before = after
        tracks = []
        for t in after.tracks:
            if any(c.id in edits for c in t.clips):
                ops.check_unlocked(t)
                clips = [edits.get(c.id, c) for c in t.clips]
                t = ops.normalize_track(replace(t, clips=tuple(c for c in clips if c is not None)))
            tracks.append(t)
        after = replace(after, tracks=tuple(tracks))
    return clean(after)
