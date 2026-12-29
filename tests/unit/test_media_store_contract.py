"""The MediaStore contract: one suite, run against every implementation.

`local` and `memory` always run. `s3-moto` runs against moto's in-process S3 server (a fake; needs the dev group).
`s3-real` runs against a real S3 server when SPLIT_VIDEO_TEST_S3_ENDPOINT_URL is set (the CI `hosted-contract` job) and is
skipped with that reason otherwise. A new store implementation is added to `BACKENDS` and must pass all of it.
"""

import os
import subprocess
import time
from pathlib import Path

import httpx
import pytest

from split_video.ffmpeg import MediaInfo, ProbeError
from split_video.local_media_store import LocalMediaStore
from split_video.media_store import (
    InMemoryMediaStore,
    MediaNotFoundError,
    MediaOutsideRootError,
    MediaStore,
    PresigningMediaStore,
)

BACKENDS = ["local", "memory", "s3-moto", "s3-real"]
INFO = MediaInfo(duration=1.0, width=320, height=240, has_audio=True)


def _make_store(kind, tmp_path, s3_area):
    if kind == "local":
        return LocalMediaStore(tmp_path)
    if kind == "memory":
        return InMemoryMediaStore(materialise=True)  # real scratch files, so local_path and write_local work
    from split_video.s3_media_store import S3MediaStore

    client, bucket, prefix = s3_area(kind)
    return S3MediaStore(client, bucket, prefix)


@pytest.fixture(params=BACKENDS)
def store(request, tmp_path, s3_area):
    return _make_store(request.param, tmp_path, s3_area)


def put(store, media_id, data=b"", *, info=INFO):
    """Create a file in whichever kind of store (the in-memory one is told what a probe should say)."""
    if isinstance(store, InMemoryMediaStore):
        store.add(media_id, data, info=info)
    else:
        store.write_bytes(media_id, data)


def replace_same_size(store, media_id, data):
    """Change a file's content, keeping its size, the way an editor re-saving it would."""
    if isinstance(store, InMemoryMediaStore):
        store.add(media_id, data, info=INFO, mtime=99.0)
    else:
        store.write_bytes(media_id, data)
        if isinstance(store, LocalMediaStore):
            later = time.time() + 5
            os.utime(store.root / media_id, (later, later))


@pytest.fixture
def tree(store):
    for media_id in (
        "concert.mp4",
        "notes.txt",
        ".hidden.mp4",
        "concert_split/01 - concert.mp4",
        "concert_split/02 - concert.mp4",
        ".git/config",
    ):
        put(store, media_id)
    return store


@pytest.fixture(scope="module")
def real_clip(tmp_path_factory):
    path = tmp_path_factory.mktemp("clip") / "clip.mp4"
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10:duration=1"]
    cmd += ["-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-shortest", "-pix_fmt", "yuv420p", str(path)]
    try:
        subprocess.run(cmd, check=True, timeout=60, capture_output=True)
    except (FileNotFoundError, subprocess.CalledProcessError) as exc:
        pytest.skip(f"ffmpeg could not make a test clip: {exc}")
    return path.read_bytes()


def test_every_implementation_satisfies_the_interface(store):
    assert isinstance(store, MediaStore)


def test_only_object_stores_presign(store):
    assert isinstance(store, PresigningMediaStore) == store.__class__.__name__.startswith("S3")


def test_root_listing_has_videos_and_dirs_but_no_other_or_hidden_entries(tree):
    listing = tree.list_dir()
    assert {e.name for e in listing.entries} == {"concert.mp4", "concert_split"}
    assert (listing.cwd, listing.parent) == ("", None)


def test_dirs_sort_before_files_alphabetically(tree):
    put(tree, "aardvark.mp4")
    assert [e.name for e in tree.list_dir().entries] == ["concert_split", "aardvark.mp4", "concert.mp4"]


def test_subdirectory_listing_reports_ids_cwd_and_parent(tree):
    listing = tree.list_dir("concert_split")
    assert (listing.cwd, listing.parent) == ("concert_split", "")
    assert {e.path for e in listing.entries} == {"concert_split/01 - concert.mp4", "concert_split/02 - concert.mp4"}
    assert all(not e.is_dir for e in listing.entries)


