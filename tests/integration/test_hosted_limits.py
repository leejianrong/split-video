"""Rate limits, job admission and per-key usage on the hosted app (SPL-227), over HTTP and MCP.

Fake clock and in-memory limiter/usage stores; the Postgres-backed versions are in `tests/unit/test_postgres_limits.py`
and the assembled app in `test_hosted_mcp_backends.py`.
"""

import threading

import pytest
from conftest import HOSTED_ORIGIN
from fastapi.testclient import TestClient
from mcp_http import McpWorld, call

from split_video.jobs import InProcessJobQueue
from split_video.limits import Governor, InMemoryRateLimiter, LimitedJobs, Limits
from split_video.quota import StorageQuota
from split_video.usage import InMemoryUsageStore, UsageMeter

pytestmark = pytest.mark.anyio
API = "/api/v1"


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


def build(tmp_path, hosted, idp, queue=None, quota=None, **limits):
    clock = Clock()
    meter = UsageMeter(InMemoryUsageStore(), clock)
    limits = Limits(**{"key_rpm": 6000, "key_burst": 1000, "user_rpm": 6000, "user_burst": 1000, **limits})
    governor = Governor(limits, InMemoryRateLimiter(clock), meter, quota=quota)
    jobs = LimitedJobs(queue or InProcessJobQueue(), limits, meter)
    world = McpWorld(tmp_path, hosted, idp, governor=governor, jobs=jobs)
    world.clock, world.governor = clock, governor
    return world


def bearer(secret):
    return {"Authorization": f"Bearer {secret}"}


def test_a_key_over_its_limit_gets_429_with_retry_after_and_a_code(tmp_path, hosted, idp):
    world = build(tmp_path, hosted, idp, key_rpm=60, key_burst=3)
    one, two = world.key("ann", name="one"), world.key("ann", name="two")
    http = TestClient(world.app, base_url=HOSTED_ORIGIN)  # no cookie: only the keys speak
    assert [http.get(f"{API}/whoami", headers=bearer(one)).status_code for _ in range(3)] == [200, 200, 200]
    refused = http.get(f"{API}/whoami", headers=bearer(one))
    assert refused.status_code == 429 and int(refused.headers["retry-after"]) >= 1
    body = refused.json()
    assert body["code"] == "rate.limited" and body["details"]["scope"] == "API key" and body["fix"]
    assert http.get(f"{API}/whoami", headers=bearer(two)).status_code == 200  # another key, another bucket
    world.clock.now += 61  # a minute later it works again
    assert http.get(f"{API}/whoami", headers=bearer(one)).status_code == 200


def test_the_account_limit_applies_across_its_keys_and_its_browser(tmp_path, hosted, idp):
    world = build(tmp_path, hosted, idp, user_rpm=60, user_burst=6)
    one, two = world.key("ann", name="one"), world.key("ann", name="two")  # minting went through the browser's bucket
    http = TestClient(world.app, base_url=HOSTED_ORIGIN)
    codes = [http.get(f"{API}/whoami", headers=bearer(k)).status_code for k in (one, two) * 4]
    assert 429 in codes and codes.index(429) <= 5
    assert http.get(f"{API}/whoami", headers=bearer(one)).status_code == 429
    other = world.browser("bob")  # a different account has its own bucket
    assert other.get(f"{API}/whoami").status_code == 200


def test_the_credential_free_routes_are_limited_per_address_and_tighter(tmp_path, hosted, idp):
    world = build(tmp_path, hosted, idp, public_rpm=60, public_burst=4)
    signed_in = world.browser("ann")  # signing in used two of the address's four public requests
    http = TestClient(world.app, base_url=HOSTED_ORIGIN)

    def start():
        return http.post(f"{API}/auth/device/code", data={"scope": "read", "client_name": "cli"})

    assert [start().status_code for _ in range(2)] == [200, 200]
    refused = start()
    assert refused.status_code == 429 and refused.json()["code"] == "rate.limited"
    assert refused.json()["details"]["scope"] == "address" and "retry-after" in refused.headers
    assert http.post(f"{API}/auth/device/token", data={}).status_code == 429  # one bucket for all the public routes
    assert signed_in.get(f"{API}/whoami").status_code == 200  # signed-in traffic is not affected


def test_a_trusted_proxy_header_names_the_address(tmp_path, hosted, idp):
    world = build(tmp_path, hosted, idp, public_rpm=60, public_burst=1)
    world.governor.client_ip_header = "cf-connecting-ip"
    http = TestClient(world.app, base_url=HOSTED_ORIGIN)

    def start(ip):
        return http.post(
            f"{API}/auth/device/code", data={"scope": "read"}, headers={"CF-Connecting-IP": ip}
        ).status_code

    assert [start("1.1.1.1"), start("1.1.1.1"), start("2.2.2.2")] == [200, 429, 200]


async def test_mcp_requests_are_limited_and_counted_like_http(tmp_path, hosted, idp):
    world = build(tmp_path, hosted, idp, key_rpm=60, key_burst=6)
    key = world.key("ann")
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    headers = {**bearer(key), "Accept": "application/json, text/event-stream"}
    async with world.serving(), world.raw() as http:
        codes = [(await http.post(f"{HOSTED_ORIGIN}/mcp", json=body, headers=headers)).status_code for _ in range(9)]
        assert codes[:6] == [200] * 6 and codes[6:] == [429] * 3
        refused = await http.post(f"{HOSTED_ORIGIN}/mcp", json=body, headers=headers)
        assert int(refused.headers["retry-after"]) >= 1 and refused.json()["code"] == "rate.limited"
        world.clock.now += 120
        async with world.client(key) as agent:  # works again: initialize, then a tool call
            assert (await call(agent, "get_usage"))["keys"][0]["requests"] >= 6


