"""Subprocess boundary: everything that shells out to ffmpeg/ffprobe."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from split_video.jobs import CancelToken
from split_video.silence import SilenceInterval, SilenceParser


class FfmpegNotFoundError(RuntimeError):
    pass


class ProbeError(RuntimeError):
    pass


class ExtractError(RuntimeError):
    pass


WAVEFORM_SAMPLE_RATE = 8000

# ffprobe only reads headers, so a probe that takes this long is hung (a stuck network mount, say).
PROBE_TIMEOUT_SECONDS = 120.0


# Hosted hardening (SPL-238, docs/hosted/threat-model.md U1, U2). A hosted process (the API and the workers) calls
# `set_hardened()` once; from then on EVERY ffmpeg and ffprobe command goes through `harden()`, which pins the input
# protocols to local files and pipes and closes stdin. A hostile upload that names `http://...` or `file:...` inside
# an HLS or concat playlist, a subtitle track or a filter then cannot make ffmpeg open anything else. The only way to
# start an ffmpeg process is `run_command` / `spawn` / the `run_*` helpers below, which call it (a test enforces it).
PROTOCOL_WHITELIST = "file,pipe"  # an input that is a path
STDIN_WHITELIST = (
    "pipe,fd"  # an input that is `-` or `pipe:N` (frames fed through stdin); ffmpeg's pipe uses `fd` inside
)
HARDEN_ENV = "SPLIT_VIDEO_HARDEN_FFMPEG"
_hardened = False


def set_hardened(on: bool = True) -> None:
    global _hardened
    _hardened = on


def is_hardened() -> bool:
    return _hardened or os.environ.get(HARDEN_ENV, "") == "1"


def harden(cmd: list[str]) -> list[str]:
    """`cmd` with `-protocol_whitelist file,pipe` (`pipe,fd` for an input read from stdin) before every input (ffmpeg)
    or at the front (ffprobe) and `-nostdin`
    (ffmpeg; ffprobe has no such option and is always started with stdin closed). Any whitelist already in the command
    is replaced. A command that is not ffmpeg or ffprobe, and every command outside hosted mode, comes back unchanged."""
    name = os.path.basename(cmd[0]) if cmd else ""
    if not is_hardened() or not name.startswith(("ffmpeg", "ffprobe")):
        return cmd
    rest: list[str] = []
    args = iter(cmd[1:])
    for arg in args:
        if arg == "-protocol_whitelist":
            next(args, None)
        else:
            rest.append(arg)
    if name.startswith("ffprobe"):
        return [cmd[0], "-protocol_whitelist", _whitelist_for(rest[-1] if rest else ""), *rest]
    out = [cmd[0]]
    if "-nostdin" not in rest:
        out.append("-nostdin")
    for index, arg in enumerate(rest):
        if arg == "-i":
            out += ["-protocol_whitelist", _whitelist_for(rest[index + 1] if index + 1 < len(rest) else "")]
        out.append(arg)
    return out


def _whitelist_for(source: str) -> str:
    return STDIN_WHITELIST if source == "-" or source.startswith("pipe:") else PROTOCOL_WHITELIST


def run_command(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
    """`subprocess.run` for an ffmpeg or ffprobe command, hardened in hosted mode. Stdin is closed unless given."""
    if "input" not in kwargs:
        kwargs.setdefault("stdin", subprocess.DEVNULL)
    return subprocess.run(harden(cmd), check=False, **kwargs)


def spawn(cmd: list[str], **kwargs: Any) -> subprocess.Popen[Any]:
    """`subprocess.Popen` for an ffmpeg or ffprobe command, hardened in hosted mode."""
    return subprocess.Popen(harden(cmd), **kwargs)


def _require_binary(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        raise FfmpegNotFoundError(f"'{name}' not found on PATH; please install ffmpeg.")
    return path


# How long a terminated ffmpeg gets to exit before it is killed.
KILL_GRACE_SECONDS = 2.0


def stop_process(proc: subprocess.Popen[Any], grace: float | None = None) -> None:
    """Terminate `proc`, and kill it if it is still running after `grace` seconds (default
    `KILL_GRACE_SECONDS`). Returns at once."""
    grace = KILL_GRACE_SECONDS if grace is None else grace
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
    except ProcessLookupError:
        return

    def reap() -> None:
        try:
            proc.wait(grace)
        except subprocess.TimeoutExpired:
            proc.kill()

    threading.Thread(target=reap, name="ffmpeg-reaper", daemon=True).start()


def stop_on_cancel(proc: subprocess.Popen[Any], cancel: CancelToken | None) -> Callable[[], None]:
    """Stop `proc` as soon as `cancel` fires. Returns a function that detaches again (call it once
    the process is done); with no token it does nothing."""
    if cancel is None:
        return lambda: None
    return cancel.on_cancel(lambda: stop_process(proc))


# How long an ffmpeg render may go without its `-progress` output advancing before it is killed as hung.
# Generous: a single slow filter step on a long clip can legitimately sit still for a while.
STALL_SECONDS = 300.0
STALL_ENV = "SPLIT_VIDEO_FFMPEG_STALL_SECONDS"


def stall_seconds() -> float | None:
    """The no-progress limit: `SPLIT_VIDEO_FFMPEG_STALL_SECONDS` when set (0 or less turns the watchdog off,
    returned as None), else `STALL_SECONDS`."""
    raw = os.environ.get(STALL_ENV)
    try:
        value = float(raw) if raw else STALL_SECONDS
    except ValueError:
        value = STALL_SECONDS
    return value if value > 0 else None


class StallWatchdog:
    """Kills `proc` if `touch()` is not called for `timeout` seconds. Call `touch()` whenever the process
    shows real progress; `stalled` says afterwards whether the watchdog did the killing. A context manager."""

    def __init__(self, proc: subprocess.Popen[Any], timeout: float | None) -> None:
        self.proc = proc
        self.timeout = timeout
        self.stalled = False
        self._last = time.monotonic()
        self._done = threading.Event()

    def touch(self) -> None:
        self._last = time.monotonic()

    def _watch(self) -> None:
        assert self.timeout is not None
        while not self._done.wait(min(1.0, self.timeout / 4)):
            if time.monotonic() - self._last >= self.timeout:
                self.stalled = True
                stop_process(self.proc)
                return

    def __enter__(self) -> StallWatchdog:  # noqa: PYI034 (Self needs Python 3.11)
        if self.timeout is not None:
            threading.Thread(target=self._watch, name="ffmpeg-watchdog", daemon=True).start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._done.set()


def run_cancellable(
    cmd: list[str], cancel: CancelToken | None = None, *, text: bool = True, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[Any]:
    """`subprocess.run(cmd, capture_output=True)` that a cancelled job can interrupt: the process
    is terminated at once and `JobCancelledError` is raised in place of a result. Without a token
    this is a plain `subprocess.run`. `env` replaces the child's environment when given."""
    if cancel is None:
        return run_command(cmd, capture_output=True, text=text, env=env)
    proc = spawn(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=text, env=env)
    detach = stop_on_cancel(proc, cancel)
    try:
        stdout, stderr = proc.communicate()
    finally:
        detach()
    cancel.raise_if_cancelled()
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def run_with_progress(
    cmd: list[str], on_seconds: Callable[[float], None], cancel: CancelToken | None = None
) -> subprocess.CompletedProcess[str]:
    """Run an ffmpeg command, calling `on_seconds(out_time)` as it writes output (parsed from
    `-progress pipe:1`, so it is output time, not wall time). A cancelled job terminates it at
    once and gets `JobCancelledError`. `cmd[0]` must be the ffmpeg binary. stdout carries the
    progress, so the output must be a file; stderr is returned (its last 8 KiB)."""
    full = [cmd[0], "-nostdin", "-nostats", "-progress", "pipe:1", *cmd[1:]]
    proc = spawn(full, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    tail: list[str] = []

    def drain() -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            tail.append(line)
            del tail[:-200]

    reader = threading.Thread(target=drain, name="ffmpeg-stderr", daemon=True)
    reader.start()
    detach = stop_on_cancel(proc, cancel)
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            key, _, value = line.strip().partition("=")
            if key == "out_time_us" and value.lstrip("-").isdigit():
                on_seconds(max(0, int(value)) / 1e6)
        proc.wait()
        reader.join(5)
    finally:
        detach()
    if cancel is not None:
        cancel.raise_if_cancelled()
    return subprocess.CompletedProcess(full, proc.returncode, "", "".join(tail)[-8192:])


def iter_stdout_lines(cmd: list[str], cancel: CancelToken | None = None, what: str = "ffmpeg") -> Iterator[str]:
    """Run an ffmpeg command and yield its stdout line by line as it is written (a filter that prints to `-`, such
    as `metadata=print:file=-`, with the output going to `-f null -`), so nothing is held beyond one line. `cmd[0]`
    must be the ffmpeg binary. stderr is drained on a thread (its last lines are kept for the error). A cancelled
    job terminates ffmpeg at once and gets `JobCancelledError`; closing the generator early stops ffmpeg too; a
    failing ffmpeg raises `ExtractError` saying `what` failed, with the tail of stderr."""
    proc = spawn(
        [cmd[0], "-nostdin", "-nostats", *cmd[1:]],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
    )
    tail: list[str] = []

    def drain() -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            tail.append(line)
            del tail[:-200]

    reader = threading.Thread(target=drain, name="ffmpeg-stderr", daemon=True)
    reader.start()
    detach = stop_on_cancel(proc, cancel)
    try:
        assert proc.stdout is not None
        yield from proc.stdout
        proc.wait()
        reader.join(5)
    finally:
        detach()
        stop_process(proc)
        if proc.stdout is not None:
            proc.stdout.close()
    if cancel is not None:
        cancel.raise_if_cancelled()
    if proc.returncode != 0:
        raise ExtractError(f"ffmpeg failed to {what}: {''.join(tail).strip()[-2000:]}")


def _run_ffprobe(cmd: list[str], path: Path) -> subprocess.CompletedProcess[str]:
    try:
        return run_command(cmd, capture_output=True, text=True, timeout=PROBE_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        raise ProbeError(f"ffprobe did not finish reading '{path}' within {PROBE_TIMEOUT_SECONDS:.0f} s") from None


def probe_duration(path: Path) -> float:
    ffprobe = _require_binary("ffprobe")
    result = _run_ffprobe(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        path,
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise ProbeError(f"could not read '{path}': {result.stderr.strip()}")
    return float(result.stdout.strip())


def probe_chapters(path: Path) -> list[tuple[float, str]]:
    """The chapters stored in a media file's container as `(start seconds, title)`, in time order; empty for a file
    without any. The title is empty when the chapter has none."""
    ffprobe = _require_binary("ffprobe")
    result = _run_ffprobe(
        [ffprobe, "-v", "error", "-show_chapters", "-of", "json", str(path)],
        path,
    )
    if result.returncode != 0:
        raise ProbeError(f"could not read '{path}': {result.stderr.strip()}")
    try:
        found = json.loads(result.stdout).get("chapters", [])
        out = [(float(c["start_time"]), str((c.get("tags") or {}).get("title", "")).strip()) for c in found]
    except (json.JSONDecodeError, KeyError, ValueError, TypeError, AttributeError):
        raise ProbeError(f"could not read the chapters of '{path}'") from None
    return sorted(out)


@dataclass(frozen=True)
class AudioTrack:
    """One audio stream of a file, as the asset info lists it. `index` counts the audio streams from 1 (the number a
    clip's `audio_tracks` uses), not ffmpeg's stream number."""

    index: int
    codec: str | None = None
    channels: int | None = None
    language: str | None = None  # the stream's `language` tag, e.g. "eng"
    title: str | None = None  # the stream's `title` tag, e.g. OBS's "Mic"

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "codec": self.codec,
            "channels": self.channels,
            "language": self.language,
            "title": self.title,
        }


def audio_track_from_dict(row: dict[str, Any]) -> AudioTrack:
    def opt(key: str, kind: type) -> Any:
        return None if row.get(key) is None else kind(row[key])

    return AudioTrack(
        int(row["index"]), opt("codec", str), opt("channels", int), opt("language", str), opt("title", str)
    )


@dataclass(frozen=True)
class MediaInfo:
    duration: float
    width: int | None  # None when the file has no video stream
    height: int | None
    has_audio: bool
    fps: float | None = None  # the first video stream's average frame rate; None without video or when unknown
    audio_tracks: tuple[AudioTrack, ...] = ()  # every audio stream, in file order (empty without audio)


class FormatNotAllowedError(ProbeError):
    """ffprobe found a container outside the `format_whitelist` it was given (an HLS or concat playlist, say)."""


PROBE_ENTRIES = (
    "format=format_name,duration,nb_streams"
    ":stream=index,codec_type,codec_name,channels,width,height,avg_frame_rate:stream_tags=language,title"
    ":stream_disposition=attached_pic"
)


def probe_json(path: Path, *, format_whitelist: str | None = None) -> dict[str, Any]:
    """What one ffprobe call says about a file: `{"format": {...}, "streams": [...]}`. `format_whitelist` (a comma list
    of ffmpeg demuxer names) refuses any other container before it is opened: `FormatNotAllowedError`. Other problems
    are `ProbeError`."""
    ffprobe = _require_binary("ffprobe")
    cmd = [ffprobe, "-v", "error"]
    if format_whitelist:
        cmd += ["-format_whitelist", format_whitelist]
    cmd += ["-show_entries", PROBE_ENTRIES, "-of", "json", str(path)]
    result = _run_ffprobe(cmd, path)
    if result.returncode != 0:
        message = f"could not read '{path}': {result.stderr.strip()}"
        if "not on whitelist" in result.stderr:
            raise FormatNotAllowedError(message)
        raise ProbeError(message)
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        raise ProbeError(f"could not read '{path}'") from None
    return data if isinstance(data, dict) else {}


def probe_media(path: Path) -> MediaInfo:
    """Duration, video size and whether there's an audio stream, in one ffprobe call."""
    return media_info(probe_json(path), path)


def media_info(data: dict[str, Any], path: Path | str = "") -> MediaInfo:
    """The `MediaInfo` of `probe_json`'s answer (`ProbeError` when it has no duration)."""
    try:
        duration = float((data.get("format") or {})["duration"])
    except (KeyError, ValueError, TypeError):
        raise ProbeError(f"could not read a duration from '{path}'") from None
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video" and s.get("width")), None)
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    return MediaInfo(
        duration=duration,
        width=video["width"] if video else None,
        height=video["height"] if video else None,
        has_audio=bool(audio),
        fps=_parse_rate(video.get("avg_frame_rate")) if video else None,
        audio_tracks=tuple(
            AudioTrack(
                n,
                s.get("codec_name"),
                s.get("channels"),
                (s.get("tags") or {}).get("language"),
                (s.get("tags") or {}).get("title"),
            )
            for n, s in enumerate(audio, 1)
        ),
    )


def _parse_rate(text: object) -> float | None:
    """ffprobe's "30000/1001" (or "25") as a float; None for "0/0" and other junk."""
    try:
        num, _, den = str(text).partition("/")
        value = float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        return None
    return round(value, 3) if value > 0 else None


_STATS_TIME = re.compile(r"time=(\d+):(\d\d):(\d\d(?:\.\d+)?)")


def detect_silence(
    path: Path,
    threshold: str,
    min_silence_duration: float,
    cancel: CancelToken | None = None,
    on_progress: Callable[[float], None] | None = None,
) -> list[SilenceInterval]:
    """Run ffmpeg's silencedetect over the audio. The log is read line by line as ffmpeg writes it and
    only the parsed intervals are kept, so memory does not grow with the length of the recording. The
    video is not decoded (`-vn`). A cancelled job terminates ffmpeg and gets `JobCancelledError`.
    `on_progress(seconds)` is called with how far into the audio ffmpeg has got (read from its status line)."""
    ffmpeg = _require_binary("ffmpeg")
    cmd = [
        ffmpeg,
        "-nostdin",
        *([] if on_progress else ["-nostats"]),
        "-i",
        str(path),
        "-vn",
        "-af",
        f"silencedetect=noise={threshold}:d={min_silence_duration}",
        "-f",
        "null",
        "-",
    ]
    proc = spawn(
        cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="replace"
    )
    parser = SilenceParser()
    detach = stop_on_cancel(proc, cancel)
    try:
        assert proc.stderr is not None
        for line in proc.stderr:
            parser.feed(line)
            if on_progress and (stats := _STATS_TIME.search(line)):
                hours, minutes, seconds = stats.groups()
                on_progress(int(hours) * 3600 + int(minutes) * 60 + float(seconds))
        proc.wait()
    finally:
        detach()
        stop_process(proc)
    if cancel is not None:
        cancel.raise_if_cancelled()
    if parser.pending_start is not None:  # the file ended while still silent
        parser.intervals.append(SilenceInterval(start=parser.pending_start, end=probe_duration(path)))
    return parser.intervals


def extract_pcm_audio(path: Path, sample_rate: int = WAVEFORM_SAMPLE_RATE, cancel: CancelToken | None = None) -> bytes:
    """Decode a file's audio track to raw mono 16-bit PCM, for waveform-peak computation.

    A low sample rate keeps the piped output small: only a crude amplitude
    envelope is needed here, not audio fidelity.
    """
    ffmpeg = _require_binary("ffmpeg")
    result = run_cancellable(
        [ffmpeg, "-nostdin", "-i", str(path), "-vn", "-ac", "1", "-ar", str(sample_rate), "-f", "s16le", "-"],
        cancel,
        text=False,
    )
    if result.returncode != 0:
        raise ExtractError(
            f"ffmpeg failed to decode audio from '{path.name}': {result.stderr.decode(errors='replace').strip()[-2000:]}"
        )
    return result.stdout


def decode_pcm_window(path: Path, sample_rate: int, seconds: float, timeout: float = 300.0) -> np.ndarray:
    """The first `seconds` of a file's audio as mono float32 samples in -1..1 at `sample_rate`, for correlating two
    recordings. ffmpeg runs with `-nostdin` and is killed after `timeout` seconds (`ExtractError`); a file with no
    audio gives an empty array."""
    ffmpeg = _require_binary("ffmpeg")
    cmd = [ffmpeg, "-nostdin", "-v", "error", "-i", str(path), "-vn", "-ac", "1", "-ar", str(sample_rate)]
    cmd += ["-t", f"{seconds:g}", "-f", "s16le", "-"]
    try:
        result = run_command(cmd, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ExtractError(f"ffmpeg took more than {timeout:g}s to decode audio from '{path.name}'") from None
    if result.returncode != 0:
        raise ExtractError(
            f"ffmpeg failed to decode audio from '{path.name}': {result.stderr.decode(errors='replace').strip()[-2000:]}"
        )
    data = result.stdout
    return np.frombuffer(data[: len(data) // 2 * 2], dtype="<i2").astype(np.float32) / 32768.0


# Seconds of audio per chunk yielded by `iter_pcm_chunks` (160 KB at 16 kHz mono s16).
PCM_CHUNK_SECONDS = 5.0


def iter_pcm_chunks(
    path: Path,
    sample_rate: int = WAVEFORM_SAMPLE_RATE,
    chunk_seconds: float = PCM_CHUNK_SECONDS,
    cancel: CancelToken | None = None,
) -> Iterator[np.ndarray]:
    """Decode a file's audio to mono 16-bit PCM and yield it as int16 arrays of `chunk_seconds` each
    (the last one is shorter), straight off ffmpeg's stdout pipe, so memory stays at one chunk however
    long the file is. This is the streaming `extract_pcm_audio`: same ffmpeg arguments, same
    `ExtractError` message when ffmpeg fails.

    stderr is drained on a thread (only its tail is kept), so ffmpeg can never block on a full pipe. A
    cancelled job terminates ffmpeg at once and gets `JobCancelledError` from the generator; closing
    the generator early (or an exception in the consumer) stops ffmpeg too."""
    ffmpeg = _require_binary("ffmpeg")
    cmd = [ffmpeg, "-nostdin", "-i", str(path), "-vn", "-ac", "1", "-ar", str(sample_rate), "-f", "s16le", "-"]
    proc = spawn(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    tail: list[bytes] = []

    def drain() -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            tail.append(line)
            del tail[:-200]

    reader = threading.Thread(target=drain, name="ffmpeg-stderr", daemon=True)
    reader.start()
    detach = stop_on_cancel(proc, cancel)
    chunk_bytes = max(1, int(sample_rate * chunk_seconds)) * 2
    try:
        assert proc.stdout is not None
        while True:
            data = proc.stdout.read(chunk_bytes)  # blocks until a full chunk or EOF
            if not data:
                break
            yield np.frombuffer(data[: len(data) // 2 * 2], dtype="<i2")
        proc.wait()
        reader.join(5)
    finally:
        detach()
        stop_process(proc)
        if proc.stdout is not None:
            proc.stdout.close()
    if cancel is not None:
        cancel.raise_if_cancelled()
    if proc.returncode != 0:
        message = b"".join(tail).decode(errors="replace").strip()[-2000:]
        raise ExtractError(f"ffmpeg failed to decode audio from '{path.name}': {message}")


def extract_segment(
    path: Path,
    start: float,
    end: float,
    out_path: Path,
    precise: bool,
    output_format: str | None = None,
    cancel: CancelToken | None = None,
) -> None:
    ffmpeg = _require_binary("ffmpeg")
    duration = end - start

    if precise or output_format is not None:
        # Output-side seeking: slower (decodes from the start) but frame-accurate.
        args = [ffmpeg, "-y", "-i", str(path), "-ss", f"{start:.3f}", "-t", f"{duration:.3f}"]
    else:
        # Input-side seeking: fast, snaps to the nearest keyframe.
        args = [ffmpeg, "-y", "-ss", f"{start:.3f}", "-i", str(path), "-t", f"{duration:.3f}", "-c", "copy"]

    args.append(str(out_path))
    result = run_cancellable(args, cancel)
    if result.returncode != 0:
        raise ExtractError(f"ffmpeg failed for '{out_path.name}': {result.stderr.strip()[-2000:]}")
