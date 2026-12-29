"""The upload validation gate and the hosted ffmpeg hardening (SPL-238).

Real ffmpeg and ffprobe on tiny generated files: good media passes; playlists, concat scripts, truncated files, huge
dimensions, zero duration, no streams and unlisted containers or codecs are refused with the catalogue codes, and a
rejected upload leaves no stored object. The second half proves every ffmpeg start goes through `ffmpeg.harden`.
"""

import ast
import hashlib
import http.server
import struct
import subprocess
import threading
import wave
from pathlib import Path
from typing import ClassVar

import pytest

from split_video import ffmpeg, upload_validation
from split_video import resumable_upload as ru
from split_video.ffmpeg import MediaInfo
from split_video.media_import import ImportError_

SRC = Path(__file__).resolve().parents[2] / "src" / "split_video"


def make(path, *args, source="testsrc=size=64x48:rate=10:duration=1"):
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", source, *args, "-y", str(path)]
    subprocess.run(cmd, check=True, timeout=60, capture_output=True)
    return path


def code_of(path):
    with pytest.raises(ImportError_) as caught:
        upload_validation.validate(path)
    return caught.value.error_code


@pytest.fixture
def good(tmp_path):
    return make(tmp_path / "good.mp4", "-c:v", "libx264", "-pix_fmt", "yuv420p")


def test_good_media_passes(good, tmp_path):
    info = upload_validation.validate(good)
    assert info.width == 64 and info.height == 48 and 0.9 < info.duration < 1.2
    audio = make(tmp_path / "a.wav", source="sine=duration=1")
    assert upload_validation.validate(audio).has_audio


def test_an_hls_playlist_renamed_mp4_is_refused(tmp_path):
    path = tmp_path / "movie.mp4"
    path.write_text("#EXTM3U\n#EXT-X-VERSION:3\n#EXTINF:1,\nhttp://127.0.0.1:9/seg.ts\n#EXT-X-ENDLIST\n")
    assert code_of(path) == "upload.unsafe_input"


@pytest.mark.parametrize(
    "text",
    [
        "ffconcat version 1.0\nfile '/etc/passwd'\n",
        "file '/etc/passwd'\nfile 'http://example.invalid/x.mp4'\n",
        '<?xml version="1.0"?><MPD><Period/></MPD>',
        "v=0\no=- 0 0 IN IP4 127.0.0.1\ns=x\n",
        "just some notes about the shoot\n",
    ],
)
def test_scripts_manifests_and_any_plain_text_are_refused(tmp_path, text):
    path = tmp_path / "clip.mkv"
    path.write_text(text)
    assert code_of(path) == "upload.unsafe_input"


def test_a_playlist_that_hides_behind_binary_bytes_never_reaches_a_demuxer(tmp_path):
    """Not text, so it gets past the sniff: the probe's format whitelist still refuses every non-media demuxer."""
    path = tmp_path / "x.mp4"
    path.write_bytes(b"\x00ffconcat version 1.0\nfile '/etc/passwd'\n")
    assert code_of(path) in ("media.unreadable", "upload.unsupported_format")


