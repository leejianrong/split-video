"""The multi-clip timeline project model and its file format.

Separate from `project.py`/`store.py`, which model one video cut
into segments: a timeline project arranges clips from several source videos
on tracks and is saved under its own name by a `ProjectStore` (locally a
`<name>.split-video-timeline.json` file in the directory being edited). Sources are stored as paths relative to that
directory (the editor's browse root), so the file stays valid when the
folder is moved or mounted at a different path, e.g. into Docker.

The model already has tracks, each holding clips placed at an explicit
`start`, even though the first phase only edits one gap-free video track:
that way later phases (overlays, audio tracks) don't need a new file format.

Nothing here touches ffmpeg or the disk (see `store.py` for persistence, `media_store.py` for media); editing rules
live in `timeline_ops.py` and rendering in `render.py`.
"""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass, field
from typing import Any

from split_video.media_store import MediaOutsideRootError, MediaStore

# Version 2 (asset ids): media clips carry `asset`, the id of an entry in the
# workspace's asset table (`assets.py`), next to `source`, which is now only a
# hint of the file's last known root-relative path. Version 1 files (`source`
# only) still load; their clips come back with an empty `asset` and are linked
# by `assets.link_project`, which the service layer runs on load and before
# every edit, so the next save writes version 2.
#
# Clip crop (SPL-51) is an additive optional field, so the version stays 2: a clip's `crop`
# object `{"x","y","w","h"}` (fractions of the source frame, top-left origin) is written only
# when it is not the full frame, and a file without it loads with the full-frame default
# (an older build ignores the key it doesn't know). No migration is needed in either direction.
#
# Track flags (SPL-65): a track's optional `locked`, `hidden` and `muted` (lane header toggles) are written only when
# true, so the version stays 2 and an older build ignores them.
#
# Split metadata (SPL-116) is the same kind of change: a clip's optional `label`, `label_color`, `included`
# (written only when false) and `export_name` hold what a split project's segment had. The version stays 2.
#
# Version 3 (canvas, SPL-82): the project's optional `canvas` (an output ratio from `CANVASES`) is written only when
# one was chosen. `migrate` brings a version 1 or 2 file to 3 on load (no canvas: "not chosen", shown as 16:9), so
# the next save writes version 3. A build that only knows version 2 ignores `canvas` and writes version 2 back.
#
# Version 4 (per-clip fit, SPL-122): a media clip's optional `fit` ("letterbox" or "crop"; absent means "default",
# the export's fit) is written only when set, and the main track now honours `x`, `y`, `scale` and `opacity`. Those
# four were stored on every clip but ignored on the main track, so `_v3_to_v4` resets them there to the neutral values:
# a file never starts drawing differently because of numbers nobody could see take effect.
#
# Version 5 (chapters, SPL-153): the project's optional `chapters`, `{id, title, asset, at}` each, written only when
# there are some. A chapter is anchored to a moment of a recording (`asset`, `at` seconds into it), not to a time on
# the timeline, so it follows its content through every cut, move and trim (see `chapters.py`). Version 4 files have
# none, so `_v4_to_v5` only stamps the version. A build that only knows version 4 ignores `chapters` and drops them
# when it saves.
#
# Version 6 (clip fades, SPL-83): a media clip's optional `fade_in` and `fade_out` (seconds), written only when above
# 0: the picture fades from and to black (an overlay's to and from transparent) and the sound ramps, over that long at
# the clip's start and end. Version 5 files have none, so `_v5_to_v6` only stamps the version. A build that only
# knows version 5 ignores the fades and drops them when it saves.
#
# Version 7 (redactions, SPL-175, SPL-176): the project's optional `redactions`, `{id, asset, start, end, kind, region?}`
# each, written only when there are some. A redaction hides a span of a recording in the render: a `blur` or `box` over
# a `region` of the picture, or a `mute` or `bleep` of the sound. Like a chapter it is anchored to the recording
# (`asset`, `start` and `end` seconds into it), not to the timeline, so it follows its content through every cut, move
# and trim (see `redactions.py`). Version 6 files have none, so `_v6_to_v7` only stamps the version. A build that only
# knows version 6 ignores `redactions` and drops them when it saves, which UN-HIDES the content: do not open a project
# with redactions in an older build.
#
# Version 8 (loudness and ducking, SPL-90): the project's optional `loudness` (the integrated loudness in LUFS the
# export is normalised to), and a media clip's optional `duck` (dB the clip's sound is lowered by while the main
# track speaks), each written only when set. Version 7 files have neither, so `_v7_to_v8` only stamps the version. A
# build that only knows version 7 ignores both and drops them when it saves.
#
# Version 9 (clean sound and audio tracks, SPL-162, SPL-163): a media clip's optional `denoise` (noise reduction
# strength, 0 to 1) and `audio_tracks` (the 1-based numbers of the source's audio streams the clip plays, mixed; absent
# means all of them), each written only when set. Version 8 files have neither, so `_v8_to_v9` only stamps the
# version. A build that only knows version 8 ignores both and drops them when it saves.
#
# Version 10 (markers, SPL-79): the project's optional `markers`, `{id, name, asset, at}` each, written only when there
# are some. Stored like a chapter, anchored to a moment of a recording (see `markers.py`). Version 9 files have none,
# so `_v9_to_v10` only stamps the version. A build that only knows version 9 ignores `markers` and drops them when it
# saves.
#
# Version 11 (keyframes, SPL-84): a clip's optional `keyframes`, `{"x"|"y"|"scale"|"opacity"|"volume": [{"at", "value"}]}`
# (each list in strictly increasing `at`, seconds into the SOURCE like `in` and `out`, so a trim or a split needs no
# rewrite), written only when there are some. While a property has keyframes the render interpolates between them
# linearly and holds the first and last value outside them; the static `x`, `y`, `scale`, `opacity` and `gain` are
# ignored for it. Version 10 files have none, so `_v10_to_v11` only stamps the version. A build that only knows
# version 10 ignores `keyframes` and drops them when it saves.
#
# Version 12 (linked camera tracks, SPL-170): the project's optional `links`, `{id, primary, camera, source, offset,
# camera_duration}` each, written only when there are some. A link says a separate camera file (`camera`, an asset id)
# was recorded alongside a primary recording (`primary`), starting `offset` seconds after it (negative: before it).
# The clips of the link's own track (`linked_tracks.py`, id `link-<id>`) are derived from the primary's clips on the
# main track and rewritten by every save, so cutting, trimming, moving or removing a primary clip does the same to
# its camera clip. Version 11 files have none, so `_v11_to_v12` only stamps the version. A build that only knows
# version 11 ignores `links` and drops them when it saves, which leaves the camera track as plain clips.
#
# Version 13 (clip speed, SPL-121): a media clip's optional `speed` (0.25 to 4, 1 = normal), written only when not 1.
# `in` and `out` stay source seconds; the clip plays that stretch `speed` times as fast, so it lasts `(out - in) /
# speed` on the timeline (`Clip.duration`) and every layout, ripple and total uses that. Keyframes, chapters, markers
# and redactions stay anchored to source seconds. Version 12 files have none, so `_v12_to_v13` only stamps the version.
# A build that only knows version 12 ignores `speed` and drops it when it saves, which plays the clip at normal speed.
#
# Version 14 (linked clips, SPL-197, SPL-198): a clip's optional `link`, an id shared by the clips that belong together
# (the picture and the detached sound of one recording), written only when set. Linked clips are edited together by
# `timeline_ops` (trim, move, cut, delete) until `unlink_clips`; the id has no other meaning. Version 13 files have none,
# so `_v13_to_v14` only stamps the version. A build that only knows version 13 ignores `link` and drops it when it
# saves, which leaves the clips editable one by one.
FORMAT_VERSION = 14

