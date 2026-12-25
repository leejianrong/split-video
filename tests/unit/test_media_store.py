"""The local store's on-disk layout (which existing caches and sidecars depend on) and the in-memory store's
own behaviour. The behaviour every store shares is in `test_media_store_contract.py`."""

import json
import os
import threading

import pytest

from split_video.ffmpeg import MediaInfo, ProbeError
from split_video.local_media_store import CACHE_DIR_NAME, LocalMediaStore
from split_video.media_store import InMemoryMediaStore, MediaOutsideRootError

INFO = MediaInfo(duration=12.0, width=320, height=240, has_audio=True)


def _tree(store, files):
    for media_id, data in files.items():
        path = store.root / media_id
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


# --- the local store's layout --------------------------------------------------------


def test_cache_files_live_in_the_hidden_sidecar_dir_next_to_the_video(tmp_path):
    store = LocalMediaStore(tmp_path)
    _tree(store, {"sub/video.mp4": b"hello"})
    store.save_cache("sub/video.mp4", "silence", {"a": 1})
    assert (tmp_path / "sub" / CACHE_DIR_NAME / "video.mp4.silence.json").exists()
    assert CACHE_DIR_NAME == ".split-video-cache"
    assert not (tmp_path / CACHE_DIR_NAME).exists()  # nothing at the root for a video in a subdir
    assert not list((tmp_path / "sub" / CACHE_DIR_NAME).glob("*.tmp"))


def test_a_cache_written_by_the_old_cache_store_is_still_read(tmp_path):
    """Fixture bytes exactly as editor/cache_store.save wrote them before the MediaStore."""
    video = tmp_path / "video.mp4"
    video.write_bytes(b"hello")
    stat = video.stat()
    cache_dir = tmp_path / ".split-video-cache"
    cache_dir.mkdir()
    old = {"fingerprint": {"size": stat.st_size, "mtime": stat.st_mtime}, "payload": {"-35.0": [[1.0, 2.0]]}}
    (cache_dir / "video.mp4.silence.json").write_text(json.dumps(old, separators=(",", ":")))
    assert LocalMediaStore(tmp_path).load_cache("video.mp4", "silence") == {"-35.0": [[1.0, 2.0]]}


def test_a_saved_cache_is_byte_identical_to_what_the_old_cache_store_wrote(tmp_path):
    video = tmp_path / "video.mp4"
    video.write_bytes(b"hello")
    payload = {"buckets": [[-0.5, 0.5]]}
    LocalMediaStore(tmp_path).save_cache("video.mp4", "waveform", payload)
    stat = video.stat()
    expected = json.dumps(
        {"fingerprint": {"size": stat.st_size, "mtime": stat.st_mtime}, "payload": payload}, separators=(",", ":")
    )
    assert (tmp_path / ".split-video-cache" / "video.mp4.waveform.json").read_text() == expected


def test_a_corrupt_cache_file_is_a_miss(tmp_path):
    (tmp_path / "video.mp4").write_bytes(b"hello")
    cache_dir = tmp_path / CACHE_DIR_NAME
    cache_dir.mkdir()
    (cache_dir / "video.mp4.silence.json").write_text("not json")
    assert LocalMediaStore(tmp_path).load_cache("video.mp4", "silence") is None


def test_local_resolve_follows_symlinks_and_refuses_ones_that_leave_the_root(tmp_path):
    root = tmp_path / "root"
    (root / "real").mkdir(parents=True)
    (root / "real" / "a.mp4").write_bytes(b"x")
    outside = tmp_path / "secret.mp4"
    outside.write_bytes(b"x")
    (root / "link.mp4").symlink_to(root / "real" / "a.mp4")
    (root / "escape.mp4").symlink_to(outside)
    store = LocalMediaStore(root)
    assert store.resolve("link.mp4") == "real/a.mp4"
    with pytest.raises(MediaOutsideRootError):
        store.resolve("escape.mp4")


def test_local_resolve_user_path_accepts_absolute_paths_inside_the_root(tmp_path):
    (tmp_path / "a.mp4").write_bytes(b"x")
    store = LocalMediaStore(tmp_path)
    assert store.resolve_user_path(str(tmp_path / "a.mp4")) == "a.mp4"
    assert store.resolve_user_path("a.mp4") == "a.mp4"
    with pytest.raises(MediaOutsideRootError):
        store.resolve_user_path("/etc/passwd")


def test_local_display_path_and_export_dir(tmp_path):
    store = LocalMediaStore(tmp_path)
    assert store.display_path(store.export_dir("sub/show.mp4")) == str(tmp_path / "sub" / "show_split")


def test_local_probe_is_remembered_per_mtime(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr("split_video.local_media_store.probe_media", lambda path: calls.append(path) or INFO)
    (tmp_path / "a.mp4").write_bytes(b"x")
    store = LocalMediaStore(tmp_path)
    assert store.probe("a.mp4") == INFO and store.probe("a.mp4") == INFO
    assert len(calls) == 1
    os.utime(tmp_path / "a.mp4", (1, 1))
    store.probe("a.mp4")
    assert len(calls) == 2


def test_in_memory_probe_without_info_is_a_probe_error():
    store = InMemoryMediaStore()
    store.add("a.mp4", b"x")
    with pytest.raises(ProbeError):
        store.probe("a.mp4")


def test_in_memory_store_survives_concurrent_writes_and_listing():
    # Regression: iterating _files while another thread added to it raised
    # "dictionary changed size during iteration".
    import sys

    store = InMemoryMediaStore()
    store.add("seed.mp4")
    errors: list[BaseException] = []

    def write(n):
        try:
            for i in range(1000):
                store.add(f"out/{n}-{i}.mp4")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def read():
        try:
            for _ in range(100):
                store.list_dir("out")
                store.exists("out")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    old = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        threads = [threading.Thread(target=write, args=(n,)) for n in range(3)]
        threads += [threading.Thread(target=read) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
    finally:
        sys.setswitchinterval(old)
    assert not errors
