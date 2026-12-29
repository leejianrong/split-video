"""Resumable upload (SPL-214): parts straight to the object store, resume, dedup, the caps and the failure codes.

Runs on S3 (moto in process; the real server in the CI `hosted-contract` job) because an upload needs an object store.
Parts here are 5 MiB (S3's minimum for all but the last) so a 12 MB file is three parts.
"""

import hashlib
import subprocess

import httpx
import pytest

from split_video import resumable_upload as ru
from split_video.ffmpeg import MediaInfo
from split_video.local_media_store import LocalMediaStore
from split_video.media_import import ImportError_

PART = 5 * 1024 * 1024


@pytest.fixture(params=["s3-moto", "s3-real"])
def media(request, s3_area):
    from split_video.s3_media_store import S3MediaStore

    client, bucket, prefix = s3_area(request.param)
    return S3MediaStore(client, bucket, prefix)


@pytest.fixture(autouse=True)
def small_parts(monkeypatch):
    monkeypatch.setattr(ru, "PART_SIZE", PART)


@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    """About 12 MB of real, readable video (MPEG-4 of noise, which does not compress, so it is big and quick to make)."""
    path = tmp_path_factory.mktemp("clip") / "big.mkv"
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "testsrc=size=400x300:rate=10:duration=10,noise=alls=100:allf=t",
    ]
    cmd += ["-c:v", "mpeg4", "-q:v", "1", str(path)]
    try:
        subprocess.run(cmd, check=True, timeout=60, capture_output=True)
    except (FileNotFoundError, subprocess.CalledProcessError) as exc:
        pytest.skip(f"ffmpeg could not make a test clip: {exc}")
    data = path.read_bytes()
    assert 2 * PART < len(data) < 3 * PART
    return data


def sha(data):
    return hashlib.sha256(data).hexdigest()


def send(media, state, data, only=None):
    """What a client does: ask for URLs, PUT each part's bytes to its URL."""
    numbers = only or list(range(1, state["part_count"] + 1))
    for part in ru.part_urls(media, state["upload_id"], numbers)["parts"]:
        start = (part["part_number"] - 1) * state["part_size"]
        body = data[start : start + part["size"]]
        assert len(body) == part["size"]
        response = httpx.request(part["method"], part["url"], content=body, headers=part["headers"], timeout=60)
        assert response.status_code == 200, response.text


def error_code(fn, *args):
    with pytest.raises(ImportError_) as caught:
        fn(*args)
    return caught.value.error_code


def test_a_file_goes_up_in_parts_and_is_accepted(media, clip):
    state = ru.start(media, "gig.mkv", len(clip), sha(clip))
    assert state["status"] == "uploading" and state["part_count"] == 3 and state["part_size"] == PART
    assert state["media_id"] == "gig.mkv" and state["deduplicated"] is False and state["parts_uploaded"] == []
    assert state["limits"] == ru.LIMITS
    send(media, state, clip)
    done = ru.complete(media, state["upload_id"])
    assert done["status"] == "complete" and done["media_id"] == "gig.mkv" and len(done["parts_uploaded"]) == 0
    with media.open_read("gig.mkv") as f:
        assert f.read() == clip
    assert ru.complete(media, state["upload_id"]) == done  # idempotent
    assert ru.status(media, state["upload_id"])["status"] == "complete"


def test_an_interrupted_upload_resumes_with_only_the_missing_parts(media, clip):
    state = ru.start(media, "gig.mkv", len(clip), sha(clip))
    send(media, state, clip, only=[1, 3])  # part 2 never arrived
    seen = ru.status(media, state["upload_id"])
    assert [p["part_number"] for p in seen["parts_uploaded"]] == [1, 3]
    assert [p["size"] for p in seen["parts_uploaded"]] == [PART, len(clip) - 2 * PART]
    incomplete = pytest.raises(ImportError_, ru.complete, media, state["upload_id"])
    assert incomplete.value.error_code == "upload.incomplete" and incomplete.value.details["missing"] == [2]
    send(media, state, clip, only=[2])
    assert ru.complete(media, state["upload_id"])["status"] == "complete"


def test_the_same_file_again_is_deduplicated_and_sends_nothing(media, clip):
    first = ru.start(media, "gig.mkv", len(clip), sha(clip))
    send(media, first, clip)
    ru.complete(media, first["upload_id"])
    again = ru.start(media, "copy of gig.mkv", len(clip), sha(clip))
    assert again["status"] == "complete" and again["deduplicated"] is True
    assert again["media_id"] == "gig.mkv" and again["parts_uploaded"] == []
    media.delete("gig.mkv")  # the object is gone: the index must not claim it
    third = ru.start(media, "gig.mkv", len(clip), sha(clip))
    assert third["status"] == "uploading" and third["deduplicated"] is False


def test_a_name_that_is_taken_gets_a_free_one(media, clip):
    media.write_bytes("gig.mkv", b"x")
    state = ru.start(media, "gig.mkv", len(clip), sha(clip))
    assert state["media_id"] == "gig (2).mkv"


def test_a_wrong_checksum_deletes_the_file(media, clip):
    state = ru.start(media, "gig.mkv", len(clip), sha(clip[:-1] + b"?"))
    send(media, state, clip)
    assert error_code(ru.complete, media, state["upload_id"]) == "upload.checksum_mismatch"
    assert not media.exists("gig.mkv")
    assert error_code(ru.status, media, state["upload_id"]) == "upload.not_found"