MIN_SPEED, MAX_SPEED = 0.25, 4.0

KEYFRAME_PROPERTIES = ("x", "y", "scale", "opacity", "volume")

# The output ratios the editor offers and the export preset each one is (`presets.py`).
CANVASES: dict[str, str] = {"16:9": "youtube-1080p", "9:16": "vertical-1080", "1:1": "square-1080"}
DEFAULT_CANVAS = "16:9"

CLIP_FITS = ("default", "letterbox", "crop")  # "default": follow the export's fit
TRACK_KINDS = ("video", "audio")
TRANSITIONS = ("cut", "crossfade")
REDACTION_KINDS = ("blur", "box", "mute", "bleep")


class TimelineError(ValueError):
    """The request can't be applied to the timeline (bad path, bad range, ...)."""


@dataclass(frozen=True)
class Clip:
    id: str
    # Last known location of the file: its media id, the path relative to the
    # project's root directory. A hint: `asset` is the reference, and the asset
    # table says where the file is now.
    source: str
    in_point: float  # seconds into the source where the clip starts
    out_point: float  # seconds into the source where the clip ends
    # The asset id (`a_` + 16 hex digits, see `assets.py`) of a media clip's
    # file; "" for text clips and for clips from a version 1 file not yet linked.
    asset: str = ""
    start: float = 0.0  # where the clip begins on the track, in seconds
    gain: float = 1.0
    muted: bool = False
    # How this clip is joined to the one before it on the same track.
    transition: str = "cut"
    transition_duration: float = 0.0
    # Fade in and out (SPL-83): seconds over which the clip's picture and sound ramp up from its start and down to its
    # end. Media clips only. Their sum is kept within the clip's length when they are set (`timeline_ops`); a trim that
    # makes the clip shorter than that is handled at render time (`fades`).
    fade_in: float = 0.0
    fade_out: float = 0.0
    # Playback speed (SPL-121), `MIN_SPEED` to `MAX_SPEED`: the source stretch `in_point`..`out_point` plays this many
    # times as fast, with the pitch of the sound kept. `duration` is the time it takes on the timeline.
    speed: float = 1.0
    # Ducking (SPL-90): dB this clip's sound is lowered by while the main track's sound is loud (speech). 0 = off.
    duck: float = 0.0
    # Noise reduction (SPL-162): strength 0 (off) to 1, applied to this clip's sound at render.
    denoise: float = 0.0
    # Which audio streams of the source the clip plays, mixed (SPL-163): 1-based numbers, () = all of them.
    audio_tracks: tuple[int, ...] = ()
    # Overlay placement for clips on upper video tracks: where the clip's
    # centre sits as a fraction of the frame, its width as a fraction of the
    # frame width (1.0 = full width), and how opaque it is. The main track's
    # clips always fill the frame.
    x: float = 0.5
    y: float = 0.5
    scale: float = 1.0
    opacity: float = 1.0
    # Colour adjustment, applied to the clip's video (ffmpeg `eq` semantics:
    # brightness -1..1 around 0, contrast and saturation multipliers around 1).
    brightness: float = 0.0
    contrast: float = 1.0
    saturation: float = 1.0
    # Crop: the part of the source frame shown, as fractions of the source frame with the origin at
    # its top-left. The default is the full frame (no crop). Validated by `timeline_ops.check_crop`.
    crop_x: float = 0.0
    crop_y: float = 0.0
    crop_w: float = 1.0
    crop_h: float = 1.0
    # How a picture of another shape fills the frame: "letterbox", "crop" (cover and cut the overflow), or
    # "default" to follow the export's fit. One of `CLIP_FITS`.
    fit: str = "default"
    # A text clip ("text" kind) has no source file: it draws `text` for its
    # duration, `font_size` as a fraction of the frame height, in `color`.
    kind: str = "media"
    text: str = ""
    font_size: float = 0.08
    color: str = "#ffffff"
    # Split metadata (SPL-116): a clip cut from a recording by the split tools is one segment. All four are
    # optional and written only when set: `label` is its display text, `label_color` its band colour
    # (`#rrggbb`; `color` above is a text clip's), `included` whether "each segment as its own file" writes it,
    # `export_name` the output file name without extension (None: the numbered default).
    label: str = ""
    label_color: str | None = None
    included: bool = True
    export_name: str | None = None
    # Animated properties (`KEYFRAME_PROPERTIES`): `(property, at, value)` rows, sorted by property then `at`, `at`
    # being seconds into the source. See `keyframe_points`.
    keyframes: tuple[tuple[str, float, float], ...] = ()
    # Link group (SPL-198): clips with the same non-empty `link` are edited together (see `clip_links.py`).
    link: str = ""

    def keyframe_points(self, prop: str) -> tuple[tuple[float, float], ...]:
        """The `(at, value)` keyframes of `prop`, in time order (empty: the property is not animated)."""
        return tuple((at, value) for p, at, value in self.keyframes if p == prop)

    @property
    def fades(self) -> tuple[float, float]:
        """The fade-in and fade-out as rendered: each at most the clip's length, together at most the clip's length."""
        length = self.duration
        fade_in = min(self.fade_in, length)
        return fade_in, min(self.fade_out, length - fade_in)

    @property
    def cropped(self) -> bool:
        return (self.crop_x, self.crop_y, self.crop_w, self.crop_h) != (0.0, 0.0, 1.0, 1.0)

    @property
    def crop(self) -> dict[str, float] | None:
        """The crop as `{"x","y","w","h"}`, or None for the full frame."""
        if not self.cropped:
            return None
        return {"x": self.crop_x, "y": self.crop_y, "w": self.crop_w, "h": self.crop_h}

    @property
    def source_span(self) -> float:
        """Seconds of the source the clip plays (`out_point - in_point`), whatever its speed."""
        return self.out_point - self.in_point

    @property
    def duration(self) -> float:
        """Seconds the clip takes on the timeline: its source span divided by its speed."""
        return (self.out_point - self.in_point) / self.speed

    def timeline_at(self, source_time: float) -> float:
        """Where `source_time` (seconds into the source) falls on the timeline."""
        return self.start + (source_time - self.in_point) / self.speed

    def source_at(self, timeline_time: float) -> float:
        """The second of the source shown at `timeline_time`."""
        return self.in_point + (timeline_time - self.start) * self.speed

    @property
    def end(self) -> float:
        return self.start + self.duration


