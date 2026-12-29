"""Render a timeline `Project` to a single video file with ffmpeg.

The picture is built bottom-up on a black canvas as long as the project:

1. The main track (the first video track, when it is magnetic) is normalised
   to the first clip's size, frame rate and audio format and joined pairwise
   with `concat` for cuts or `xfade`/`acrossfade` for crossfades.
2. Every clip on any other video track is overlaid at its own start time with
   its own position, size and opacity, in track order (later tracks on top).
3. A clip's own `fit` (letterbox or crop to fill) overrides the export's. A main-track clip's `scale`, `x`, `y`
   and `opacity` place its fitted picture on a black frame of its own, so the join still sees full frames
   (the defaults skip that step and give the plain padded picture).
4. A cropped clip (`Clip.crop`, fractions of the source frame) is cut to its region first, in source
   pixels, before it is scaled to fit the frame or overlaid; it then fits like any other clip.
   Clips with a colour adjustment get ffmpeg's `eq` filter (brightness,
   contrast, saturation), before padding or overlaying.
5. Redactions (`redactions.py`): a blur or box over a region of a clip's picture is drawn on the clip's own frame,
   before it is cropped or fitted, for the time the redaction overlaps the clip; a mute or bleep acts on the finished
   mix. They are anchored to the recording, so every clip of it is covered.
6. Audio: each clip's sound (the main track's already joined) gets its gain
   (muted clips contribute silence), is delayed to its start time, and all of
   it is summed with `amix` at unchanged levels. A clip with `audio_tracks` plays only those audio streams of
   its source, mixed (all of them by default); a clip with `denoise` is then cleaned (`afftdn`, with the noise floor
   measured from the recording by `prepare`); a clip with `duck` is then compressed by the main track's sound
   (sidechain). A project with a loudness target is rendered twice: once for the sound alone, to measure it, then for
   real with the gain that reaches the target (`measure_loudness`).

Each clip is its own `-ss/-t` input, so ffmpeg only decodes the part used.
`build_filter_graph` is pure (it only needs probed media info) so the graph can
be unit tested without ffmpeg; `render` probes, runs ffmpeg and reports
progress.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import tempfile
import threading
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from typing import Any

from split_video import assets, presets, redactions, timeline_ops, transcribe
from split_video import captions as captions_module
from split_video.ffmpeg import (
    ExtractError,
    MediaInfo,
    StallWatchdog,
    _require_binary,
    run_command,
    spawn,
    stall_seconds,
    stop_on_cancel,
)
from split_video.jobs import CancelToken
from split_video.media_store import MediaStore
from split_video.timeline import Clip, Project, TimelineError, Track

FPS = presets.DEFAULT_FPS
AUDIO_RATE = 48000
# A hard cut that jumps inside one recording (a cut made by words or silence: the next clip does not continue where
# the last one stopped) joins two unrelated waveforms, which clicks. Each side of such a join gets this short fade
# (seconds, at most a quarter of the clip), so the sound passes through zero at the join. Durations do not change, so
# picture and sound stay in sync. Joins that continue the source, other assets and crossfades are left alone.
JOIN_FADE_SECONDS = 0.02
DEFAULT_SIZE = (1280, 720)  # canvas when the project has no video file to take a size from

_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/TTF/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
    "/Library/Fonts/Arial.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
)


def find_font() -> str:
    """A TrueType font file for text clips: `$SPLIT_VIDEO_FONT` if set, else the first common one."""
    candidates = [os.environ["SPLIT_VIDEO_FONT"]] if os.environ.get("SPLIT_VIDEO_FONT") else []
    for path in [*candidates, *_FONT_CANDIDATES]:
        if os.path.isfile(path):
            return path
    raise TimelineError(
        "no font found for text clips; install a TrueType font (e.g. fonts-dejavu-core) "
        "or point SPLIT_VIDEO_FONT at one"
    )


def _quote(text: str) -> str:
    """`text` as one single-quoted ffmpeg filter option value."""
    return "'" + text.replace("'", "'\\''") + "'"


@dataclass(frozen=True)
class Plan:
    """The ffmpeg inputs and filter graph for a project."""

    clips: list[Clip]  # media clips, one per `-i`, in input order
    graph: str
    video_label: str
    audio_label: str
    width: int
    height: int
    fps: int = FPS


def _main_track(project: Project) -> Track | None:
    first = next((t for t in project.tracks if t.kind == "video"), None)
    return first if first is not None and first.magnetic and first.clips else None


def _audio_clips(project: Project) -> list[Clip]:
    clips: list[Clip] = []
    for track in project.tracks:
        if track.kind == "audio":
            clips.extend(sorted(track.clips, key=lambda c: c.start))
    return clips


def _overlay_clips(project: Project, main: Track | None) -> list[Clip]:
    clips: list[Clip] = []
    for track in project.tracks:
        if track.kind == "video" and track is not main:
            clips.extend(sorted(track.clips, key=lambda c: c.start))
    return clips


def _fmt_audio() -> str:
    return f"aresample={AUDIO_RATE},aformat=sample_fmts=fltp:channel_layouts=stereo"


def _eq(clip: Clip) -> str:
    """The colour-adjustment filter for a clip, with its leading comma, or
    nothing when every value is at its neutral setting."""
    if (clip.brightness, clip.contrast, clip.saturation) == (0.0, 1.0, 1.0):
        return ""
    return f",eq=brightness={clip.brightness:g}:contrast={clip.contrast:g}:saturation={clip.saturation:g}"


def _even(n: float) -> int:
    return max(2, round(n / 2) * 2)


def _crop(clip: Clip, info: MediaInfo) -> tuple[str, int, int]:
    """The `crop` filter (with its leading comma, or nothing) for a clip and the size of the picture after it.

    The fractions are applied to the source's pixel size and rounded to even numbers (yuv420p), staying inside
    the frame."""
    iw, ih = info.width or 0, info.height or 0
    if not clip.cropped or not iw or not ih:
        return "", iw, ih
    cw, ch = min(_even(iw * clip.crop_w), iw // 2 * 2), min(_even(ih * clip.crop_h), ih // 2 * 2)
    cx = min(_even(iw * clip.crop_x) if clip.crop_x else 0, iw - cw)
    cy = min(_even(ih * clip.crop_y) if clip.crop_y else 0, ih - ch)
    return f",crop={cw}:{ch}:{cx}:{cy}", cw, ch


def _fit(cw: int, ch: int, width: int, height: int, cropped: bool, fit: str = "letterbox") -> str:
    """The scale-to-fit filter. With `fit="crop"` an uncropped picture is scaled to cover the frame and the overflow
    is cut off, centered, so there are no bars. A cropped picture whose aspect matches the frame to within the rounding of
    the crop (2 source pixels: it was rounded to even sizes) fills it exactly, a barely visible stretch,
    instead of leaving a bar a pixel or two wide."""
    if fit == "crop" and not cropped:
        return f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height}"
    if cropped and cw and ch:
        ratio = min(width / cw, height / ch)
        if abs(cw - width / ratio) <= 2 and abs(ch - height / ratio) <= 2:
            return f"scale={width}:{height}"
    return f"scale={width}:{height}:force_original_aspect_ratio=decrease"


def _clip_fit(clip: Clip, fit: str) -> str:
    """The fit a clip is drawn with: its own, or the export's when it has none (`"default"`)."""
    return fit if clip.fit == "default" else clip.fit


