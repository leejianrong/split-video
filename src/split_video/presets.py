"""Export presets: named destinations (YouTube, a vertical short, ...) instead of codec flags.

A preset fixes the frame size, frame rate and encoder settings of a render. This table is the one place they live;
the HTTP route, CLI and MCP server only list and name them. Every preset writes an mp4 (H.264 video, AAC audio,
`+faststart` so the moov atom comes first and the file starts playing before it has downloaded).

Video rate control is constant quality (`-crf`, lower is better) at an x264 speed `preset`; there is no bitrate
target, so the file size follows the picture. Audio is AAC at a fixed bitrate and sample rate.

`resolve_export` applies the precedence the render options share: an explicit width and height beat the preset's size,
which beats the first clip's size. Frame rate and encoder settings only ever come from the preset (or today's defaults
when there is none: 30 fps, x264 `veryfast` at its default quality, AAC at its default bitrate).

How a picture whose aspect differs from the frame is fitted is a separate, explicit choice (`FITS`): `letterbox`
(scale to fit and pad with black bars, the default) or `crop` (scale to cover the frame and cut off the overflow,
centered). A clip with its own crop (`Clip.crop`) keeps its crop-then-fit behaviour under either.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

from split_video.timeline import TimelineError

FITS = ("letterbox", "crop")
DEFAULT_FIT = "letterbox"
DEFAULT_FPS = 30
DEFAULT_X264_PRESET = "veryfast"


class PresetError(TimelineError):
    """An unknown export preset or fit; the message lists the valid names."""


@dataclass(frozen=True)
class ExportPreset:
    name: str
    label: str
    description: str
    width: int
    height: int
    fps: int
    video_codec: str  # ffmpeg encoder
    x264_preset: str  # encoder speed/efficiency trade-off
    crf: int  # constant quality, 0 (lossless) to 51 (worst)
    pix_fmt: str
    audio_codec: str
    audio_bitrate: str
    audio_sample_rate: int
    container: str
    faststart: bool
    # Platform limits (SPL-160). `max_seconds`: the longest video the platform takes (None: no limit); a longer
    # render still works and carries a `preset.over_length` warning. `safe_area`: fractions of the frame (`top`,
    # `bottom`, `left`, `right`) the platform's own UI covers; burned-in captions stay inside it.
    max_seconds: float | None = None
    safe_area: dict[str, float] | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def _preset(
    name,
    label,
    description,
    width,
    height,
    fps=30,
    x264_preset="veryfast",
    crf=20,
    audio_bitrate="192k",
    max_seconds=None,
    safe_area=None,
):
    return ExportPreset(
        name, label, description, width, height, fps, "libx264", x264_preset, crf, "yuv420p",
        "aac", audio_bitrate, 48000, "mp4", True, max_seconds, safe_area,
    )  # fmt: skip


# Platform limits are data, not logic: change them here when a platform changes. Sources (checked December 2026):
# YouTube Shorts take up to 3 minutes since October 2024 (YouTube Help, "Upload YouTube Shorts"). Instagram has raised
# the Reels upload cap more than once (3 minutes in 2025, longer since, and published guides disagree), but Reels over
# 90 seconds are the ones the platform stops recommending, so 90 s is the conservative limit used here.
# The safe areas are the usual published guidance: the caption/profile/audio strip covers about the bottom 20% of a
# vertical frame, the like/comment/share column the right ~14%, the status bar and search/tabs the top ~8%.
SHORTS_MAX_SECONDS = 180.0
REELS_MAX_SECONDS = 90.0
SHORTS_SAFE_AREA = {"top": 0.08, "bottom": 0.20, "left": 0.06, "right": 0.14}
REELS_SAFE_AREA = {"top": 0.10, "bottom": 0.22, "left": 0.06, "right": 0.14}


PRESETS: dict[str, ExportPreset] = {
    p.name: p
    for p in (
        _preset(
            "youtube-1080p", "YouTube 1080p", "Landscape 1920x1080 at 30 fps, for YouTube and most players.", 1920, 1080
        ),
        _preset(
            "vertical-1080",
            "Vertical 1080x1920",
            "Portrait 1080x1920 at 30 fps, for Shorts, Reels and TikTok.",
            1080,
            1920,
        ),
        _preset(
            "shorts",
            "YouTube Shorts",
            "Portrait 1080x1920 at 30 fps for YouTube Shorts (up to 3 minutes); captions keep clear of the Shorts UI.",
            1080,
            1920,
            max_seconds=SHORTS_MAX_SECONDS,
            safe_area=SHORTS_SAFE_AREA,
        ),
        _preset(
            "reels",
            "Instagram Reels",
            "Portrait 1080x1920 at 30 fps for Instagram Reels (90 s or less); captions keep clear of the Reels UI.",
            1080,
            1920,
            max_seconds=REELS_MAX_SECONDS,
            safe_area=REELS_SAFE_AREA,
        ),
        _preset("square-1080", "Square 1080x1080", "Square 1080x1080 at 30 fps, for feed posts.", 1080, 1080),
        _preset(
            "draft-720",
            "Draft 720p",
            "Quick review render: 1280x720 at 24 fps, fastest encoder setting and lower quality.",
            1280,
            720,
            fps=24,
            x264_preset="ultrafast",
            crf=30,
            audio_bitrate="96k",
        ),
    )
}


def names() -> list[str]:
    return sorted(PRESETS)


def get(name: str) -> ExportPreset:
    """The preset called `name`; `PresetError` listing the valid names if there is none."""
    try:
        return PRESETS[name]
    except (KeyError, TypeError):
        raise PresetError(f"unknown preset {name!r}; valid presets: {', '.join(names())}") from None


def check_fit(fit: str | None) -> str:
    """`fit` validated (None means the default); `PresetError` listing the valid choices."""
    if fit is None:
        return DEFAULT_FIT
    if fit not in FITS:
        raise PresetError(f"unknown fit {fit!r}; valid fits: {', '.join(FITS)}")
    return fit


@dataclass(frozen=True)
class ExportSettings:
    """What a render does: the preset used (None for the defaults), the frame size (None: the first clip's),
    the frame rate, the encoder settings and how a mismatched picture is fitted."""

    preset: ExportPreset | None
    size: tuple[int, int] | None
    fps: int
    fit: str


def resolve_export(preset: str | None, width: int | None, height: int | None, fit: str | None = None) -> ExportSettings:
    """Resolve a render request. Size: explicit `width`/`height` (both or neither, see `render.check_size`) over the
    preset's over None (the first clip's). Raises `PresetError` or `TimelineError`."""
    from split_video.render import check_size  # render imports this module

    chosen = get(preset) if preset is not None else None
    explicit = check_size(width, height)
    size = explicit or ((chosen.width, chosen.height) if chosen else None)
    return ExportSettings(chosen, size, chosen.fps if chosen else DEFAULT_FPS, check_fit(fit))


def canvas_preset(preset: str | None, width: int | None, height: int | None, canvas: str | None) -> str | None:
    """The preset to resolve: the one asked for, else (when no size was given either) the one the project's canvas
    stands for, else None (the first clip's size). Explicit options always win over the canvas."""
    return preset if preset is not None or width is not None or height is not None else canvas


def length_warnings(preset: ExportPreset | None, seconds: float) -> list[dict]:
    """`[{"code": "preset.over_length", "message", "max_seconds", "seconds"}]` when a render of `seconds` is longer
    than the preset's platform limit, else []. A warning, never an error: the file is still written."""
    if preset is None or preset.max_seconds is None or seconds <= preset.max_seconds + 0.05:
        return []
    return [
        {
            "code": "preset.over_length",
            "message": f"{seconds:g} s is longer than the {preset.max_seconds:g} s limit of {preset.label}; "
            "trim the timeline or the platform may reject or not recommend it",
            "max_seconds": preset.max_seconds,
            "seconds": round(seconds, 3),
        }
    ]


def listing() -> dict:
    """The JSON the HTTP route, CLI and MCP tool all return: every preset with all its fields, and the valid fits."""
    return {"presets": [PRESETS[n].to_dict() for n in names()], "default_fit": DEFAULT_FIT, "fits": list(FITS)}