@dataclass(frozen=True)
class Track:
    id: str
    kind: str = "video"
    clips: tuple[Clip, ...] = ()
    # A magnetic track keeps its clips back to back in list order (the main
    # video track). Other tracks place clips at any start time; clips on one
    # track may not overlap. Files from before this field load as magnetic.
    magnetic: bool = True
    # Lane toggles (ux-spec #timeline). `locked`: no edit may touch the track's clips. `hidden`: a video track is not
    # drawn in the preview or the export (never the main track). `muted`: its audio is not heard. All off by default.
    locked: bool = False
    hidden: bool = False
    muted: bool = False

    @property
    def end(self) -> float:
        return max((c.end for c in self.clips), default=0.0)


@dataclass(frozen=True)
class Chapter:
    """A titled point in the finished video, anchored to a moment of a recording: `at` seconds into `asset`. Where it
    falls on the timeline is worked out from the clips (`chapters.resolve`), so editing the clips re-times it."""

    id: str
    title: str
    asset: str
    at: float


@dataclass(frozen=True)
class Marker:
    """A named flag on the timeline, anchored like a chapter: `at` seconds into `asset` (see `markers.py`)."""

    id: str
    name: str
    asset: str
    at: float


@dataclass(frozen=True)
class Redaction:
    """A span of a recording hidden in the render: `start` to `end` seconds into `asset`. `kind` is one of
    `REDACTION_KINDS`; `blur` and `box` carry a `region` (x, y, w, h: fractions of the source frame with the origin
    at its top-left, like a clip's crop), `mute` and `bleep` have none."""

    id: str
    asset: str
    start: float
    end: float
    kind: str
    region: tuple[float, float, float, float] | None = None