def test_a_truncated_file_is_unreadable(good, tmp_path):
    data = good.read_bytes()
    cut = tmp_path / "cut.mp4"
    cut.write_bytes(data[: len(data) // 3])
    assert code_of(cut) == "media.unreadable"


def test_an_empty_container_has_no_streams(tmp_path):
    def box(kind, payload=b""):
        return struct.pack(">I4s", 8 + len(payload), kind) + payload

    mvhd = box(b"mvhd", bytes(4) + bytes(8) + struct.pack(">II", 1000, 0) + bytes(80))
    path = tmp_path / "empty.mp4"
    path.write_bytes(box(b"ftyp", b"isom\0\0\2\0isom") + box(b"moov", mvhd))
    assert code_of(path) == "media.unreadable"


def test_zero_duration_is_refused(tmp_path):
    path = tmp_path / "silent.wav"
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
    assert code_of(path) == "media.unreadable"  # ffprobe gives no duration for a file with no samples
    with pytest.raises(ImportError_) as caught:
        ru.check_caps(MediaInfo(0.0, None, None, True))
    assert caught.value.error_code == "media.unreadable"


@pytest.mark.parametrize("size", ["4200x16", "16x4200"])
def test_huge_dimensions_are_over_the_cap(tmp_path, size):
    path = make(tmp_path / "wide.mkv", "-c:v", "libx264", "-pix_fmt", "yuv420p", source=f"color=size={size}:rate=1:d=1")
    info = upload_validation.validate(path)
    with pytest.raises(ImportError_) as caught:
        ru.check_caps(info)
    assert caught.value.error_code == "upload.limit_exceeded"
    assert caught.value.details["limit"] in ("max_width", "max_height")


def test_a_codec_or_container_off_the_list_is_refused(tmp_path):
    raw = make(tmp_path / "raw.mkv", "-c:v", "rawvideo", "-pix_fmt", "yuv420p")
    assert code_of(raw) == "upload.unsupported_format"
    gif = make(tmp_path / "pic.gif", "-frames:v", "1")
    assert code_of(gif) == "upload.unsupported_format"
    mpeg_png = make(tmp_path / "x.mkv", "-c:v", "png")
    assert code_of(mpeg_png) == "upload.unsupported_format"


def test_the_gate_runs_at_upload_completion_and_leaves_no_object(s3_area, tmp_path, monkeypatch):
    from split_video.s3_media_store import S3MediaStore

    client, bucket, prefix = s3_area("s3-moto")
    media = S3MediaStore(client, bucket, prefix)
    playlist = b"#EXTM3U\n#EXTINF:1,\nhttp://127.0.0.1:9/seg.ts\n"
    state = ru.start(media, "movie.mp4", len(playlist), hashlib.sha256(playlist).hexdigest())
    import httpx

    for part in ru.part_urls(media, state["upload_id"], [1])["parts"]:
        r = httpx.request(part["method"], part["url"], content=playlist, headers=part["headers"], timeout=60)
        assert r.status_code == 200
    with pytest.raises(ImportError_) as caught:
        ru.complete(media, state["upload_id"])
    assert caught.value.error_code == "upload.unsafe_input"
    assert list(media.iter_objects()) == []
    with pytest.raises(ImportError_) as again:
        ru.status(media, state["upload_id"])
    assert again.value.error_code == "upload.not_found"


# --- hardening ---------------------------------------------------------------------------------------------------


@pytest.fixture
def hosted(monkeypatch):
    monkeypatch.setattr(ffmpeg, "_hardened", True)


def test_harden_pins_every_input_and_closes_stdin(hosted):
    assert ffmpeg.harden(["ffmpeg", "-ss", "1", "-i", "a.mp4", "-i", "b.mp4", "-f", "null", "-"]) == [
        "ffmpeg", "-nostdin", "-ss", "1", "-protocol_whitelist", "file,pipe", "-i", "a.mp4",
        "-protocol_whitelist", "file,pipe", "-i", "b.mp4", "-f", "null", "-",
    ]  # fmt: skip
    assert ffmpeg.harden(["/usr/bin/ffprobe", "-v", "error", "x.mp4"])[:3] == [
        "/usr/bin/ffprobe", "-protocol_whitelist", "file,pipe",
    ]  # fmt: skip
    piped = ffmpeg.harden(["ffmpeg", "-i", "-", "-f", "null", "-"])
    assert piped[:5] == ["ffmpeg", "-nostdin", "-protocol_whitelist", "pipe,fd", "-i"]
    wide = ffmpeg.harden(["ffmpeg", "-nostdin", "-protocol_whitelist", "file,http,tcp", "-i", "a"])
    assert wide.count("-protocol_whitelist") == 1 and "http" not in " ".join(wide)
    assert ffmpeg.harden(["tesseract", "-i", "x"]) == ["tesseract", "-i", "x"]


def test_local_mode_is_left_alone(monkeypatch):
    monkeypatch.setattr(ffmpeg, "_hardened", False)
    monkeypatch.delenv(ffmpeg.HARDEN_ENV, raising=False)
    cmd = ["ffmpeg", "-i", "a"]
    assert ffmpeg.harden(cmd) is cmd


class _Hits(http.server.BaseHTTPRequestHandler):
    hits: ClassVar[list[str]] = []

    def do_GET(self):
        _Hits.hits.append(self.path)
        self.send_response(404)
        self.end_headers()

    def log_message(self, *args):
        pass


def _serve():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Hits)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_a_playlist_cannot_make_ffmpeg_reach_a_url(tmp_path, monkeypatch):
    """ffmpeg's own default for a local input already refuses http segments, so the command asks for a wide whitelist
    on purpose. The control run (not hardened) shows the fixture works and fetches the segment; the hardened run
    replaces the whitelist and makes no request."""
    server = _serve()
    try:
        playlist = tmp_path / "list.m3u8"
        playlist.write_text(
            f"#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\nhttp://127.0.0.1:{server.server_port}/seg.ts\n#EXT-X-ENDLIST\n"
        )
        cmd = ["ffmpeg", "-v", "error", "-protocol_whitelist", "file,http,tcp", "-i", str(playlist), "-f", "null", "-"]
        monkeypatch.setattr(ffmpeg, "_hardened", False)
        monkeypatch.delenv(ffmpeg.HARDEN_ENV, raising=False)
        _Hits.hits.clear()
        ffmpeg.run_command(cmd, capture_output=True, timeout=30)
        assert _Hits.hits, "control: ffmpeg should have fetched the segment when not hardened"
        monkeypatch.setattr(ffmpeg, "_hardened", True)
        _Hits.hits.clear()
        done = ffmpeg.run_command(cmd, capture_output=True, timeout=30)
        assert not _Hits.hits and done.returncode != 0
        probe = ffmpeg.run_command(["ffprobe", "-v", "error", str(playlist)], capture_output=True, timeout=30)
        assert not _Hits.hits and probe.returncode != 0
    finally:
        server.shutdown()


def test_hardened_ffmpeg_still_does_normal_work(good, hosted, tmp_path):
    out = tmp_path / "out.mp4"
    done = ffmpeg.run_cancellable(["ffmpeg", "-v", "error", "-i", str(good), "-t", "0.5", "-y", str(out)])
    assert done.returncode == 0 and out.stat().st_size > 0
    assert ffmpeg.probe_media(good).width == 64


def _spawn_sites():
    """Every call that starts a process: (file, function, call)."""
    found = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text())
        for func in ast.walk(tree):
            if not isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef | ast.Module):
                continue
            name = getattr(func, "name", "<module>")
            for node in ast.walk(func):
                if isinstance(node, ast.Call):
                    target = ast.unparse(node.func)
                    if target in {
                        "subprocess.run", "subprocess.Popen", "subprocess.check_output", "subprocess.check_call",
                        "subprocess.call", "subprocess.getoutput", "subprocess.getstatusoutput", "os.system",
                        "os.popen", "asyncio.create_subprocess_exec", "asyncio.create_subprocess_shell",
                        "os.execv", "os.execvp", "os.spawnv",
                    }:  # fmt: skip
                        found.append((str(path.relative_to(SRC)), name, target))
    return set(found)