def _placed(clip: Clip) -> bool:
    """Whether a main-track clip is moved, scaled or faded (otherwise it just fills the frame)."""
    animated = any(clip.keyframe_points(p) for p in ("x", "y", "scale", "opacity"))
    return animated or (clip.scale, clip.x, clip.y, clip.opacity) != (1.0, 0.5, 0.5, 1.0)


def _kf(clip: Clip, prop: str, base: float, var: str = "t") -> str | None:
    """The clip's keyframes of `prop` (SPL-84) as an ffmpeg expression of the time `var` (`t`, or `T` in `geq`) that
    interpolates linearly between them and holds the first and last value outside them; None when it has none.
    Keyframes are in source seconds, so a clip's speed stretches them; `base` is the filter time at which the clip's
    `in_point` is shown (the clip's start for a stream that carries timeline timestamps, 0 for one that restarts at
    0)."""
    points = clip.keyframe_points(prop)
    if not points:
        return None
    times = [(at - clip.in_point) / clip.speed + base for at, _ in points]
    values = [v for _, v in points]
    expr = f"{values[-1]:.6g}"
    for i in range(len(points) - 2, -1, -1):
        t0, t1, v0, v1 = times[i], times[i + 1], values[i], values[i + 1]
        expr = f"if(lt({var},{t1:.6f}),{v0:.6g}+({v1 - v0:.6g})*({var}-({t0:.6f}))/{t1 - t0:.6f},{expr})"
    return f"if(lt({var},{times[0]:.6f}),{values[0]:.6g},{expr})"


def _centred(centre: str, size: str) -> str:
    """`centre` (pixels, maybe a quoted expression) minus half of the overlay's `size` (`w` or `h`)."""
    return f"{centre[:-1]}-{size}/2'" if centre.startswith("'") else f"{centre}-{size}/2"


def _kf_scale(clip: Clip, base: float) -> str:
    """The filter that scales the picture by the clip's `scale` keyframes, frame by frame (empty without them)."""
    expr = _kf(clip, "scale", base)
    if expr is None:
        return ""
    return f",scale=w='max(2,trunc(iw*({expr})/2)*2)':h='max(2,trunc(ih*({expr})/2)*2)':eval=frame"


def _opacity(clip: Clip, base: float) -> str:
    """The filter chain suffix that sets the clip's picture opacity: static, or per frame from the keyframes."""
    expr = _kf(clip, "opacity", base, "T")
    if expr is not None:
        return f",format=yuva420p,geq=lum='lum(X,Y)':cb='cb(X,Y)':cr='cr(X,Y)':a='alpha(X,Y)*({expr})'"
    return f",format=yuva420p,colorchannelmixer=aa={clip.opacity:g}" if clip.opacity != 1.0 else ""


def _position(clip: Clip, width: int, height: int, base: float) -> tuple[str, str]:
    """The centre of the clip as ffmpeg expressions in pixels (quoted when animated)."""
    px, py = _kf(clip, "x", base), _kf(clip, "y", base)
    return (
        f"{width * clip.x:g}" if px is None else f"'{width}*({px})'",
        f"{height * clip.y:g}" if py is None else f"'{height}*({py})'",
    )


def _text_colour(clip: Clip) -> str:
    alpha = _kf(clip, "opacity", clip.start)
    if alpha is None:
        return f"fontcolor={clip.color}@{clip.opacity:g}"
    return f"fontcolor={clip.color}:alpha='{alpha}'"


def _text_outline(clip: Clip, size: int) -> str:
    """A thin outline around a burned title so it reads on any picture: black, or white around dark text."""
    rgb = clip.color.lstrip("#")
    luma = (0.299 * int(rgb[0:2], 16) + 0.587 * int(rgb[2:4], 16) + 0.114 * int(rgb[4:6], 16)) / 255
    colour = "#ffffff" if luma < 0.4 else "#000000"
    alpha = "" if _kf(clip, "opacity", clip.start) is not None else f"@{clip.opacity:g}"
    return f"borderw={max(1, round(size * 0.05))}:bordercolor={colour}{alpha}"


def _volume(clip: Clip) -> str:
    """The `volume` filter of a clip's sound (whose timestamps start at 0): its gain, or the `volume` keyframes."""
    if clip.muted:
        return "volume=0"
    expr = _kf(clip, "volume", 0.0)
    return f"volume={clip.gain:g}" if expr is None else f"volume='{expr}':eval=frame"


# Noise reduction (SPL-162): `afftdn` takes away up to `strength * DENOISE_MAX_DB` dB of steady noise, below the noise
# floor `measure_noise_floor` found in the recording (DEFAULT_NOISE_FLOOR when it could not).
DENOISE_MAX_DB = 40.0
DEFAULT_NOISE_FLOOR = -50.0
NOISE_FLOOR_RANGE = (-80.0, -20.0)  # what afftdn accepts for `nf`
NOISE_PROBE_SECONDS = 300  # how much of a recording is listened to for its noise floor
NOISE_WINDOW_SECONDS = 0.1
NOISE_QUANTILE = 0.1  # the noise floor is the level of the quietest tenth of the windows


def _denoise(clip: Clip, floors: dict[str, float] | None) -> str:
    """The noise reduction filter of a clip with its leading comma, or nothing when it is off."""
    if clip.denoise <= 0:
        return ""
    floor = (floors or {}).get(clip.asset or clip.source, DEFAULT_NOISE_FLOOR)
    floor = min(max(floor, NOISE_FLOOR_RANGE[0]), NOISE_FLOOR_RANGE[1])
    return f",afftdn=nr={max(0.01, clip.denoise * DENOISE_MAX_DB):.2f}:nf={floor:.1f}"