@dataclass(frozen=True)
class CameraLink:
    """A camera file linked to a primary recording (see `linked_tracks.py`): primary time `t` is camera time
    `t - offset`. `source` is the camera file's last known media id (a hint, like a clip's), `camera_duration` how
    long the camera file is."""

    id: str
    primary: str  # asset id of the primary recording
    camera: str  # asset id of the camera file
    source: str
    offset: float
    camera_duration: float


@dataclass(frozen=True)
class Project:
    tracks: tuple[Track, ...] = field(default_factory=tuple)
    # The stored revision this value was loaded at or saved as (0 for a project never saved). Stamped
    # by the `ProjectStore`, which owns it; editing functions build new `Project`s without it and the
    # store ignores whatever they carry. Not part of equality: two projects with the same tracks are equal.
    revision: int = field(default=0, compare=False)
    # The output ratio chosen for the project (a key of `CANVASES`); None until one is chosen. Renders and previews
    # without an explicit preset or size use its preset; with None they keep the first clip's size.
    canvas: str | None = None
    chapters: tuple[Chapter, ...] = ()
    markers: tuple[Marker, ...] = ()
    redactions: tuple[Redaction, ...] = ()
    links: tuple[CameraLink, ...] = ()
    # The integrated loudness (LUFS) the render normalises the whole mix to; None leaves the levels as mixed.
    loudness: float | None = None

    @property
    def canvas_ratio(self) -> str:
        """The ratio to show: the chosen canvas, else 16:9."""
        return self.canvas or DEFAULT_CANVAS

    @property
    def canvas_preset(self) -> str | None:
        """The export preset the chosen canvas stands for (None: no canvas chosen)."""
        return CANVASES[self.canvas] if self.canvas else None

    @property
    def duration(self) -> float:
        return max((t.end for t in self.tracks), default=0.0)


