"""Camera tracks linked to a primary recording (SPL-170): the pure rules, no files and no media.

A `timeline.CameraLink` says a separate camera file was recorded alongside a primary recording and started `offset`
seconds after it, so primary time `t` is camera time `t - offset` (negative offset: the camera started first). Its
clips live on a track of their own, id `link-<link id>`, and are DERIVED: for every media clip of the primary on the
main track there is one camera clip showing the same moments, at the same place on the timeline, and `sync` rewrites
the track from the main track. The stores run `sync` on every save (`store.py`, `local_store.py`), so every way of
editing the main track (ops, split tools, undo of them) carries over without knowing about links: cutting, trimming,
moving or removing a primary clip does the same to its camera clip, and a clip made by a split gets its own half.

What is kept when the track is rewritten: the track's own flags and the properties of each camera clip (placement,
gain, fades, ...: a split clip's new half starts from the first one's). A new camera clip is a small picture in the
bottom-right corner with its sound muted (the primary's sound is the reference). Moments of the primary where the
camera file has no picture (before it started, after it ended) get no camera clip. A track that is `locked` is left
as it is, which is how to detach the camera for hand editing; removing the link deletes the track.
"""

from __future__ import annotations

from dataclasses import replace

from split_video.timeline import CameraLink, Clip, Project, Track, new_id
from split_video.timeline_ops import RuleViolation, normalize_track

TRACK_PREFIX = "link-"
EPS = 1e-6
# Where a new camera picture sits: a corner overlay.
DEFAULT_X, DEFAULT_Y, DEFAULT_SCALE = 0.82, 0.82, 0.3


def track_id(link: CameraLink) -> str:
    return TRACK_PREFIX + link.id


def clip_id(link: CameraLink, primary_clip_id: str) -> str:
    return f"{link.id}-{primary_clip_id}"


def is_link_track(track: Track) -> bool:
    return track.id.startswith(TRACK_PREFIX)


def main_track(project: Project) -> Track | None:
    """The primary's track: the first video track that is not a link's."""
    return next((t for t in project.tracks if t.kind == "video" and not is_link_track(t)), None)


def mirrored_range(link: CameraLink, clip: Clip) -> tuple[float, float, float] | None:
    """`(in, out, start)` of the camera clip that mirrors the primary `clip`, or None when the camera file has nothing
    of those moments. Camera `in`/`out` are seconds into the camera file; `start` is on the timeline."""
    cam_in, cam_out = clip.in_point - link.offset, clip.out_point - link.offset
    lo, hi = max(0.0, cam_in), min(link.camera_duration, cam_out)
    if hi - lo <= EPS:
        return None
    return lo, hi, clip.start + (lo - cam_in) / clip.speed


def _blank(link: CameraLink) -> Clip:
    return Clip(
        id="",
        source=link.source,
        asset=link.camera,
        in_point=0.0,
        out_point=0.0,
        muted=True,
        x=DEFAULT_X,
        y=DEFAULT_Y,
        scale=DEFAULT_SCALE,
    )


def _mirrors(link: CameraLink, main: Track, existing: Track | None) -> list[Clip]:
    old = {c.id: c for c in existing.clips} if existing else {}
    fallback = existing.clips[0] if existing and existing.clips else _blank(link)
    clips: list[Clip] = []
    for clip in main.clips:
        if clip.kind != "media" or clip.asset != link.primary:
            continue
        found = mirrored_range(link, clip)
        if found is None:
            continue
        lo, hi, start = found
        base = old.get(clip_id(link, clip.id), fallback)
        clips.append(
            replace(
                base,
                id=clip_id(link, clip.id),
                source=base.source or link.source,
                asset=link.camera,
                speed=clip.speed,
                in_point=lo,
                out_point=hi,
                start=start,
                transition="cut",
                transition_duration=0.0,
                # Fades are tied to the clip's ends: keep them only while the clip's range is the same.
                **({} if (base.in_point, base.out_point) == (lo, hi) else {"fade_in": 0.0, "fade_out": 0.0}),
            )
        )
    clips.sort(key=lambda c: c.start)
    fixed: list[Clip] = []
    for (
        c
    ) in clips:  # a crossfade on the main track overlaps its clips: the later camera clip starts where the earlier ends
        prev_end = fixed[-1].end if fixed else 0.0
        if c.start < prev_end - EPS:
            shift = prev_end - c.start
            if c.duration - shift <= EPS:
                continue
            c = replace(c, in_point=c.in_point + shift * c.speed, start=prev_end)
        fixed.append(c)
    return fixed


def sync(project: Project) -> Project:
    """`project` with every link's track rewritten from the main track (a project with no links comes back as is)."""
    if not project.links:
        return project
    main = main_track(project)
    wanted = {track_id(link): link for link in project.links}
    tracks = [t for t in project.tracks if not is_link_track(t) or t.id in wanted]
    present = {t.id for t in tracks}
    for link in project.links:
        if track_id(link) not in present:
            tracks.append(Track(id=track_id(link), kind="video", magnetic=False))
    out: list[Track] = []
    for t in tracks:
        link = wanted.get(t.id)
        if link is None or t.locked or main is None:
            out.append(t)
            continue
        out.append(normalize_track(replace(t, clips=tuple(_mirrors(link, main, t)))))
    return replace(project, tracks=tuple(out))


# --- editing the links ----------------------------------------------------------------------------------------------


def find(project: Project, link_id: str) -> CameraLink:
    for link in project.links:
        if link.id == link_id:
            return link
    raise RuleViolation("link_not_found", f"no camera link {link_id!r}")


def add_link(project: Project, link: CameraLink) -> Project:
    """Add `link` (a fresh `id` from `new_id`) and its track. One camera file is linked once per primary."""
    if link.primary == link.camera:
        raise RuleViolation("link_same_asset", "a camera file can't be linked to itself")
    if any(x.primary == link.primary and x.camera == link.camera for x in project.links):
        raise RuleViolation("link_exists", "that camera file is already linked to this recording")
    main = main_track(project)
    if main is None or not any(c.kind == "media" and c.asset == link.primary for c in main.clips):
        raise RuleViolation("link_primary_not_in_timeline", "the primary recording has no clip on the main track")
    return sync(replace(project, links=(*project.links, link)))


def set_offset(project: Project, link_id: str, offset: float) -> Project:
    link = find(project, link_id)
    changed = replace(link, offset=offset)
    return sync(replace(project, links=tuple(changed if x.id == link_id else x for x in project.links)))


def remove_link(project: Project, link_id: str) -> Project:
    """Drop the link and its track (the camera clips go with it)."""
    link = find(project, link_id)
    return replace(
        project,
        links=tuple(x for x in project.links if x.id != link_id),
        tracks=tuple(t for t in project.tracks if t.id != track_id(link)),
    )


def new_link(primary: str, camera: str, source: str, offset: float, camera_duration: float) -> CameraLink:
    return CameraLink(new_id(), primary, camera, source, offset, camera_duration)