def test_media_over_the_caps_is_refused_and_deleted(media, clip, monkeypatch):
    monkeypatch.setattr(ru, "MAX_DURATION_SECONDS", 5)  # the clip lasts 10 s
    state = ru.start(media, "gig.mkv", len(clip), sha(clip))
    send(media, state, clip)
    with pytest.raises(ImportError_) as caught:
        ru.complete(media, state["upload_id"])
    assert (
        caught.value.error_code == "upload.limit_exceeded" and caught.value.details["limit"] == "max_duration_seconds"
    )
    assert not media.exists("gig.mkv")


def test_the_caps_are_6_hours_4096_wide_and_60_fps():
    ru.check_caps(MediaInfo(6 * 3600, 4096, 2160, True, 59.94))
    for info, limit in (
        (MediaInfo(6 * 3600 + 1, 1920, 1080, True, 30.0), "max_duration_seconds"),
        (MediaInfo(60, 4097, 2160, True, 30.0), "max_width"),
        (MediaInfo(60, 1920, 1080, True, 120.0), "max_fps"),
    ):
        with pytest.raises(ImportError_) as caught:
            ru.check_caps(info)
        assert caught.value.error_code == "upload.limit_exceeded" and caught.value.details["limit"] == limit


def test_something_that_is_not_media_is_refused(media):
    for junk, code in (
        (b"this is not a video" * 10, "upload.unsafe_input"),
        (bytes(range(256)) * 8, "media.unreadable"),
    ):
        state = ru.start(media, "junk.mp4", len(junk), sha(junk))
        send(media, state, junk)
        assert error_code(ru.complete, media, state["upload_id"]) == code
        assert not media.exists("junk.mp4")


def test_the_start_checks(media):
    assert error_code(ru.start, media, "gig.mp4", ru.MAX_BYTES + 1, "a" * 64) == "upload.too_large"
    assert error_code(ru.start, media, "gig.mp4", 0, "a" * 64) == "upload.empty"
    assert error_code(ru.start, media, "gig.mp4", 10, "xyz") == "upload.invalid_hash"
    assert error_code(ru.start, media, "gig.txt", 10, "a" * 64) == "upload.unsupported_type"
    assert error_code(ru.start, media, "", 10, "a" * 64) == "upload.invalid_name"
    assert media.list_dir().entries == []  # nothing was left behind


def test_part_numbers_and_upload_ids_are_checked(media, clip):
    state = ru.start(media, "gig.mkv", len(clip), sha(clip))
    for bad in ([], [0], [4]):
        assert error_code(ru.part_urls, media, state["upload_id"], bad) == "upload.invalid_part"
    assert error_code(ru.part_urls, media, "no-such-upload-id", [1]) == "upload.not_found"
    assert error_code(ru.status, media, "../../etc/passwd") == "upload.not_found"


def test_a_part_url_accepts_exactly_its_size(media, clip):
    state = ru.start(media, "gig.mkv", len(clip), sha(clip))
    part = ru.part_urls(media, state["upload_id"], [1])["parts"][0]
    assert part["size"] == PART and part["method"] == "PUT" and part["expires_in"] == ru.URL_SECONDS
    short = httpx.put(part["url"], content=clip[: PART - 1], timeout=60)
    long = httpx.put(part["url"], content=clip[: PART + 1], timeout=60)
    if short.status_code == 200 or long.status_code == 200:
        pytest.skip("this S3 server does not enforce a signed Content-Length (moto does not check signatures)")
    assert short.status_code in (400, 403) and long.status_code in (400, 403)


def test_a_part_of_the_wrong_size_fails_completion(media, clip):
    state = ru.start(media, "gig.mkv", len(clip), sha(clip))
    send(media, state, clip, only=[1, 3])
    url = ru.part_urls(media, state["upload_id"], [2])["parts"][0]["url"]
    httpx.put(url, content=clip[PART : 2 * PART - 5], timeout=60)  # short; may be refused by a strict server
    try:
        ru.complete(media, state["upload_id"])
    except ImportError_ as exc:
        assert exc.error_code == "upload.incomplete"
    else:  # pragma: no cover
        pytest.fail("an upload with a short part must not complete")


def test_abort_drops_the_upload_and_its_parts(media, clip):
    state = ru.start(media, "gig.mkv", len(clip), sha(clip))
    send(media, state, clip, only=[1])
    aborted = ru.abort(media, state["upload_id"])
    assert aborted["status"] == "aborted"
    assert error_code(ru.status, media, state["upload_id"]) == "upload.not_found"
    assert not media.exists("gig.mkv")
    done = ru.start(media, "gig.mkv", len(clip), sha(clip))
    send(media, done, clip)
    ru.complete(media, done["upload_id"])
    assert error_code(ru.abort, media, done["upload_id"]) == "upload.not_active"


def test_local_files_say_what_to_use_instead(tmp_path):
    local = LocalMediaStore(tmp_path)
    assert error_code(ru.start, local, "gig.mp4", 10, "a" * 64) == "upload.unsupported_backend"
    assert error_code(ru.status, local, "x" * 12) == "upload.unsupported_backend"


def test_the_state_files_are_hidden_from_listings(media, clip):
    ru.start(media, "gig.mkv", len(clip), sha(clip))
    assert media.list_dir().entries == []  # `.split-video-uploads/` is a hidden directory