def new_id() -> str:
    return uuid.uuid4().hex[:8]


def empty_project() -> Project:
    """A project with the one video track Phase 2 edits."""
    return Project(tracks=(Track(id=new_id(), kind="video"),))


def source_media_id(media: MediaStore, source: str) -> str:
    """The canonical media id of a clip's `source`, as stored in a project file.

    Raises `OutsideRootError` if it would leave the store, so a crafted project
    file or API call can't make the render read arbitrary files.
    """
    try:
        return media.resolve(source, strict=True)
    except MediaOutsideRootError:
        raise OutsideRootError(f"source {source!r} is outside the project directory") from None


def validate_name(name: str) -> None:
    """Raise `TimelineError` unless `name` is usable as a timeline project name."""
    if not name or "/" in name or "\\" in name or name.startswith("."):
        raise TimelineError(f"invalid project name {name!r}")


# --- serialisation ----------------------------------------------------------


def ms(seconds: float) -> float:
    """`seconds` rounded to a millisecond, for OUTPUT only (sums of floats show as 123.36000000000013 otherwise).
    What is stored in the timeline file is never rounded, so `plan_hash`es and saved files are unchanged."""
    return round(seconds, 3) + 0.0  # + 0.0: no "-0.0"


def shown_crop(crop: dict[str, float] | None) -> dict[str, float] | None:
    """A crop box for output: fractions of the frame to 6 digits (finer than a pixel of any real source)."""
    return None if crop is None else {k: round(v, 6) + 0.0 for k, v in crop.items()}