def test_no_code_starts_ffmpeg_around_the_hardened_helpers():
    """Only `ffmpeg.run_command` and `ffmpeg.spawn` may start a process (they call `harden`); the one other call is
    tesseract's `--version`. A new subprocess call anywhere else fails here: route it through the helpers."""
    allowed = {
        ("ffmpeg.py", "run_command", "subprocess.run"),
        ("ffmpeg.py", "spawn", "subprocess.Popen"),
        ("ocr.py", "_tesseract_version", "subprocess.run"),
        ("content_scanner.py", "scan", "subprocess.run"),  # the operator-configured scanner, not ffmpeg
    }
    sites = {s for s in _spawn_sites() if s[1] != "<module>"}
    assert sites <= allowed, sorted(sites - allowed)
    source = (SRC / "ffmpeg.py").read_text()
    assert "harden(cmd)" in source.split("def run_command")[1].split("def spawn")[0]
    assert "harden(cmd)" in source.split("def spawn")[1].split("def _require_binary")[0]
    from_imports = [
        n for p in SRC.rglob("*.py") for n in ast.walk(ast.parse(p.read_text()))
        if isinstance(n, ast.ImportFrom) and n.module == "subprocess" and any(a.name in ("run", "Popen", "check_output") for a in n.names)
    ]  # fmt: skip
    assert not from_imports, "import subprocess and call ffmpeg.run_command / ffmpeg.spawn instead"
