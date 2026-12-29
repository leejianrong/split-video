"""Streaming preview on a real object store (SPL-229): the proxy plays from a presigned GET with Range, a user's other
files stay out of reach, and the derived files (thumbnail strip, waveform) load from the store.

moto (or a real S3 in CI, `s3-real`) stands in for the bucket; the assembled app is the hosted one minus Postgres
(in-memory project store, real sessions and CSRF through the fake OIDC provider), as in `test_tenant_isolation_backends.py`.
moto does not check request signatures, so "the URL is scoped to its key" is asserted on the signed URL's shape here and
on a real server by `test_media_store_contract.py::test_a_presigned_url_covers_one_object_and_one_verb`.
"""

import hashlib
import subprocess
import time
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from conftest import HOSTED_ORIGIN, hosted_defaults
from fake_oidc import sign_in
from fastapi.testclient import TestClient

from split_video.editor.app import create_app
from split_video.s3_media_store import S3MediaStore, tenant_prefix
from split_video.store import InMemoryProjectStore
from split_video.store_provider import TenantStoreProvider

API = "/api/v1"


@pytest.fixture(scope="module")
def clip_bytes(tmp_path_factory):
    path = tmp_path_factory.mktemp("clip") / "gig.mp4"
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10:duration=6"]
    cmd += ["-f", "lavfi", "-i", "sine=frequency=440:duration=6", "-shortest", "-pix_fmt", "yuv420p", str(path)]
    try:
        subprocess.run(cmd, check=True, timeout=60, capture_output=True)
    except (FileNotFoundError, subprocess.CalledProcessError) as exc:
        pytest.skip(f"ffmpeg could not make a test clip: {exc}")
    return path.read_bytes()


@pytest.fixture
def world(tmp_path, s3_area, hosted, idp):
    client, bucket, base = s3_area("s3-moto")
    provider = TenantStoreProvider(
        lambda tenant: InMemoryProjectStore(),
        lambda tenant: S3MediaStore(client, bucket, tenant_prefix(base, tenant)),
    )
    app = create_app(tmp_path, hosted_defaults(), provider=provider, identity=hosted)

    def browser(who):
        http = TestClient(app, base_url=HOSTED_ORIGIN, follow_redirects=False)
        sign_in(http, idp, who)
        info = http.get(f"{API}/auth/session").json()
        http.headers.update({"X-CSRF-Token": info["csrf_token"]})
        http.account_id = info["account"]["id"]
        return http

    return browser("ann"), browser("bob"), base


def _wait(http, job_id, timeout=90.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = http.get(f"{API}/jobs/{job_id}").json()
        if job["state"] in ("done", "error", "cancelled"):
            return job
        time.sleep(0.1)
    raise AssertionError("job did not finish")


def _upload_and_register(http, data):
    start = http.post(
        f"{API}/uploads", json={"name": "gig.mp4", "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    ).json()
    parts = http.post(f"{API}/uploads/{start['upload_id']}/parts", json={"part_numbers": [1]}).json()["parts"]
    assert httpx.put(parts[0]["url"], content=data, headers=parts[0]["headers"], timeout=60).status_code == 200
    done = http.post(f"{API}/uploads/{start['upload_id']}/complete")
    assert done.status_code == 200, done.text
    asset = http.post(f"{API}/assets/register", json={"path": done.json()["media_id"]})
    assert asset.status_code == 200, asset.text
    return asset.json()["id"]


def test_the_proxy_plays_from_the_store_with_ranges_and_other_users_cannot_reach_it(world, clip_bytes):
    ann, bob, base = world
    asset_id = _upload_and_register(ann, clip_bytes)
    route = f"{API}/assets/{asset_id}/proxy/url"

    assert ann.get(route).status_code == 404  # no proxy yet, not a URL to nothing
    job = _wait(ann, ann.post(f"{API}/assets/{asset_id}/proxy").json()["job_id"])
    assert job["state"] == "done", job

    found = ann.get(route)
    assert found.status_code == 200, found.text
    playback = found.json()
    assert playback["direct"] is True and playback["expires_in"] == 900 and playback["content_type"] == "video/mp4"

    # The URL is for one key under Ann's own prefix, short-lived, and signs the response type.
    url = urlparse(playback["url"])
    query = parse_qs(url.query)
    assert f"/{base}{ann.account_id}/" in url.path and url.path.endswith(".proxy.mp4")
    assert query["X-Amz-Expires"] == ["900"] and query["response-content-type"] == ["video/mp4"]
    assert "Signature" in "".join(query) or "X-Amz-Signature" in query

    # Played the way a <video> does: no cookie, no API header, Range requests straight to the store.
    size = int(httpx.head(playback["url"], timeout=30).headers["content-length"])
    assert size > 1000
    head = httpx.get(playback["url"], headers={"Range": "bytes=0-4095"}, timeout=30)
    assert head.status_code == 206 and head.headers["content-type"] == "video/mp4"
    assert head.headers["content-range"] == f"bytes 0-4095/{size}"
    assert (
        head.content.find(b"moov") != -1
        and head.content.find(b"moov") < head.content.find(b"mdat")
        or (head.content.find(b"mdat") == -1)
    )  # faststart survives storage: the index is in the first bytes, so playback starts without a full download
    middle = httpx.get(playback["url"], headers={"Range": f"bytes={size // 2}-{size // 2 + 99}"}, timeout=30)
    assert middle.status_code == 206 and len(middle.content) == 100  # a seek is one ranged read
    assert httpx.get(playback["url"], headers={"Range": "bytes=-50"}, timeout=30).content == bytes(
        ann.get(f"{API}/assets/{asset_id}/proxy").content[-50:]
    )  # the API route serves the same bytes

    # Bob cannot get a URL for Ann's asset, nor the proxy through the API.
    assert bob.get(route).status_code == 404
    assert bob.get(f"{API}/assets/{asset_id}/proxy").status_code == 404
    other = _upload_and_register(bob, clip_bytes + b"\0")  # not the same file: no dedup between users anyway
    assert bob.get(f"{API}/assets/{other}/proxy/url").status_code == 404  # his own, but no proxy yet


def test_thumbnail_strip_and_waveform_load_from_the_store(world, clip_bytes):
    ann, bob, base = world
    asset_id = _upload_and_register(ann, clip_bytes)
    assert _wait(ann, ann.post(f"{API}/assets/{asset_id}/proxy").json()["job_id"])["state"] == "done"
    assert _wait(ann, ann.post(f"{API}/assets/{asset_id}/waveform").json()["job_id"])["state"] == "done"

    sprite = ann.get(f"{API}/assets/{asset_id}/thumbnails")
    assert (
        sprite.status_code == 200
        and sprite.headers["content-type"] == "image/jpeg"
        and sprite.content[:2] == b"\xff\xd8"
    )
    ranged = ann.get(f"{API}/assets/{asset_id}/thumbnails", headers={"Range": "bytes=0-9"})
    assert ranged.status_code == 206 and ranged.content == sprite.content[:10]
    info = ann.get(f"{API}/assets/{asset_id}/thumbnails/info").json()
    assert info["count"] >= 1 and info["source"] == "proxy"
    wave = ann.get(f"{API}/assets/{asset_id}/waveform")
    assert wave.status_code == 200 and wave.json()["peaks"] and wave.json()["duration"] > 5

    # Both are objects under Ann's prefix in the store, and Bob sees none of it.
    for suffix in ("/thumbnails", "/thumbnails/info", "/waveform", "/proxy"):
        assert bob.get(f"{API}/assets/{asset_id}{suffix}").status_code == 404, suffix