def _redaction_to_dict(r: Redaction) -> dict[str, Any]:
    return {
        "id": r.id,
        "asset": r.asset,
        "start": r.start,
        "end": r.end,
        "kind": r.kind,
        **({"region": dict(zip("xywh", r.region, strict=True))} if r.region else {}),
    }


def _redaction_from_dict(raw: dict[str, Any]) -> Redaction:
    region = raw.get("region")
    kind = str(raw["kind"])
    if kind not in REDACTION_KINDS:
        raise ValueError(f"unknown redaction kind {kind!r}")
    return Redaction(
        id=str(raw["id"]),
        asset=str(raw["asset"]),
        start=float(raw["start"]),
        end=float(raw["end"]),
        kind=kind,
        region=None if region is None else tuple(float(region[k]) for k in "xywh"),  # type: ignore[arg-type]
    )


def _link_to_dict(link: CameraLink) -> dict[str, Any]:
    return {
        "id": link.id,
        "primary": link.primary,
        "camera": link.camera,
        "source": link.source,
        "offset": link.offset,
        "camera_duration": link.camera_duration,
    }


def _link_from_dict(raw: dict[str, Any]) -> CameraLink:
    return CameraLink(
        id=str(raw["id"]),
        primary=str(raw["primary"]),
        camera=str(raw["camera"]),
        source=str(raw.get("source", "")),
        offset=float(raw["offset"]),
        camera_duration=float(raw["camera_duration"]),
    )


def to_dict(project: Project) -> dict[str, Any]:
    return {
        "version": FORMAT_VERSION,
        **({"canvas": project.canvas} if project.canvas else {}),
        **({"loudness": project.loudness} if project.loudness is not None else {}),
        **(
            {"chapters": [{"id": c.id, "title": c.title, "asset": c.asset, "at": c.at} for c in project.chapters]}
            if project.chapters
            else {}
        ),
        **(
            {"markers": [{"id": m.id, "name": m.name, "asset": m.asset, "at": m.at} for m in project.markers]}
            if project.markers
            else {}
        ),
        **({"redactions": [_redaction_to_dict(r) for r in project.redactions]} if project.redactions else {}),
        **({"links": [_link_to_dict(link) for link in project.links]} if project.links else {}),
        "tracks": [
            {
                "id": t.id,
                "kind": t.kind,
                "magnetic": t.magnetic,
                **({"locked": True} if t.locked else {}),
                **({"hidden": True} if t.hidden else {}),
                **({"muted": True} if t.muted else {}),
                "clips": [
                    {
                        "id": c.id,
                        # Text clips have no file; an unlinked media clip is one with a source but no asset.
                        **({"asset": c.asset} if c.asset else {}),
                        "source": c.source,
                        "in": c.in_point,
                        "out": c.out_point,
                        "start": c.start,
                        "gain": c.gain,
                        "muted": c.muted,
                        "transition": c.transition,
                        "transition_duration": c.transition_duration,
                        **({"fade_in": c.fade_in} if c.fade_in else {}),
                        **({"fade_out": c.fade_out} if c.fade_out else {}),
                        **({"speed": c.speed} if c.speed != 1.0 else {}),
                        **({"duck": c.duck} if c.duck else {}),
                        **({"denoise": c.denoise} if c.denoise else {}),
                        **({"audio_tracks": list(c.audio_tracks)} if c.audio_tracks else {}),
                        **({"link": c.link} if c.link else {}),
                        "x": c.x,
                        "y": c.y,
                        "scale": c.scale,
                        "opacity": c.opacity,
                        "brightness": c.brightness,
                        "contrast": c.contrast,
                        "saturation": c.saturation,
                        **({"crop": c.crop} if c.cropped else {}),
                        **({"fit": c.fit} if c.fit != "default" else {}),
                        "kind": c.kind,
                        "text": c.text,
                        "font_size": c.font_size,
                        "color": c.color,
                        **({"label": c.label} if c.label else {}),
                        **({"label_color": c.label_color} if c.label_color is not None else {}),
                        **({} if c.included else {"included": False}),
                        **({"export_name": c.export_name} if c.export_name is not None else {}),
                        **({"keyframes": keyframes_to_dict(c.keyframes)} if c.keyframes else {}),
                    }
                    for c in t.clips
                ],
            }
            for t in project.tracks
        ],
    }


