"""Storage quota and the upload guard (SPL-215, SPL-242): refused at start, at part URLs and before the join, with the
numbers in the error; takedown-blocked hashes refused, even when the client lies about the hash.

Runs on moto S3 (and the real S3 server in the CI `hosted-contract` job); needs ffmpeg for the small clips.
"""

import hashlib
import subprocess

import httpx
import pytest

from split_video import resumable_upload as ru
from split_video.blocklist import BlockedHash, InMemoryBlocklist
from split_video.media_import import ImportError_
from split_video.media_store import InMemoryMediaStore
from split_video.quota import DEFAULT_STORAGE_BYTES, STORAGE_ENV, StorageQuota, measure
from split_video.upload_guard import UploadGuard


def make_clip(tmp_path_factory, source, seconds=1):
    path = tmp_path_factory.mktemp("clip") / "c.mkv"
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"{source}=size=320x240:rate=10:duration={seconds}",
    ]
    cmd += ["-c:v", "mpeg4", "-q:v", "5", str(path)]  # a codec the upload gate accepts
    try:
        subprocess.run(cmd, check=True, timeout=60, capture_output=True)
    except (FileNotFoundError, subprocess.CalledProcessError) as exc:
        pytest.skip(f"ffmpeg could not make a test clip: {exc}")
    return path.read_bytes()


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    return [make_clip(tmp_path_factory, s) for s in ("testsrc", "testsrc2", "smptebars")]


@pytest.fixture(params=["s3-moto", "s3-real"])
def media(request, s3_area):
    from split_video.s3_media_store import S3MediaStore

    client, bucket, prefix = s3_area(request.param)
    return S3MediaStore(client, bucket, prefix)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def put_parts(media, state, data):
    for part in ru.part_urls(media, state["upload_id"], list(range(1, state["part_count"] + 1)))["parts"]:
        start = (part["part_number"] - 1) * state["part_size"]
        response = httpx.request(
            part["method"], part["url"], content=data[start : start + part["size"]], headers=part["headers"], timeout=60
        )
        assert response.status_code == 200, response.text


def upload(media, name, data):
    state = ru.start(media, name, len(data), sha(data))
    put_parts(media, state, data)
    return ru.complete(media, state["upload_id"])


def refusal(fn, *args):
    with pytest.raises(ImportError_) as caught:
        fn(*args)
    return caught.value


def test_the_default_is_50_gb_and_the_environment_changes_it():
    assert DEFAULT_STORAGE_BYTES == 50 * 1024**3 == StorageQuota.from_env({}).limit_bytes
    assert StorageQuota.from_env({STORAGE_ENV: "1000"}).limit_bytes == 1000
    assert StorageQuota.from_env({STORAGE_ENV: "0"}).limit_bytes == 0  # off
    with pytest.raises(ValueError, match=STORAGE_ENV):
        StorageQuota.from_env({STORAGE_ENV: "lots"})


def test_usage_is_counted_from_the_store_and_a_store_without_listing_has_no_quota():
    memory = InMemoryMediaStore()
    memory.add("a.mp4", b"x" * 100)
    memory.add("sub/b.mp4", b"y" * 50)
    assert measure(memory).used == 150
    assert StorageQuota(10).report(memory) == {
        "used_bytes": 150,
        "uploading_bytes": 0,
        "limit_bytes": 10,
        "remaining_bytes": 0,
        "percent": 1500.0,
    }
    assert StorageQuota(0).report(memory)["limit_bytes"] is None


def test_an_upload_over_the_quota_is_refused_with_used_limit_and_requested(media, clips):
    first, second, third = clips
    limit = len(first) + len(second) + 1000
    media.upload_guard = UploadGuard(StorageQuota(limit))
    upload(media, "one.mkv", first)
    used_after_one = measure(media).used
    upload(media, "two.mkv", second)
    error = refusal(ru.start, media, "three.mkv", len(third), sha(third))
    assert error.error_code == "quota.storage_exceeded"
    assert error.details["limit"] == limit and error.details["requested"] == len(third)
    assert error.details["used"] > used_after_one
    assert media.upload_guard.quota.report(media)["remaining_bytes"] < len(third)


