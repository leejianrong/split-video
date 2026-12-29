"""Abuse reports over HTTP and MCP (SPL-233): the same JSON, rate limited per account, private to the reporter."""

import pytest
from conftest import HOSTED_ORIGIN
from fastapi.testclient import TestClient
from mcp_http import McpWorld, call, call_error, error_of

from split_video.limits import InMemoryRateLimiter, Limits, report_limit
from split_video.reports import InMemoryReportStore, ReportService

API = "/api/v1"
HASH = "c" * 64


def service(burst=5):
    return ReportService(
        InMemoryReportStore(),
        lambda media, media_id: None,
        report_limit(InMemoryRateLimiter(), Limits(reports_burst=burst)),
    )


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def world(tmp_path, hosted, idp):
    return McpWorld(tmp_path, hosted, idp, reports=service())


def test_a_user_reports_and_sees_only_their_own(world):
    ann, bob = world.browser("ann"), world.browser("bob")
    made = ann.post(f"{API}/reports", json={"reason": "copyright", "sha256": HASH, "details": "stolen"})
    assert made.status_code == 201, made.text
    body = made.json()
    assert set(body) == {"id", "status", "reason", "details", "sha256", "media_id", "created_at"}
    assert body["status"] == "open" and body["sha256"] == HASH
    assert [r["id"] for r in ann.get(f"{API}/reports").json()["reports"]] == [body["id"]]
    assert bob.get(f"{API}/reports").json() == {"reports": []}


def test_bad_reports_and_the_rate_limit(world):
    ann = world.browser("ann")
    assert ann.post(f"{API}/reports", json={"reason": "spam", "sha256": HASH}).json()["code"] == "report.invalid"
    assert ann.post(f"{API}/reports", json={"reason": "abuse"}).status_code == 422
    for _ in range(3):
        assert ann.post(f"{API}/reports", json={"reason": "abuse", "details": "x"}).status_code == 201
    limited = ann.post(f"{API}/reports", json={"reason": "abuse", "details": "x"})
    assert limited.status_code == 429 and limited.json()["code"] == "rate.limited" and "Retry-After" in limited.headers
    assert world.browser("bob").post(f"{API}/reports", json={"reason": "abuse", "details": "x"}).status_code == 201


def test_keys_need_the_write_scope_and_nothing_works_without_credentials(world):
    ann = world.browser("ann")
    read = world.key("ann", ["read"], "ro")
    holder = TestClient(world.app, base_url=HOSTED_ORIGIN, follow_redirects=False)
    holder.headers.update({"Authorization": f"Bearer {read}"})
    assert holder.get(f"{API}/reports").status_code == 200
    assert holder.post(f"{API}/reports", json={"reason": "abuse", "details": "x"}).status_code == 403
    stranger = TestClient(world.app, base_url=HOSTED_ORIGIN, follow_redirects=False)
    assert stranger.post(f"{API}/reports", json={"reason": "abuse", "details": "x"}).status_code == 401
    assert ann.get(f"{API}/reports").status_code == 200


def test_a_server_without_reports_says_so(tmp_path, hosted, idp):
    bare = McpWorld(tmp_path, hosted, idp)
    response = bare.browser("ann").post(f"{API}/reports", json={"reason": "abuse", "details": "x"})
    assert response.status_code == 501 and response.json()["code"] == "auth.not_configured"


@pytest.mark.anyio
async def test_an_agent_reports_over_mcp_with_the_same_json(world):
    http = (
        world.browser("ann").post(f"{API}/reports", json={"reason": "illegal", "sha256": HASH, "details": "d"}).json()
    )
    key, read = world.key("ann"), world.key("ann", ["read"], "ro")
    async with world.serving():
        async with world.client(key) as client:
            said = await call(client, "report_content", reason="illegal", sha256=HASH, details="d")
            assert set(said) == set(http) and said["status"] == "open" and said["id"] != http["id"]
            refused = error_of(await call_error(client, "report_content", reason="nope", sha256=HASH))
            assert refused["code"] == "report.invalid"
        async with world.client(read) as client:
            assert "report_content" not in {t.name for t in (await client.list_tools()).tools}