async def test_usage_is_per_key_and_the_three_doors_give_the_same_shape(tmp_path, hosted, idp):
    world = build(tmp_path, hosted, idp)
    busy = world.key("ann", name="busy")
    world.key("ann", name="idle")  # minted, never used
    http = TestClient(world.app, base_url=HOSTED_ORIGIN)
    for _ in range(7):
        http.get(f"{API}/browse", headers=bearer(busy))
    over_http = http.get(f"{API}/usage", headers=bearer(busy)).json()
    async with world.serving(), world.client(busy) as agent:
        over_mcp = await call(agent, "get_usage", days=30)
        single = await call(agent, "get_usage", key_id=over_http["keys"][0]["key_id"])
    assert set(over_http) == set(over_mcp) == {"account", "days", "since", "keys", "totals", "storage"}
    assert [set(k) for k in over_http["keys"]] == [set(k) for k in over_mcp["keys"]]
    by_name = {k["name"]: k for k in over_mcp["keys"]}
    assert by_name["busy"]["requests"] >= 9 and by_name["idle"]["requests"] == 0  # 7 browses + usage + the mcp calls
    assert by_name["busy"]["scopes"] == ["read", "render", "write"] and not by_name["busy"]["revoked"]
    assert over_mcp["totals"]["requests"] == by_name["busy"]["requests"] + by_name["idle"]["requests"]
    assert [k["name"] for k in single["keys"]] == [over_http["keys"][0]["name"]]
    # the report is the caller's own: another account sees none of these keys
    bob = http.get(f"{API}/usage", headers=bearer(world.key("bob", name="bobs"))).json()
    assert [k["name"] for k in bob["keys"]] == ["bobs"]
    assert http.get(f"{API}/usage", params={"key_id": "nope"}, headers=bearer(busy)).status_code == 404
    assert http.get(f"{API}/usage", params={"days": 0}, headers=bearer(busy)).status_code == 422


async def test_usage_shows_stored_bytes_against_the_quota_on_http_and_mcp(tmp_path, hosted, idp):
    world = build(tmp_path, hosted, idp, quota=StorageQuota(10_000))
    key = world.key("ann")
    world.add_media("ann", "gig.mp4", size=2500)
    http = TestClient(world.app, base_url=HOSTED_ORIGIN)
    over_http = http.get(f"{API}/usage", headers=bearer(key)).json()["storage"]
    async with world.serving(), world.client(key) as agent:
        over_mcp = (await call(agent, "get_usage"))["storage"]
    expected = {
        "used_bytes": 2500,
        "uploading_bytes": 0,
        "limit_bytes": 10_000,
        "remaining_bytes": 7500,
        "percent": 25.0,
    }
    assert over_http == over_mcp == expected
    bob = http.get(f"{API}/usage", headers=bearer(world.key("bob"))).json()["storage"]
    assert bob["used_bytes"] == 0  # the caller's own store only


def held_queue():
    """A job queue whose only worker is busy, so everything submitted stays queued; `release()` cancels it all."""
    gate = threading.Event()
    inner = InProcessJobQueue(max_workers=1)
    blocker = inner.submit("analysis", lambda ctx: gate.wait(20))

    def release():
        for info in inner.list(state="queued"):
            inner.cancel(info.id)
        gate.set()
        inner.wait(blocker, 10)
        inner.shutdown()

    return inner, release


async def test_a_sixth_queued_render_is_refused_over_http_mcp_and_in_a_batch(tmp_path, hosted, idp):
    inner, release = held_queue()
    world = build(tmp_path, hosted, idp, queue=inner)
    world.add_media("ann", "gig.mp4")
    ann = world.browser("ann")
    try:
        assert ann.post(f"{API}/assets/register", json={"path": "gig.mp4"}).status_code in (200, 201)
        assert ann.post(f"{API}/compose/projects", json={"name": "reel"}).status_code in (200, 201)
        asset = ann.get(f"{API}/assets").json()["assets"][0]["id"]
        clip = ann.post(f"{API}/compose/projects/reel/clips", json={"asset": asset})
        assert clip.status_code in (200, 201), clip.text
        batch = ann.post(
            f"{API}/compose/render-queue",
            json={"renders": [{"project": "reel", "output": f"r{n}.mp4"} for n in range(7)]},
        )
        assert batch.status_code in (200, 201, 202), batch.text
        states = [j["state"] for j in batch.json()["jobs"]]
        assert (
            states.count("queued") == 5 and states.count("failed") == 2
        )  # the batch's first five wait; two fail alone
        assert batch.json()["jobs"][-1]["error"]["code"] == "queue.user_limit"
        single = ann.post(f"{API}/compose/projects/reel/render", json={"output": "again.mp4"})
        assert single.status_code == 429 and single.json()["code"] == "queue.user_limit"
        assert int(single.headers["retry-after"]) >= 1 and single.json()["details"]["limit"] == 5
        async with world.serving(), world.client(world.key("ann")) as agent:
            queued = await call(agent, "queue_renders", renders=[{"project": "reel", "output": "mcp.mp4"}])
            assert queued["jobs"][0]["state"] == "failed"  # a batch reports the refusal per render, like a bad preset
            assert queued["jobs"][0]["error"]["code"] == "queue.user_limit"
        bob = world.browser("bob")  # someone else's quota is their own
        assert bob.post(f"{API}/compose/projects", json={"name": "bobs"}).status_code in (200, 201)
    finally:
        release()