def test_audio_files_are_listed_for_audio_tracks(store):
    put(store, "song.mp3")
    put(store, "voice.WAV")
    assert {e.name for e in store.list_dir().entries} == {"song.mp3", "voice.WAV"}


def test_listing_a_missing_directory_or_a_file_is_not_found(tree):
    for path in ("does-not-exist", "concert.mp4"):
        with pytest.raises(MediaNotFoundError):
            tree.list_dir(path)


def test_traversal_outside_the_root_is_rejected(tree):
    for bad in ("../", "..", "a/../../x.mp4"):
        with pytest.raises(MediaOutsideRootError):
            tree.resolve(bad)
    with pytest.raises(MediaOutsideRootError):
        tree.list_dir("..")
    with pytest.raises(MediaOutsideRootError):
        tree.stat("../secret.mp4")


def test_a_leading_slash_means_root_relative_unless_strict(tree):
    assert tree.resolve("/concert_split") == "concert_split"
    assert tree.resolve("") == ""
    assert tree.resolve("concert_split/../concert.mp4") == "concert.mp4"
    with pytest.raises(MediaOutsideRootError):
        tree.resolve("/etc/passwd", strict=True)
    assert tree.resolve("concert.mp4", strict=True) == "concert.mp4"


def test_exists_is_file_stat_and_probe_of_a_missing_file(tree):
    assert tree.is_file("concert.mp4") and tree.exists("concert_split") and not tree.is_file("concert_split")
    assert tree.exists("") and not tree.is_file("")
    assert not tree.exists("nope.mp4")
    assert tree.stat("concert.mp4").size == 0
    with pytest.raises(MediaNotFoundError):
        tree.stat("nope.mp4")
    with pytest.raises(MediaNotFoundError):
        tree.probe("nope.mp4")


def test_stat_reports_size_and_a_plausible_mtime(store):
    put(store, "a.mp4", b"12345")
    stat = store.stat("a.mp4")
    assert stat.size == 5
    assert abs(stat.mtime - time.time()) < 3600 or isinstance(store, InMemoryMediaStore)


def test_probe_reads_the_real_media(store, real_clip):
    put(store, "clip.mp4", real_clip)
    info = store.probe("clip.mp4")
    assert (info.width, info.height, info.has_audio) == (320, 240, True)
    assert info.duration == pytest.approx(1.0, abs=0.3)


def test_probe_of_something_that_is_not_media_is_a_probe_error(store):
    if isinstance(store, InMemoryMediaStore):
        pytest.skip("the in-memory store reports what it was told, not what the bytes are")
    store.write_bytes("junk.mp4", b"this is not a video")
    with pytest.raises(ProbeError):
        store.probe("junk.mp4")


def test_id_helpers(store):
    assert store.name("a/b/gig.mp4") == "gig.mp4"
    assert store.join("a/b", "x.mp4") == "a/b/x.mp4" and store.join("", "x.mp4") == "x.mp4"
    assert store.export_dir("a/b/gig.mp4") == "a/b/gig_split" and store.export_dir("gig.mp4") == "gig_split"


def test_write_bytes_and_open_read_round_trip(store):
    store.write_bytes("out/manifest.json", b"hello")
    with store.open_read("out/manifest.json") as f:
        f.seek(2)
        assert f.read() == b"llo"
        f.seek(-2, 2)
        assert f.read() == b"lo"
        f.seek(0)
        assert f.read(2) == b"he" and f.tell() == 2
    with pytest.raises(MediaNotFoundError):
        store.open_read("out/missing")


def test_open_read_seeks_into_a_large_file_without_reading_it_all(store):
    data = bytes(range(256)) * 20000  # 5 MB, more than one read buffer
    store.write_bytes("big.mp4", data)
    with store.open_read("big.mp4") as f:
        f.seek(3_000_000)
        assert f.read(1000) == data[3_000_000:3_001_000]
        f.seek(len(data) - 10)
        assert f.read() == data[-10:]
        assert f.read(5) == b""