def _sound_source(clip: Clip, i: int, info: MediaInfo, parts: list[str]) -> str:
    """The filter input (with its brackets) carrying the sound of clip input `i`: the one audio stream of a single-stream
    file (as ever), the chosen stream of a multi-stream one, or the chosen streams (all by default) mixed, whose helper
    parts are appended to `parts`. `TimelineError` for a stream the file does not have."""
    count = len(info.audio_tracks) or 1
    chosen = list(clip.audio_tracks) or list(range(1, count + 1))
    missing = [t for t in chosen if t > count]
    if missing:
        raise TimelineError(
            f"clip {clip.id} plays audio track {missing[0]}, but {clip.source} has {count} audio "
            f"stream{'s' if count != 1 else ''}"
        )
    if count == 1:
        return f"[{i}:a]"
    if len(chosen) == 1:
        return f"[{i}:a:{chosen[0] - 1}]"
    for t in chosen:
        parts.append(f"[{i}:a:{t - 1}]{_fmt_audio()}[s{i}_{t}]")
    parts.append(f"{''.join(f'[s{i}_{t}]' for t in chosen)}amix=inputs={len(chosen)}:normalize=0[sm{i}]")
    return f"[sm{i}]"


def _has_sound(clip: Clip, infos: dict[str, MediaInfo]) -> bool:
    return not clip.muted and infos[clip.source].has_audio


# Ducking (SPL-90): `sidechaincompress` lowers the clip while the main track's peaks are above DUCK_THRESHOLD (linear,
# -40 dBFS, so any speech counts; `detection=peak` because the default rms detection works on the squared signal, which
# doubles every level in dB). Speech peaks sit about DUCK_SPEECH_DB above it, and the compressor's reduction above the
# threshold is `over * (1 - 1 / ratio)`, so the ratio is picked to lower typical speech by the asked-for dB. The
# depth therefore follows how loud the speech is: it is "about" that many dB, not exactly.
DUCK_THRESHOLD = 0.01
DUCK_SPEECH_DB = 25.0
DUCK_ATTACK_MS = 30
DUCK_RELEASE_MS = 400


def _duck(db: float) -> str:
    """The `sidechaincompress` filter that lowers a stream by about `db` while its sidechain speaks."""
    ratio = min(20.0, 1.0 / (1.0 - min(db, 19.0) / DUCK_SPEECH_DB))
    return (
        f"sidechaincompress=threshold={DUCK_THRESHOLD}:ratio={ratio:.2f}:attack={DUCK_ATTACK_MS}:"
        f"release={DUCK_RELEASE_MS}:makeup=1:knee=1:detection=peak"
    )


def _gain(clip: Clip) -> str:
    return "0" if clip.muted else f"{clip.gain:g}"


def _picture_fades(clip: Clip, offset: float = 0.0, *, alpha: bool = False) -> str:
    """The `fade` filters of the clip's fade in and out (SPL-83), as a filter chain suffix. They fade to and from black,
    or with `alpha` the picture's transparency (an overlay). `offset` is where the clip's picture starts in the
    timestamps the filter sees: the main chain restarts them at 0, an overlay's carry its timeline start."""
    fade_in, fade_out = clip.fades
    mode = ":alpha=1" if alpha else ""
    out = ""
    if fade_in > 0:
        out += f",fade=t=in:st={offset:.3f}:d={fade_in:.3f}{mode}"
    if fade_out > 0:
        out += f",fade=t=out:st={offset + clip.duration - fade_out:.3f}:d={fade_out:.3f}{mode}"
    return out


def _speed_pts(clip: Clip, offset: str = "") -> str:
    """The `setpts` filter that restarts a clip's picture at 0 and plays it at the clip's speed. `offset` is an extra
    term for the timestamps (an overlay's start on the timeline)."""
    divide = f"/{clip.speed:g}" if clip.speed != 1.0 else ""
    return f"setpts=(PTS-STARTPTS){divide}{offset}" if divide else f"setpts=PTS-STARTPTS{offset}"


def _tempo(clip: Clip) -> str:
    """The `atempo` filters that play a clip's sound at its speed with the pitch kept, with a leading comma (nothing at
    normal speed). Each `atempo` takes 0.5 to 2, so a speed outside that is a chain of two."""
    speed = clip.speed
    if speed == 1.0:
        return ""
    if speed > 2.0:
        return f",atempo=2.0,atempo={speed / 2.0:.6f}"
    if speed < 0.5:
        return f",atempo=0.5,atempo={speed / 0.5:.6f}"
    return f",atempo={speed:.6f}"


def _sound_fades(clip: Clip) -> str:
    """The `afade` filters of the clip's fade in and out, on a stream that starts at 0."""
    fade_in, fade_out = clip.fades
    out = ""
    if fade_in > 0:
        out += f",afade=t=in:st=0:d={fade_in:.3f}"
    if fade_out > 0:
        out += f",afade=t=out:st={clip.duration - fade_out:.3f}:d={fade_out:.3f}"
    return out


def is_jump_cut(before: Clip, after: Clip) -> bool:
    """Whether `after` follows `before` by a hard cut that jumps inside one recording (same asset, the source does not
    continue), so the audio gets the join fade (`JOIN_FADE_SECONDS`)."""
    return (
        before.kind == "media"
        and after.kind == "media"
        and bool(before.asset)
        and before.asset == after.asset
        and after.transition != "crossfade"
        and abs(after.in_point - before.out_point) > 0.001
    )


BLEEP_HZ = 1000
BLEEP_GAIN = 2.0  # the sine source peaks at 0.125, so the bleep peaks at 0.25 (about -12 dBFS)
BLUR_MIN_BLOCK = 10  # pixels: a blurred region is pixelated into blocks at least this big, then smoothed