def test_unfinished_uploads_reserve_their_size_and_deleting_frees_room(media, clips):
    first, second, _ = clips
    media.upload_guard = UploadGuard(StorageQuota(len(first) + len(second) - 1))
    started = ru.start(media, "one.mkv", len(first), sha(first))  # nothing sent yet
    assert measure(media).reserved == len(first)
    assert refusal(ru.start, media, "two.mkv", len(second), sha(second)).error_code == "quota.storage_exceeded"
    ru.abort(media, started["upload_id"])  # the reservation goes with the upload
    assert measure(media).reserved == 0
    done = upload(media, "one.mkv", first)
    assert refusal(ru.start, media, "two.mkv", len(second), sha(second)).error_code == "quota.storage_exceeded"
    media.delete(done["media_id"])
    for gone in ("by-hash/" + sha(first) + ".json", done["upload_id"] + ".json"):
        media.delete(f"{ru.STATE_DIR}/{gone}")
    assert ru.start(media, "two.mkv", len(second), sha(second))["status"] == "uploading"


def test_a_deduplicated_upload_needs_no_room(media, clips):
    first = clips[0]
    media.upload_guard = UploadGuard(StorageQuota(len(first) + 3000))
    upload(media, "one.mkv", first)
    media.upload_guard = UploadGuard(StorageQuota(1))  # now over the limit, but the same file stores nothing
    again = ru.start(media, "one-again.mkv", len(first), sha(first))
    assert again["deduplicated"] is True and again["status"] == "complete"


def test_part_urls_and_the_join_ask_again_when_the_limit_has_dropped(media, clips):
    first = clips[0]
    media.upload_guard = UploadGuard(StorageQuota(10 * len(first)))
    state = ru.start(media, "one.mkv", len(first), sha(first))
    media.upload_guard.quota.limit_bytes = 100  # an operator lowered the quota while the upload was open
    assert refusal(ru.part_urls, media, state["upload_id"], [1]).error_code == "quota.storage_exceeded"
    media.upload_guard.quota.limit_bytes = 10 * len(first)
    put_parts(media, state, first)
    media.upload_guard.quota.limit_bytes = 100
    assert refusal(ru.complete, media, state["upload_id"]).error_code == "quota.storage_exceeded"
    media.upload_guard.quota.limit_bytes = 10 * len(first)
    assert ru.complete(media, state["upload_id"])["status"] == "complete"  # the parts were kept


def test_a_blocked_hash_cannot_be_uploaded_and_a_lying_client_gains_nothing(media, clips):
    first, second, _ = clips
    blocklist = InMemoryBlocklist()
    media.upload_guard = UploadGuard(blocklist=blocklist)
    blocklist.block(BlockedHash(sha(first), "ops", 1.0, "takedown"))
    assert refusal(ru.start, media, "one.mkv", len(first), sha(first)).error_code == "upload.blocked"
    # announce the hash of an allowed file, send the blocked one: the stored bytes are hashed and refused at the join
    blocklist.block(BlockedHash(sha(second), "ops", 1.0))
    liar = ru.start(media, "liar.mkv", len(first), "0" * 64)
    put_parts(media, liar, first)
    assert refusal(ru.complete, media, liar["upload_id"]).error_code == "upload.checksum_mismatch"
    # a takedown that lands while an upload is open: the join refuses the file and deletes it
    third = clips[2]
    state = ru.start(media, "late.mkv", len(third), sha(third))
    put_parts(media, state, third)
    blocklist.block(BlockedHash(sha(third), "ops", 2.0))
    assert refusal(ru.complete, media, state["upload_id"]).error_code == "upload.blocked"
    assert not media.exists("late.mkv")