def test_overwrite_replaces_the_content(store):
    store.write_bytes("a.mp4", b"first")
    store.write_bytes("a.mp4", b"second!")
    assert store.stat("a.mp4").size == 7
    with store.open_read("a.mp4") as f:
        assert f.read() == b"second!"


def test_delete_removes_the_media_and_ignores_a_missing_one(store):
    store.write_bytes("sub/gone.mp4", b"x")
    store.delete("sub/gone.mp4")
    assert not store.exists("sub/gone.mp4")
    store.delete("sub/gone.mp4")  # already gone: not an error
    store.delete("never-existed.mp4")


def test_write_local_commits_what_ffmpeg_wrote(store):
    with store.write_local("renders/out.mp4") as path:
        path.write_bytes(b"video")
    with store.open_read("renders/out.mp4") as f:
        assert f.read() == b"video"
    assert store.stat("renders/out.mp4").size == 5


def test_a_failed_write_local_commits_nothing(store):
    if isinstance(store, LocalMediaStore):
        pytest.skip("the local store has written in place by then; a cancelled job calls delete() (media_store.py)")
    with pytest.raises(RuntimeError), store.write_local("out.mp4") as path:
        path.write_bytes(b"half")
        raise RuntimeError("ffmpeg died")
    assert not store.exists("out.mp4")


def test_local_path_gives_ffmpeg_the_media_bytes_and_keeps_the_extension(store):
    put(store, "dir/a.mp4", b"payload")
    with store.local_path("dir/a.mp4") as path:
        assert path.read_bytes() == b"payload"
        assert path.suffix == ".mp4"
    if not isinstance(store, LocalMediaStore):  # a local path to a missing file is just a path that is not there
        with pytest.raises(MediaNotFoundError), store.local_path("dir/missing.mp4"):
            pass


def test_models_dir_is_a_real_directory_that_keeps_its_files_between_calls(store):
    with store.models_dir() as path:
        (Path(path) / "weights.bin").write_bytes(b"w")
    with store.models_dir() as path:
        assert (Path(path) / "weights.bin").read_bytes() == b"w"


def test_a_derived_id_is_an_ordinary_id_stored_with_the_media_but_not_listed(store):
    put(store, "sub/video.mp4", b"hello")
    derived = store.derived_id("sub/video.mp4", "proxy.mp4")
    assert derived != "sub/video.mp4" and store.resolve(derived) == derived
    store.write_bytes(derived, b"proxy")
    assert store.stat(derived).size == 5
    assert [e.name for e in store.list_dir("sub").entries] == ["video.mp4"]
    store.delete(derived)
    assert not store.exists(derived)


def test_display_path_names_the_media(store):
    assert "gig.mp4" in store.display_path("a/gig.mp4")


# --- derived caches ------------------------------------------------------------------


def test_cache_round_trips_and_names_do_not_collide(store):
    put(store, "video.mp4", b"hello")
    assert store.load_cache("video.mp4", "silence") is None
    store.save_cache("video.mp4", "silence", {"-35.0": [[1.0, 2.0]]})
    store.save_cache("video.mp4", "waveform", {"kind": "waveform"})
    assert store.load_cache("video.mp4", "silence") == {"-35.0": [[1.0, 2.0]]}
    assert store.load_cache("video.mp4", "waveform") == {"kind": "waveform"}


def test_cache_misses_when_the_media_changed_size(store):
    put(store, "video.mp4", b"hello")
    store.save_cache("video.mp4", "silence", {"a": 1})
    put(store, "video.mp4", b"hello, but longer now")
    assert store.load_cache("video.mp4", "silence") is None


def test_cache_misses_when_the_media_changed_but_not_its_size(store):
    put(store, "video.mp4", b"hello")
    store.save_cache("video.mp4", "silence", {"a": 1})
    replace_same_size(store, "video.mp4", b"jello")
    assert store.load_cache("video.mp4", "silence") is None


def test_a_cache_for_missing_media_is_a_miss_and_saving_one_is_not_found(store):
    assert store.load_cache("nope.mp4", "silence") is None
    with pytest.raises((MediaNotFoundError, FileNotFoundError)):
        store.save_cache("nope.mp4", "silence", {"a": 1})