def _region_px(region: tuple[float, float, float, float], info: MediaInfo) -> tuple[int, int, int, int]:
    """A redaction region (fractions of the source frame) as even pixel `x, y, w, h` inside the frame."""
    iw, ih = (info.width or 0) // 2 * 2, (info.height or 0) // 2 * 2
    x, y, w, h = region
    px, py = min(int(iw * x) // 2 * 2, max(0, iw - 2)), min(int(ih * y) // 2 * 2, max(0, ih - 2))
    pw = max(2, min(_even(iw * w + (iw * x - px)), iw - px))
    ph = max(2, min(_even(ih * h + (ih * y - py)), ih - py))
    return px, py, pw, ph


def _redacted_head(
    project: Project, clip: Clip, info: MediaInfo, head: str, tag: str, offset: float, parts: list[str]
) -> str:
    """The start of a clip's picture chain with its blurs and boxes drawn in. `head` is the chain so far (the input,
    `setpts`, `fps`); `offset` is where the clip's own time 0 is in the timestamps the filters see (0 on the main
    track, the clip's start for an overlay). Helper graph parts (the blurred copies) are appended to `parts`; the
    returned text continues the chain."""
    current = head
    for k, w in enumerate(redactions.windows(project, clip)):
        r = w.redaction
        if r.region is None or not info.width or not info.height:
            continue
        x, y, pw, ph = _region_px(r.region, info)
        on = f"enable='between(t,{offset + w.start:.3f},{offset + w.end:.3f})'"
        if r.kind == "box":
            current += f",drawbox=x={x}:y={y}:w={pw}:h={ph}:color=black:t=fill:{on}"
            continue
        block = max(BLUR_MIN_BLOCK, min(pw, ph) // 3)
        small = f"scale={max(2, pw // block)}:{max(2, ph // block)}:flags=area"
        parts.append(f"{current},split=2[{tag}a{k}][{tag}b{k}]")
        parts.append(f"[{tag}b{k}]crop={pw}:{ph}:{x}:{y},{small},scale={pw}:{ph}:flags=bicubic,boxblur=4:2[{tag}c{k}]")
        current = f"[{tag}a{k}][{tag}c{k}]overlay={x}:{y}:{on}"
    return current


def _redacted_sound(project: Project, label: str, total: float, parts: list[str]) -> str:
    """Silence or replace the finished mix `label` where the project's mute and bleep redactions say, and return the
    label to use after them. Mute and bleep both silence what was there; a bleep adds a tone over it."""
    spans = redactions.audio_spans(project)
    silent = sorted([*spans.get("mute", []), *spans.get("bleep", [])])
    if not silent:
        return label
    when = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in silent)
    parts.append(f"[{label}]volume=0:enable='{when}'[asilenced]")
    label = "asilenced"
    if spans.get("bleep"):
        tone = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in spans["bleep"])
        parts.append(
            f"sine=f={BLEEP_HZ}:r={AUDIO_RATE}:d={total:.3f},{_fmt_audio()},volume='{BLEEP_GAIN}*({tone})':eval=frame[atone]"
        )
        parts.append(f"[{label}][atone]amix=inputs=2:normalize=0:duration=first[abeeped]")
        label = "abeeped"
    return label


def _main_picture(
    clip: Clip,
    i: int,
    n: int,
    infos: dict[str, MediaInfo],
    width: int,
    height: int,
    fps: int,
    fit: str,
    project: Project | None = None,
) -> list[str]:
    """The filter parts of one main-track clip's picture, ending in the label `v{n}`."""
    parts: list[str] = []
    crop, cw, ch = _crop(clip, infos[clip.source])
    fitted = _fit(cw, ch, width, height, clip.cropped, _clip_fit(clip, fit))
    head = f"[{i}:v]{_speed_pts(clip)},fps={fps}"
    if project is not None and project.redactions:
        head = _redacted_head(project, clip, infos[clip.source], head, f"rm{n}", 0.0, parts)
    picture = f"{head}{crop},{fitted}{_eq(clip)}{_picture_fades(clip)}"
    if _placed(clip):
        k = clip.scale
        sized = f",scale=max(2\\,trunc(iw*{k:g}/2)*2):max(2\\,trunc(ih*{k:g}/2)*2)" if k != 1.0 else ""
        sized = _kf_scale(clip, 0.0) or sized
        faded = _opacity(clip, 0.0)
        cx, cy = _position(clip, width, height, 0.0)
        parts.append(f"{picture}{sized}{faded}[t{n}]")
        parts.append(f"color=c=black:s={width}x{height}:r={fps}:d={clip.duration:.3f}[bg{n}]")
        parts.append(
            f"[bg{n}][t{n}]overlay=x={_centred(cx, 'w')}:y={_centred(cy, 'h')}:eof_action=pass:format=auto,"
            f"setsar=1,format=yuv420p[v{n}]"
        )
    else:
        parts.append(f"{picture},pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p[v{n}]")
    return parts


def _main_chain(
    clips: list[Clip],
    first_input: int,
    infos: dict[str, MediaInfo],
    width: int,
    height: int,
    fps: int,
    fit: str,
    audio: bool = True,
    picture: bool = True,
    project: Project | None = None,
    floors: dict[str, float] | None = None,
):
    """Filter parts joining the main track's clips; returns (parts, vlabel, alabel). Without `picture` only the sound
    is built (vlabel is empty). `project` supplies the redactions."""
    parts: list[str] = []
    fade_in = {n for n in range(1, len(clips)) if is_jump_cut(clips[n - 1], clips[n])}
    fade_out = {n - 1 for n in fade_in}
    for n, clip in enumerate(clips):
        i = first_input + n
        if picture:
            parts += _main_picture(clip, i, n, infos, width, height, fps, fit, project)
        if not audio:
            continue
        if infos[clip.source].has_audio:
            fades = ""
            d = min(JOIN_FADE_SECONDS, clip.duration / 4)
            if d > 0 and n in fade_in:
                fades += f",afade=t=in:st=0:d={d:.3f}"
            if d > 0 and n in fade_out:
                fades += f",afade=t=out:st={clip.duration - d:.3f}:d={d:.3f}"
            source = _sound_source(clip, i, infos[clip.source], parts)
            parts.append(
                f"{source}asetpts=PTS-STARTPTS,{_fmt_audio()}{_denoise(clip, floors)}{_tempo(clip)},atrim=0:{clip.duration:.3f},"
                f"{_volume(clip)}{fades}{_sound_fades(clip)}[a{n}]"
            )
        else:
            parts.append(f"anullsrc=r={AUDIO_RATE}:cl=stereo,atrim=0:{clip.duration:.3f},asetpts=PTS-STARTPTS[a{n}]")

    vlabel, alabel = ("v0" if picture else ""), "a0"
    length = clips[0].duration
    joined_by_cut = False  # concat outputs picture in ffmpeg's 1/1000000 timebase, not the clips' 1/fps
    for n in range(1, len(clips)):
        clip = clips[n]
        nv, na = f"vj{n}", f"aj{n}"
        if clip.transition == "crossfade" and clip.transition_duration > 0:
            d = clip.transition_duration
            if joined_by_cut and picture:
                # xfade refuses inputs with different timebases ("Error reinitializing filters").
                parts.append(f"[{vlabel}]settb=1/{fps}[vt{n}]")
                vlabel, joined_by_cut = f"vt{n}", False
            # ffmpeg 4.4's xfade drops one frame when the first input ends exactly where the fade does, which
            # shows the incoming clip one frame late from then on (SPL-123); one cloned frame past the end avoids it.
            if picture:
                parts.append(f"[{vlabel}]tpad=stop=1:stop_mode=clone[vp{n}]")
                parts.append(f"[vp{n}][v{n}]xfade=transition=fade:duration={d:.3f}:offset={length - d:.3f}[{nv}]")
            if audio:
                parts.append(f"[{alabel}][a{n}]acrossfade=d={d:.3f}[{na}]")
            length += clip.duration - d
        else:
            if picture:
                parts.append(f"[{vlabel}][v{n}]concat=n=2:v=1:a=0[{nv}]")
            if audio:
                parts.append(f"[{alabel}][a{n}]concat=n=2:v=0:a=1[{na}]")
            joined_by_cut = True
            length += clip.duration
        vlabel, alabel = (nv if picture else ""), na
    return parts, vlabel, alabel