def keyframes_to_dict(rows: tuple[tuple[str, float, float], ...]) -> dict[str, list[dict[str, float]]]:
    out: dict[str, list[dict[str, float]]] = {}
    for prop, at, value in rows:
        out.setdefault(prop, []).append({"at": at, "value": value})
    return out


def _keyframes_from_dict(raw: Any) -> tuple[tuple[str, float, float], ...]:
    if not isinstance(raw, dict):
        return ()
    return tuple((prop, float(k["at"]), float(k["value"])) for prop in KEYFRAME_PROPERTIES for k in raw.get(prop, ()))


def _crop_from_dict(raw: Any) -> dict[str, float]:
    """The `crop_*` fields of a clip from its optional `crop` object (full frame when absent)."""
    if not isinstance(raw, dict):
        return {}
    return {
        "crop_x": float(raw.get("x", 0.0)),
        "crop_y": float(raw.get("y", 0.0)),
        "crop_w": float(raw.get("w", 1.0)),
        "crop_h": float(raw.get("h", 1.0)),
    }


def _v2_to_v3(data: dict[str, Any]) -> dict[str, Any]:
    # Version 2 had no canvas: a stray key is not a choice anyone made.
    return {k: v for k, v in data.items() if k != "canvas"}


def _v3_to_v4(data: dict[str, Any]) -> dict[str, Any]:
    neutral = {"x": 0.5, "y": 0.5, "scale": 1.0, "opacity": 1.0}

    def fix(t: Any) -> Any:
        if not isinstance(t, dict) or t.get("kind", "video") != "video" or not t.get("magnetic", True):
            return t
        clips = [
            {**c, **neutral} if isinstance(c, dict) and c.get("kind", "media") == "media" else c
            for c in t.get("clips", [])
        ]
        return {**t, "clips": clips}

    tracks = data.get("tracks")
    return {**data, "tracks": [fix(t) for t in tracks]} if isinstance(tracks, list) else dict(data)


# One step per version: MIGRATIONS[n] turns a version n file into a version n + 1 one. Version 1 to 2 changes no key
# the model reads (the clips' missing `asset` is filled by `assets.link_project`), so it only stamps the version.
MIGRATIONS = {
    1: lambda data: dict(data),
    2: _v2_to_v3,
    3: _v3_to_v4,
    4: lambda data: dict(data),
    5: lambda data: dict(data),
    6: lambda data: dict(data),
    7: lambda data: dict(data),
    8: lambda data: dict(data),
    9: lambda data: dict(data),
    10: lambda data: dict(data),
    11: lambda data: dict(data),
    12: lambda data: dict(data),
    13: lambda data: dict(data),
}


def migrate(data: dict[str, Any]) -> dict[str, Any]:
    """`data` (a timeline file's content) brought to `FORMAT_VERSION`, as a new dict. A file with no version is
    version 1; one newer than this build is returned as it is (read as far as it is understood)."""
    version = data.get("version", 1)
    if not isinstance(version, int) or isinstance(version, bool):
        return data
    while version < FORMAT_VERSION:
        data = {**MIGRATIONS[version](data), "version": version + 1}
        version += 1
    return data


def _speed_from_dict(value: Any) -> float:
    speed = float(value)
    if not math.isfinite(speed) or speed <= 0:
        raise ValueError(f"clip speed must be above 0, not {value!r}")
    return speed