# --- the asset table ----------------------------------------------------------------


def test_asset_table_round_trips_and_starts_empty(store):
    assert store.load_asset_table() is None
    store.save_asset_table({"assets": {"a1": {"media": "x.mp4"}}})
    assert store.load_asset_table() == {"assets": {"a1": {"media": "x.mp4"}}}
    store.save_asset_table({"assets": {}})
    assert store.load_asset_table() == {"assets": {}}


# --- object stores only: presigned URLs ---------------------------------------------


@pytest.fixture(params=["s3-moto", "s3-real"])
def s3(request, tmp_path, s3_area):
    store = _make_store(request.param, tmp_path, s3_area)
    store.kind = request.param
    return store


def _http(request):
    return httpx.request(request.method, request.url, headers=request.headers, timeout=30)


def test_a_presigned_get_reads_the_object_and_honours_ranges(s3):
    s3.write_bytes("v/clip.mp4", bytes(range(100)))
    signed = s3.presign_get("v/clip.mp4")
    assert signed.method == "GET" and signed.expires_in == 900
    assert httpx.get(signed.url, timeout=30).content == bytes(range(100))
    part = httpx.get(signed.url, headers={"Range": "bytes=10-19"}, timeout=30)
    assert part.status_code == 206 and part.content == bytes(range(10, 20))


def test_a_presigned_get_can_sign_the_response_type(s3):
    s3.write_bytes("v/proxy", b"x" * 10)  # stored with no content type, as a derived file is
    typed = httpx.get(s3.presign_get("v/proxy", content_type="video/mp4").url, timeout=30)
    assert typed.status_code == 200 and typed.headers["content-type"] == "video/mp4"


def test_a_presigned_get_can_sign_the_download_name(s3):
    s3.write_bytes("v/out.mp4", b"x" * 10)
    named = httpx.get(
        s3.presign_get("v/out.mp4", content_disposition='attachment; filename="my cut.mp4"').url, timeout=30
    )
    assert named.status_code == 200 and named.headers["content-disposition"] == 'attachment; filename="my cut.mp4"'


def test_a_presigned_put_uploads_one_object(s3):
    signed = s3.presign_put("up/new.mp4", content_type="video/mp4")
    assert signed.method == "PUT" and signed.headers == {"Content-Type": "video/mp4"}
    response = httpx.put(signed.url, content=b"uploaded", headers=signed.headers, timeout=30)
    assert response.status_code == 200
    with s3.open_read("up/new.mp4") as f:
        assert f.read() == b"uploaded"


def test_a_presigned_url_covers_one_object_and_one_verb(s3):
    if s3.kind == "s3-moto":
        pytest.skip("moto does not check request signatures; the real-server run does")
    s3.write_bytes("a.mp4", b"a")
    s3.write_bytes("b.mp4", b"b")
    get_a = s3.presign_get("a.mp4").url
    assert httpx.get(get_a.replace("a.mp4", "b.mp4"), timeout=30).status_code in (400, 403)  # signature mismatch
    assert httpx.put(get_a, content=b"x", timeout=30).status_code in (400, 403)  # a read URL cannot write


def test_presigning_a_missing_object_for_reading_is_not_found(s3):
    with pytest.raises(MediaNotFoundError):
        s3.presign_get("nope.mp4")


def test_a_presign_lifetime_is_bounded(s3):
    s3.write_bytes("a.mp4", b"a")
    for bad in (0, 3601):
        with pytest.raises(ValueError, match="between 1 and"):
            s3.presign_get("a.mp4", expires_in=bad)


def test_two_prefixes_in_one_bucket_cannot_see_each_other(s3):
    from split_video.s3_media_store import S3MediaStore

    other = S3MediaStore(s3._client, s3._bucket, s3._prefix.rstrip("/") + "-other")
    s3.write_bytes("mine.mp4", b"x")
    assert not other.exists("mine.mp4") and other.list_dir().entries == []
    with pytest.raises(MediaOutsideRootError):
        other.stat("../" + s3._prefix + "mine.mp4")
