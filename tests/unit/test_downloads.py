"""Download links (SPL-226): file names, local stores refuse, object stores presign with the name signed in."""

import httpx
import pytest

from split_video import downloads
from split_video.jobs import JobInfo
from split_video.media_store import InMemoryMediaStore


def job(state="done", **result):
    return JobInfo(id="j1", kind="render", state=state, result=result or None)


@pytest.mark.parametrize(
    ("asked", "stored", "expected"),
    [
        (None, "reel-render.mp4", "reel-render.mp4"),
        ("My Cut.mp4", "x.mp4", "My Cut.mp4"),
        ("../../etc/passwd", "x.mp4", "passwd"),
        ('a"b\\c/d.mp4', "x.mp4", "d.mp4"),
        ("..", "x.mp4", "x.mp4"),
        ("\x00\n", "x.mp4", "x.mp4"),
        ("", "", "download"),
    ],
)
def test_the_saved_name_is_never_a_path_or_unsafe(asked, stored, expected):
    assert downloads.clean_filename(asked, stored) == expected


def test_the_disposition_has_an_ascii_fallback_and_the_exact_name():
    header = downloads.disposition("Café reel.mp4")
    assert (
        header.startswith('attachment; filename="Caf_ reel.mp4"') and "filename*=UTF-8''Caf%C3%A9%20reel.mp4" in header
    )
    assert "\n" not in downloads.disposition("a\nb.mp4") and "%0A" in downloads.disposition("a\nb.mp4")


def test_a_local_workspace_has_no_download_url_but_names_the_file():
    media = InMemoryMediaStore()
    media.add("out.mp4", b"x" * 10)
    with pytest.raises(downloads.DownloadError) as caught:
        downloads.link(media, "out.mp4")
    assert caught.value.error_code == "download.unsupported_backend" and caught.value.details["media_id"] == "out.mp4"


def test_a_missing_file_is_not_found():
    with pytest.raises(downloads.DownloadError) as caught:
        downloads.link(InMemoryMediaStore(), "nope.mp4")
    assert caught.value.error_code == "download.not_found"


def test_the_job_must_be_done_and_have_an_output_file():
    media = InMemoryMediaStore()
    media.add("out.mp4", b"x")
    assert downloads.media_id_of_job(media, job(output="out.mp4")) == "out.mp4"
    with pytest.raises(downloads.DownloadError) as caught:
        downloads.media_id_of_job(media, job("running"))
    assert caught.value.error_code == "download.not_ready" and caught.value.details["state"] == "running"
    for info in (job(output="gone.mp4"), job(), job(output=3)):
        with pytest.raises(downloads.DownloadError) as caught:
            downloads.media_id_of_job(media, info)
        assert caught.value.error_code == "download.not_found"


def test_an_object_store_link_is_presigned_with_the_name_and_expires(s3_area):
    from split_video.s3_media_store import S3MediaStore

    client, bucket, prefix = s3_area("s3-moto")
    store = S3MediaStore(client, bucket, prefix)
    store.write_bytes("out.mp4", b"0123456789")
    found = downloads.link(store, "out.mp4", "Highlights 2026.mp4", 120)
    assert found["size"] == 10 and found["content_type"] == "video/mp4" and found["expires_in"] == 120
    assert found["method"] == "GET" and found["filename"] == "Highlights 2026.mp4"
    got = httpx.get(found["url"], timeout=30)
    assert got.content == b"0123456789"
    assert "Highlights%202026.mp4" in got.headers["content-disposition"]
    with pytest.raises(ValueError):
        downloads.link(store, "out.mp4", expires_in=0)