def from_dict(data: dict[str, Any]) -> Project:
    data = migrate(data)
    tracks = []
    for t in data["tracks"]:
        kind = str(t.get("kind", "video"))
        if kind not in TRACK_KINDS:
            raise ValueError(f"unknown track kind {kind!r}")
        clips = tuple(
            Clip(
                id=str(c["id"]),
                asset=str(c.get("asset", "")),
                source=str(c.get("source", "")),
                in_point=float(c["in"]),
                out_point=float(c["out"]),
                start=float(c.get("start", 0.0)),
                gain=float(c.get("gain", 1.0)),
                muted=bool(c.get("muted", False)),
                transition=str(c.get("transition", "cut")),
                transition_duration=float(c.get("transition_duration", 0.0)),
                fade_in=float(c.get("fade_in", 0.0)),
                fade_out=float(c.get("fade_out", 0.0)),
                speed=_speed_from_dict(c.get("speed", 1.0)),
                duck=float(c.get("duck", 0.0)),
                denoise=float(c.get("denoise", 0.0)),
                audio_tracks=tuple(int(n) for n in c.get("audio_tracks", ())),
                x=float(c.get("x", 0.5)),
                y=float(c.get("y", 0.5)),
                scale=float(c.get("scale", 1.0)),
                opacity=float(c.get("opacity", 1.0)),
                brightness=float(c.get("brightness", 0.0)),
                contrast=float(c.get("contrast", 1.0)),
                saturation=float(c.get("saturation", 1.0)),
                **_crop_from_dict(c.get("crop")),
                fit=str(c.get("fit", "default")),
                kind=str(c.get("kind", "media")),
                text=str(c.get("text", "")),
                font_size=float(c.get("font_size", 0.08)),
                color=str(c.get("color", "#ffffff")),
                label=str(c.get("label", "")),
                label_color=None if c.get("label_color") is None else str(c["label_color"]),
                included=bool(c.get("included", True)),
                export_name=None if c.get("export_name") is None else str(c["export_name"]),
                keyframes=_keyframes_from_dict(c.get("keyframes")),
                link=str(c.get("link", "")),
            )
            for c in t.get("clips", [])
        )
        tracks.append(
            Track(
                id=str(t["id"]),
                kind=kind,
                clips=clips,
                magnetic=bool(t.get("magnetic", True)),
                locked=bool(t.get("locked", False)),
                hidden=bool(t.get("hidden", False)),
                muted=bool(t.get("muted", False)),
            )
        )
    canvas = data.get("canvas")
    if canvas is not None and canvas not in CANVASES:
        raise ValueError(f"unknown canvas {canvas!r}")
    chapters = tuple(
        Chapter(id=str(c["id"]), title=str(c["title"]), asset=str(c["asset"]), at=float(c["at"]))
        for c in data.get("chapters", [])
    )
    markers = tuple(
        Marker(id=str(m["id"]), name=str(m["name"]), asset=str(m["asset"]), at=float(m["at"]))
        for m in data.get("markers", [])
    )
    loudness = data.get("loudness")
    redactions = tuple(_redaction_from_dict(r) for r in data.get("redactions", []))
    return Project(
        tracks=tuple(tracks),
        canvas=canvas,
        chapters=chapters,
        markers=markers,
        redactions=redactions,
        links=tuple(_link_from_dict(r) for r in data.get("links", [])),
        loudness=None if loudness is None else float(loudness),
    )


class ProjectNotFoundError(TimelineError):
    """No timeline project with that name exists in the directory."""


class ProjectExistsError(TimelineError):
    """A timeline project with that name already exists."""


class OutsideRootError(TimelineError):
    """A path resolves outside the project directory."""


class SourceNotFoundError(TimelineError):
    """A clip's source file doesn't exist."""


class AssetNotFoundError(TimelineError):
    """No asset with that id is in the workspace's asset table."""


class OutputExistsError(TimelineError):
    """The render output exists and overwriting wasn't asked for."""