def build_plan(
    project: Project,
    infos: dict[str, MediaInfo],
    width: int,
    height: int,
    font: str | None = None,
    fps: int = FPS,
    fit: str = "letterbox",
    captions_ass: tuple[str, str] | None = None,
    audio: bool = True,
    noise_floors: dict[str, float] | None = None,
    picture: bool = True,
) -> Plan:
    """The filter graph of the whole project. `noise_floors` (asset id -> dB, from `prepare`) tells the noise reduction
    of clips with `denoise` how loud the noise of their recording is. `audio=False` leaves the sound out (no audio
    inputs or labels), for a picture-only render such as ``preview.py`'s single frame; `picture=False` leaves the picture
    out (no video label), for measuring the sound alone (`measure_loudness`)."""
    main = _main_track(project)
    main_clips = list(main.clips) if main else []
    layers = _overlay_clips(project, main)  # picture clips and text, in stacking order
    overlays = [c for c in layers if c.kind == "media"]  # the ones that need an ffmpeg input
    audio_clips = _audio_clips(project) if audio else []
    total = project.duration
    ordered = [*main_clips, *overlays, *audio_clips]

    parts: list[str] = []
    if main_clips:
        chain, vmain, alabel = _main_chain(
            main_clips, 0, infos, width, height, fps, fit, audio, picture, project, noise_floors
        )
        parts += chain
    else:
        alabel = "asilent"
        if audio:
            parts.append(f"anullsrc=r={AUDIO_RATE}:cl=stereo,atrim=0:{total:.3f},asetpts=PTS-STARTPTS[{alabel}]")

    vlabel = ""
    if picture:
        parts.append(f"color=c=black:s={width}x{height}:r={fps}:d={total:.3f},format=yuv420p[canvas]")
        vlabel = "canvas"
        if main_clips:
            parts.append(f"[canvas][{vmain}]overlay=0:0:eof_action=pass[vbase]")
            vlabel = "vbase"

        media_seen = 0
        for n, clip in enumerate(layers):
            if clip.kind == "text":
                if font is None:
                    raise TimelineError("text clips need a font; none was given")
                nxt = f"vo{n}"
                tx, ty = _position(clip, width, height, clip.start)
                size = max(8, round(height * clip.font_size))
                parts.append(
                    f"[{vlabel}]drawtext=fontfile={_quote(font)}:expansion=none:text={_quote(clip.text)}:"
                    f"fontsize={size}:{_text_colour(clip)}:{_text_outline(clip, size)}:"
                    f"x={_centred(tx, 'text_w')}:y={_centred(ty, 'text_h')}:"
                    f"enable='between(t,{clip.start:.3f},{clip.end:.3f})'[{nxt}]"
                )
                vlabel = nxt
                continue
            i = len(main_clips) + media_seen
            media_seen += 1
            animated_scale = bool(clip.keyframe_points("scale"))
            w = max(2, int(width * (1.0 if animated_scale else clip.scale)) // 2 * 2)
            crop = _crop(clip, infos[clip.source])[0]
            if _clip_fit(clip, fit) == "crop" and not clip.cropped:
                # Cover a box with the frame's aspect (like main-track clips cover the frame), cutting the overflow.
                box_h = max(2, round(w * height / width / 2) * 2)
                scaled = f"scale={w}:{box_h}:force_original_aspect_ratio=increase,crop={w}:{box_h}"
            else:
                scaled = f"scale={w}:-2"
            head = f"[{i}:v]{_speed_pts(clip, f'+{clip.start:.3f}/TB')},fps={fps}"
            if project.redactions:
                head = _redacted_head(project, clip, infos[clip.source], head, f"ro{n}", clip.start, parts)
            opacity = _opacity(clip, clip.start) or ",format=yuva420p"
            parts.append(
                f"{head}{crop},{scaled}{_eq(clip)}{_kf_scale(clip, clip.start)}"
                f"{opacity}{_picture_fades(clip, clip.start, alpha=True)}[ov{n}]"
            )
            nxt = f"vo{n}"
            ox, oy = _position(clip, width, height, clip.start)
            parts.append(
                f"[{vlabel}][ov{n}]overlay=x={_centred(ox, 'w')}:y={_centred(oy, 'h')}:"
                f"enable='between(t,{clip.start:.3f},{clip.end:.3f})':eof_action=pass:format=auto[{nxt}]"
            )
            vlabel = nxt

        if captions_ass is not None:  # on top of the overlays and text, at output resolution
            parts.append(captions_module.ass_filter(captions_ass[0], captions_ass[1], vlabel, "vcaptions"))
            vlabel = "vcaptions"

    # Sound from everything that isn't the (already joined) main track.
    mix_clips = [(n, c) for n, c in enumerate([*overlays, *audio_clips] if audio else []) if _has_sound(c, infos)]
    # A ducked clip (music) is compressed by the speech of the main track: its sound is the compressor's sidechain.
    ducked = [n for n, c in mix_clips if c.duck > 0] if main_clips else []
    sidechains = {n: f"sc{n}" for n in ducked}
    mix = [alabel]
    if ducked:
        speech = "".join(f"[{label}]" for label in ("amain", *sidechains.values()))
        parts.append(f"[{alabel}]asplit={len(ducked) + 1}{speech}")
        mix = ["amain"]
    for n, clip in mix_clips:
        i = len(main_clips) + n
        delay = round(clip.start * 1000)
        source = _sound_source(clip, i, infos[clip.source], parts)
        out = f"ax{n}"
        parts.append(
            f"{source}asetpts=PTS-STARTPTS,{_fmt_audio()}{_denoise(clip, noise_floors)}{_tempo(clip)},atrim=0:{clip.duration:.3f},"
            f"{_volume(clip)}{_sound_fades(clip)},adelay={delay}|{delay}[{out}]"
        )
        if n in sidechains:
            # the speech stream is as long as the main track; the music may run on, so it is padded with silence
            parts.append(f"[{sidechains[n]}]apad=whole_dur={total:.3f}[{sidechains[n]}p]")
            parts.append(f"[{out}][{sidechains[n]}p]{_duck(clip.duck)}[{out}d]")
            out += "d"
        mix.append(out)
    if len(mix) > 1:
        sources = "".join(f"[{m}]" for m in mix)
        parts.append(f"{sources}amix=inputs={len(mix)}:normalize=0:duration=longest,alimiter=limit=0.95[amixed]")
        alabel = "amixed"
    if audio and project.redactions:
        alabel = _redacted_sound(project, alabel, total, parts)

    return Plan(ordered, ";".join(parts), vlabel, alabel if audio else "", width, height, fps)


MIN_SIZE, MAX_SIZE = 64, 4096


def parse_size(text: str | None) -> tuple[int | None, int | None]:
    """`"1080x1920"` as (1080, 1920); (None, None) for no size. `TimelineError` if it isn't WxH
    (the range is checked by `check_size`)."""
    if text is None:
        return None, None
    parts = text.lower().split("x")
    if len(parts) != 2 or not all(p.strip().isdigit() for p in parts):
        raise TimelineError(f"size must look like 1080x1920, not {text!r}")
    return int(parts[0]), int(parts[1])


def check_size(width: int | None, height: int | None) -> tuple[int, int] | None:
    """The explicit output size, validated: both or neither, whole even numbers from 64 to 4096.
    Raises `TimelineError`; None (neither given) means "the first clip's size"."""
    if width is None and height is None:
        return None
    if width is None or height is None:
        raise TimelineError("give both width and height, or neither")
    for name, value in (("width", width), ("height", height)):
        if isinstance(value, bool) or not isinstance(value, int) or value % 2 or not MIN_SIZE <= value <= MAX_SIZE:
            raise TimelineError(f"{name} must be an even whole number from {MIN_SIZE} to {MAX_SIZE}")
    return width, height


def _clip_inputs(clips: list[Clip], paths: list[str]) -> list[str]:
    """`-ss/-t/-i` arguments for each clip, reading the matching local path."""
    args: list[str] = []
    for clip, path in zip(clips, paths):
        args += ["-ss", f"{clip.in_point:.3f}", "-t", f"{clip.source_span:.3f}", "-i", path]
    return args


@dataclass(frozen=True)
class Prepared:
    """A project ready to plan: its clips resolved to current media ids, what each source is, the frame size and the
    text font (None without text clips)."""

    project: Project
    infos: dict[str, MediaInfo]
    width: int
    height: int
    font: str | None
    noise_floors: dict[str, float] = field(
        default_factory=dict
    )  # asset id -> noise floor in dBFS (denoised clips only)


def measure_noise_floor(path: str, start: float, seconds: float, stream: int = 0) -> float | None:
    """The noise floor in dBFS of audio stream `stream` of the file at `path`: the RMS level of the quietest tenth of
    100 ms windows in `seconds` from `start`. None when nothing could be measured (silence, or ffmpeg failed)."""
    window = int(16000 * NOISE_WINDOW_SECONDS)
    probe = (
        f"aresample=16000,asetnsamples=n={window}:p=0,astats=metadata=1:reset=1,"
        "ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-"
    )
    cmd = [
        _require_binary("ffmpeg"), "-nostdin", "-v", "error", "-ss", f"{start:.3f}", "-t", f"{seconds:.3f}",
        "-i", path, "-map", f"0:a:{stream}", "-vn",
        "-af", probe,
        "-f", "null", "-",
    ]  # fmt: skip
    try:
        done = run_command(cmd, capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired:
        return None
    levels = []
    for line in done.stdout.splitlines():
        if line.startswith("lavfi.astats.Overall.RMS_level="):
            try:
                value = float(line.split("=", 1)[1])
            except ValueError:
                continue
            if math.isfinite(value):
                levels.append(value)
    if done.returncode != 0 or not levels:
        return None
    levels.sort()
    return levels[min(len(levels) - 1, int(len(levels) * NOISE_QUANTILE))]


def _noise_floors(project: Project, infos: dict[str, MediaInfo], media: MediaStore) -> dict[str, float]:
    """The noise floor of every recording that a clip with `denoise` plays (one measurement per recording, over the
    stretch the clips use, at most `NOISE_PROBE_SECONDS`). Recordings that could not be measured are left out."""
    wanted: dict[str, list[Clip]] = {}
    for track in project.tracks:
        for clip in track.clips:
            if clip.kind == "media" and clip.denoise > 0 and infos[clip.source].has_audio and not clip.muted:
                wanted.setdefault(clip.asset or clip.source, []).append(clip)
    floors: dict[str, float] = {}
    for key, clips in wanted.items():
        source = clips[0].source
        start = min(c.in_point for c in clips)
        seconds = min(NOISE_PROBE_SECONDS, max(c.out_point for c in clips) - start)
        stream = ((clips[0].audio_tracks or (1,))[0] - 1) if len(infos[source].audio_tracks) > 1 else 0
        with media.local_path(source) as path:
            level = measure_noise_floor(str(path), start, seconds, stream)
        if level is not None:
            floors[key] = level
    return floors


def prepare(project: Project, media: MediaStore, settings: presets.ExportSettings) -> Prepared:
    """What `render` and `preview.preview_frame` both start from, so the two cannot disagree on sources, frame size
    or visibility. `TimelineError` for a project with no picture; `SourceNotFoundError` for a clip that is gone."""
    project = assets.resolve_project(media, project)  # every clip's `source` is now its file's current media id
    project = timeline_ops.for_render(project)  # hidden tracks left out, muted tracks silent (the lane toggles)
    video_clips = [c for t in project.tracks if t.kind == "video" for c in t.clips]
    if not video_clips:
        raise TimelineError("the timeline has no clips to render")

    infos: dict[str, MediaInfo] = {}
    for track in project.tracks:
        for clip in track.clips:
            if clip.kind == "text":
                continue
            if clip.source not in infos:
                infos[clip.source] = media.probe(clip.source)
            if track.kind == "video" and infos[clip.source].width is None:
                raise TimelineError(f"{clip.source} has no video stream")
            if track.kind == "audio" and not infos[clip.source].has_audio:
                raise TimelineError(f"{clip.source} has no audio stream")

    main = _main_track(project)
    first = main.clips[0] if main else next((c for c in video_clips if c.kind == "media"), None)
    if settings.size is not None:
        width, height = settings.size
    elif first is None:
        width, height = DEFAULT_SIZE
    else:
        width, height = infos[first.source].width // 2 * 2, infos[first.source].height // 2 * 2
    font = find_font() if any(c.kind == "text" for c in video_clips) else None
    return Prepared(project, infos, width, height, font, _noise_floors(project, infos, media))


def render(
    project: Project,
    media: MediaStore,
    out_id: str,
    progress: Callable[[float], None] | None = None,
    cancel: CancelToken | None = None,
    *,
    width: int | None = None,
    height: int | None = None,
    preset: str | None = None,
    fit: str | None = None,
    captions: captions_module.CaptionRequest | None = None,
) -> dict[str, Any]:
    """Write the project to `out_id` (an mp4 in `media`). `progress` gets 0.0..1.0. Returns what was used:
    `{"preset", "fit", "width", "height", "fps"}`, plus `"captions"` (the report of `captions.build`) when captions were asked for.

    The picture is the first clip's size unless `width` and `height` (see `check_size`) or an export `preset`
    (see `presets.py`, which also sets frame rate and encoder) say otherwise; explicit size beats the preset's. With neither, a project that has a canvas (`Project.canvas`) uses its preset.
    Every clip then fits that frame: `fit="letterbox"` (default) scales it to fit and pads, `"crop"` scales it to
    cover and cuts the overflow (clips with their own crop are not affected).

    With `captions` (a validated `captions.request`) the spoken words of the clips' transcripts are burned in, in the
    chosen style, on top of everything else (see `captions.py`); the ASS file lives in a temporary directory.

    With a `cancel` token (a job's `JobContext`), cancelling terminates ffmpeg at once, deletes
    the partial output and raises `JobCancelledError`; a render that fails mid-way deletes its partial output too.

    Clips are found by asset id (relinked if their file moved); a clip that can't be found
    is a `SourceNotFoundError` naming the asset and its last known path."""
    settings = presets.resolve_export(
        presets.canvas_preset(preset, width, height, project.canvas_preset), width, height, fit
    )
    prepared = prepare(project, media, settings)
    project, infos, width, height, font = (
        prepared.project, prepared.infos, prepared.width, prepared.height, prepared.font
    )  # fmt: skip
    noise_floors = prepared.noise_floors
    total = project.duration

    writing = False  # set once the output may exist, so a failure before that never deletes an older file
    try:
        with ExitStack() as stack:
            caption_report, ass_files = None, None
            if captions is not None:
                caption_font = find_font()
                built = captions_module.build(
                    project,
                    captions,
                    lambda asset: transcribe.load(media, asset),
                    width,
                    height,
                    caption_font,
                    settings.preset.safe_area if settings.preset else None,
                )
                caption_report = built.report
                if built.ass is not None:
                    tmp = stack.enter_context(tempfile.TemporaryDirectory(prefix="split-video-captions-"))
                    ass_path = os.path.join(tmp, "captions.ass")
                    with open(ass_path, "w", encoding="utf-8") as f:
                        f.write(built.ass)
                    ass_files = (ass_path, os.path.dirname(caption_font))
            plan = build_plan(
                project, infos, width, height, font, settings.fps, settings.fit, ass_files, noise_floors=noise_floors
            )
            # Every input, and the output, as real paths for ffmpeg for the whole run.
            inputs = [str(stack.enter_context(media.local_path(c.source))) for c in plan.clips]
            loudness_report, loudness_warnings = None, []
            if project.loudness is not None:
                # Pass one measures the finished mix (sound only), pass two applies the gain it asks for.
                sound = build_plan(
                    project,
                    infos,
                    width,
                    height,
                    font,
                    settings.fps,
                    settings.fit,
                    noise_floors=noise_floors,
                    picture=False,
                )
                measured = measure_loudness(sound, inputs, project.loudness, total, scaled(progress, 0.0, 0.2), cancel)
                plan, loudness_report, loudness_warnings = _normalised(plan, project.loudness, measured)
                progress = scaled(progress, 0.2, 1.0)
            out_path = stack.enter_context(media.write_local(out_id))
            writing = True
            _run_ffmpeg(plan, inputs, str(out_path), total, progress, cancel, settings.preset)
    except BaseException:
        if writing:
            media.delete(out_id)  # cancelled or failed: never leave a half-written file behind
        raise
    used = {
        "preset": settings.preset.name if settings.preset else None,
        "fit": settings.fit,
        "width": width,
        "height": height,
        "fps": settings.fps,
    }
    warnings = [*presets.length_warnings(settings.preset, total), *loudness_warnings]
    if loudness_report is not None:
        used["loudness"] = loudness_report  # only when the project has a target, like `captions`
    if warnings:
        used["warnings"] = warnings  # only when there is one, like `captions`
    if caption_report is not None:
        used["captions"] = caption_report  # only when asked for, so renders without captions report what they did
    return used


LOUDNESS_PEAK = -1.5  # dBTP: the true-peak ceiling of a normalised export (streaming services ask for -1 to -2)
LOUDNESS_LRA = 11  # LU: the loudness range loudnorm may keep; wider material falls back to its dynamic mode


def scaled(progress: Callable[[float], None] | None, low: float, high: float) -> Callable[[float], None] | None:
    """`progress` for a phase that covers the part `low`..`high` of the whole."""
    if progress is None:
        return None
    return lambda p: progress(low + (high - low) * p)


def _loudnorm(target: float, measured: dict[str, str] | None = None) -> str:
    """The `loudnorm` filter: with no `measured` values it only measures (JSON in the log), with them it applies the
    one fixed gain they ask for (`linear`), so the shape of the sound is untouched."""
    base = f"loudnorm=I={target:g}:TP={LOUDNESS_PEAK:g}:LRA={LOUDNESS_LRA}"
    if measured is None:
        return base + ":print_format=json"
    return (
        f"{base}:measured_I={measured['input_i']}:measured_TP={measured['input_tp']}:"
        f"measured_LRA={measured['input_lra']}:measured_thresh={measured['input_thresh']}:"
        f"offset={measured['target_offset']}:linear=true:print_format=summary"
    )


def measure_loudness(
    sound: Plan,
    inputs: list[str],
    target: float,
    total: float,
    progress: Callable[[float], None] | None = None,
    cancel: CancelToken | None = None,
) -> dict[str, str]:
    """Run the sound-only `sound` plan (`build_plan(..., picture=False)`) through `loudnorm` and return its measurement
    (`input_i`, `input_tp`, `input_lra`, `input_thresh`, `target_offset`, as ffmpeg prints them: strings)."""
    graph = f"{sound.graph};[{sound.audio_label}]{_loudnorm(target)}[measured]"
    log = _run_ffmpeg(replace(sound, graph=graph, audio_label="measured"), inputs, "", total, progress, cancel)
    start = log.rfind("{")
    try:
        return json.loads(log[start : log.index("}", start) + 1])
    except ValueError:
        raise ExtractError(f"ffmpeg did not report the loudness of the mix: {log.strip()[-500:]}") from None


def _normalised(
    plan: Plan, target: float, measured: dict[str, str]
) -> tuple[Plan, dict[str, Any], list[dict[str, Any]]]:
    """`plan` with its sound set to `target` LUFS from the pass-one `measured` values, the report and any warnings. A
    mix with nothing audible has no loudness to move: it is left as it is, with a warning."""
    report = {"target": target, "measured": _number(measured["input_i"]), "true_peak": _number(measured["input_tp"])}
    if report["measured"] is None:
        warning = {
            "code": "render.loudness_silent",
            "message": "the mix is silent, so there is no loudness to normalise; the sound is left as it is",
        }
        return plan, report, [warning]
    graph = f"{plan.graph};[{plan.audio_label}]{_loudnorm(target, measured)},aresample={AUDIO_RATE}[normalised]"
    return replace(plan, graph=graph, audio_label="normalised"), report, []


def _number(text: str) -> float | None:
    """A number printed by loudnorm; None for `-inf` (silence)."""
    value = float(text)
    return None if value in (float("inf"), float("-inf")) else round(value, 2)


def _encode_args(preset: presets.ExportPreset | None) -> list[str]:
    """The ffmpeg output options. Without a preset these are what renders always used."""
    if preset is None:
        return ["-c:v", "libx264", "-preset", presets.DEFAULT_X264_PRESET, "-c:a", "aac", "-movflags", "+faststart"]
    return [
        "-c:v", preset.video_codec, "-preset", preset.x264_preset, "-crf", str(preset.crf), "-pix_fmt", preset.pix_fmt,
        "-c:a", preset.audio_codec, "-b:a", preset.audio_bitrate, "-ar", str(preset.audio_sample_rate),
        *(["-movflags", "+faststart"] if preset.faststart else []),
    ]  # fmt: skip


def _run_ffmpeg(
    plan: Plan,
    inputs: list[str],
    out_path: str,
    total: float,
    progress: Callable[[float], None] | None,
    cancel: CancelToken | None = None,
    preset: presets.ExportPreset | None = None,
    stall_timeout: float | None = None,
    seek: float = 0.0,
) -> str:
    """Run the render. A cancelled job stops it; so does ffmpeg's `-progress` output standing still for
    `stall_timeout` seconds (default `ffmpeg.stall_seconds()`), which raises `ExtractError`. `seek` drops that many
    seconds from the start of the result (`preview_range.py` renders a window and cuts its lead-in off), and `total`
    is the length written after it. Returns the tail of ffmpeg's log (a loudness measurement is printed there). A plan
    without a picture (`Plan.video_label` empty) is only measured: its sound goes to the null muxer, nothing is written."""
    measuring = not plan.video_label
    cmd = [
        _require_binary("ffmpeg"),
        "-nostdin",
        "-y",
        "-nostats",
        "-progress",
        "pipe:1",
        *_clip_inputs(plan.clips, inputs),
        "-filter_complex",
        plan.graph,
        *([] if measuring else ["-map", f"[{plan.video_label}]"]),
        "-map",
        f"[{plan.audio_label}]",
        *(["-ss", f"{seek:.3f}"] if seek > 0 else []),
        "-t",
        f"{total:.3f}",
        *(["-f", "null"] if measuring else _encode_args(preset)),
        "-" if measuring else out_path,
    ]
    proc = spawn(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert proc.stdout is not None and proc.stderr is not None
    # stderr is drained on a thread: reading it only after stdout ends deadlocks once ffmpeg has written
    # more than a pipe buffer of log (it blocks on stderr, so stdout never ends).
    tail: list[str] = []

    def drain() -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            tail.append(line)
            del tail[:-200]

    reader = threading.Thread(target=drain, name="ffmpeg-stderr", daemon=True)
    reader.start()
    detach = stop_on_cancel(proc, cancel)  # cancelling terminates ffmpeg, which ends the loop below
    stall = stall_seconds() if stall_timeout is None else stall_timeout
    try:
        with StallWatchdog(proc, stall) as watchdog:
            last_time = None
            for line in proc.stdout:
                if not line.startswith("out_time_us="):
                    continue
                value = line.split("=")[1].strip()
                if value != last_time:  # the watchdog counts only output time that moved
                    last_time = value
                    watchdog.touch()
                if progress:
                    try:
                        progress(min(1.0, max(0.0, int(value) / 1_000_000 / total)))
                    except ValueError:
                        pass  # ffmpeg prints out_time_us=N/A before the first frame
            returncode = proc.wait()
            reader.join(5)
    finally:
        detach()
        if proc.poll() is None:  # leaving early (an exception in `progress`): don't leak the process
            proc.kill()
            proc.wait()
    stderr = "".join(tail)
    if watchdog.stalled:
        raise ExtractError(
            f"ffmpeg stopped making progress rendering '{os.path.basename(out_path)}' for {stall:g} s and was killed: "
            f"{stderr.strip()[-500:]}"
        )
    if cancel is not None:
        cancel.raise_if_cancelled()
    if returncode != 0:
        raise ExtractError(f"ffmpeg failed rendering '{os.path.basename(out_path)}': {stderr.strip()[-2000:]}")
    if progress:
        progress(1.0)
    return stderr
