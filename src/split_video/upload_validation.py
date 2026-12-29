"""The upload validation gate (SPL-238, docs/hosted/threat-model.md U1 to U4).

Every file that arrives through a resumable upload is checked here, once, before it is stored for good. The checks run on
the staged local copy and refuse in this order:

1. **Text.** Media is binary. A file whose first bytes are all printable text is a playlist, a concat script, an SDP or
   a manifest (`#EXTM3U`, `ffconcat version 1.0`, `<MPD`, ...): those make ffmpeg open other files or URLs, so they are
   `upload.unsafe_input` whatever extension they carry.
2. **Container.** ffprobe runs with `-format_whitelist` set to `ALLOWED_FORMATS`, so a demuxer outside the list (HLS,
   concat, DASH, image sequences, RTSP, ...) never opens the file. Not on the list is `upload.unsupported_format`.
3. **Streams.** At most `MAX_STREAMS`; at least one picture or sound stream; every video, audio and subtitle stream's
   codec on the allow-list (attached cover art may be a still image). Data and attachment streams are tolerated (cameras
   write timecode and telemetry) but never decoded.
4. **Caps.** The caller (`resumable_upload.check_caps`) checks the returned `MediaInfo`: duration above 0 and at most
   6 h, width and height at most 4096 px, frame rate at most 60. Over is `upload.limit_exceeded` (the existing code);
   no duration is `media.unreadable`.

The probe itself is hardened like every ffmpeg call in hosted mode (`ffmpeg.harden`: protocols limited to `file,pipe`,
no stdin). The size cap (10 GB) is enforced earlier, when the upload starts and on every part.
"""

from __future__ import annotations

import os
import re
from typing import Any

from split_video.ffmpeg import FormatNotAllowedError, MediaInfo, ProbeError, media_info, probe_json
from split_video.media_import import ImportError_ as UploadError

MAX_STREAMS = 16

# ffprobe `format_name` values (the demuxer's name, as ffmpeg prints it).
ALLOWED_FORMATS = frozenset(
    {
        "mov,mp4,m4a,3gp,3g2,mj2",
        "matroska,webm",
        "avi",
        "mpegts",
        "mpeg",
        "flv",
        "asf",
        "ogg",
        "mp3",
        "wav",
        "flac",
        "aac",
    }
)
VIDEO_CODECS = frozenset(
    {
        "h264", "hevc", "vp8", "vp9", "av1", "mpeg4", "mpeg2video", "mpeg1video", "h263", "theora", "prores",
        "vc1", "wmv1", "wmv2", "wmv3", "flv1", "mjpeg", "msmpeg4v3",
    }
)  # fmt: skip
STILL_CODECS = frozenset({"mjpeg", "png", "bmp", "webp"})  # only as attached cover art
AUDIO_CODECS = frozenset(
    {
        "aac",
        "mp3",
        "mp2",
        "opus",
        "vorbis",
        "flac",
        "ac3",
        "eac3",
        "alac",
        "wmav1",
        "wmav2",
        "amr_nb",
        "amr_wb",
        "speex",
        "dts",
    }
)  # fmt: skip  (every `pcm_*` is allowed too)
SUBTITLE_CODECS = frozenset(
    {"mov_text", "subrip", "ass", "ssa", "webvtt", "dvd_subtitle", "hdmv_pgs_subtitle", "text", "srt"}
)
PEEK_BYTES = 8192

_TEXT = re.compile(rb"[\x09\x0a\x0d\x20-\x7e]*")
# What a playlist or script says first. Only used to name the problem; any all-text file is refused anyway.
_SIGNATURES = (
    (re.compile(rb"\s*#EXTM3U", re.IGNORECASE), "an HLS or M3U playlist"),
    (re.compile(rb"\s*ffconcat\s+version", re.IGNORECASE), "an ffconcat script"),
    (re.compile(rb"\s*(file|ffconcat)\s+'", re.IGNORECASE), "a concat script"),
    (re.compile(rb"\s*<\?xml|\s*<MPD", re.IGNORECASE), "a DASH or XML manifest"),
    (re.compile(rb"\s*v=0\r?\n"), "an SDP description"),
    (re.compile(rb"\s*\[playlist\]", re.IGNORECASE), "a playlist"),
)


def _unsafe(what: str) -> UploadError:
    return UploadError(
        f"the file is {what}, not a media file: it could make the server open other files or addresses",
        "upload.unsafe_input",
        reason=what,
    )


def _unsupported(reason: str, **details: object) -> UploadError:
    return UploadError(f"the file is not accepted: {reason}", "upload.unsupported_format", reason=reason, **details)


def sniff_text(head: bytes) -> None:
    """Refuse a file whose first bytes are plain text (playlists, concat scripts, manifests). `upload.unsafe_input`."""
    if not head or not _TEXT.fullmatch(head):
        return
    for pattern, what in _SIGNATURES:
        if pattern.match(head):
            raise _unsafe(what)
    raise _unsafe("a text file")


def check_streams(data: dict[str, Any]) -> None:
    """The container and stream allow-list, on `probe_json`'s answer. `upload.unsupported_format`."""
    fmt = str((data.get("format") or {}).get("format_name", ""))
    if fmt not in ALLOWED_FORMATS:
        raise _unsupported(f"the container {fmt or 'unknown'!r} is not accepted", format=fmt)
    streams = data.get("streams") or []
    if len(streams) > MAX_STREAMS:
        raise _unsupported(f"{len(streams)} streams (at most {MAX_STREAMS})", streams=len(streams), max=MAX_STREAMS)
    if not any(s.get("codec_type") in ("video", "audio") and not _cover(s) for s in streams):
        raise UploadError("the file has no video or audio stream", "media.unreadable")
    for s in streams:
        kind, codec = s.get("codec_type"), str(s.get("codec_name", ""))
        if kind == "video":
            allowed = codec in STILL_CODECS if _cover(s) else codec in VIDEO_CODECS
        elif kind == "audio":
            allowed = codec in AUDIO_CODECS or codec.startswith("pcm_")
        elif kind == "subtitle":
            allowed = codec in SUBTITLE_CODECS
        else:
            continue  # data, attachment: never decoded
        if not allowed:
            raise _unsupported(f"the {kind} codec {codec or 'unknown'!r} is not accepted", codec=codec, kind=kind)


def _cover(stream: dict[str, Any]) -> bool:
    return bool((stream.get("disposition") or {}).get("attached_pic"))


def validate(path: str | os.PathLike[str]) -> MediaInfo:
    """Run checks 1 to 3 on the local file `path` and return what it holds. Raises `UploadError` (codes above)."""
    with open(path, "rb") as f:
        sniff_text(f.read(PEEK_BYTES))
    try:
        data = probe_json(path, format_whitelist=",".join(sorted({n for f in ALLOWED_FORMATS for n in f.split(",")})))
    except FormatNotAllowedError as exc:
        raise _unsupported("the container is not one of the accepted media formats") from exc
    except ProbeError as exc:
        raise UploadError(str(exc), "media.unreadable") from None
    check_streams(data)
    try:
        info = media_info(data, path)
    except ProbeError as exc:
        raise UploadError(str(exc), "media.unreadable") from None
    return info
