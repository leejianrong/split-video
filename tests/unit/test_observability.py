"""Request ids, JSON logs and the metrics endpoint (SPL-232)."""

import json
import logging

from fastapi import FastAPI
from fastapi.testclient import TestClient
from prometheus_client import generate_latest

from split_video import observability as obs
from split_video.identity import Principal, acting_as
from split_video.jobs import InProcessJobQueue
from split_video.limits import Decision, rate_limited

TOKEN = "s3cret-metrics-token"


def make_client(env=None):
    app = FastAPI()

    @app.get("/things/{thing_id}")
    def thing(thing_id: str):
        return {"id": thing_id}

    app.add_middleware(obs.ObservabilityMiddleware, env={obs.METRICS_TOKEN_ENV: TOKEN} if env is None else env)
    return TestClient(app)


def scrape() -> str:
    return generate_latest(obs.REGISTRY).decode()


def test_requests_are_counted_by_route_template_with_a_request_id():
    client = make_client()
    res = client.get("/things/abc?X-Amz-Signature=deadbeef")
    assert len(res.headers["x-request-id"]) == 32
    client.get("/nope/1")
    text = scrape()
    assert 'route="/things/{thing_id}",status="200"' in text
    assert 'route="unmatched",status="404"' in text
    assert "abc" not in text and "deadbeef" not in text


def test_the_access_log_is_json_without_query_strings(caplog):
    handler = logging.StreamHandler()
    handler.setFormatter(obs.JsonFormatter())
    lines: list[str] = []
    handler.emit = lambda record: lines.append(handler.format(record))  # type: ignore[method-assign]
    logging.getLogger("split_video.access").addHandler(handler)
    try:
        with caplog.at_level(logging.INFO, logger="split_video.access"):
            make_client().get("/things/abc?X-Amz-Signature=deadbeef&token=t")
    finally:
        logging.getLogger("split_video.access").removeHandler(handler)
    entry = json.loads(lines[-1])
    assert entry["route"] == "/things/{thing_id}" and entry["status"] == 200 and len(entry["request_id"]) == 32
    assert "deadbeef" not in lines[-1]


def test_log_lines_carry_the_acting_principal_and_hide_secrets():
    record = logging.LogRecord(
        "x",
        logging.ERROR,
        __file__,
        1,
        "GET https://b/o?X-Amz-Signature=abc&x=1 Authorization: Bearer tok123",
        None,
        None,
    )
    with acting_as(Principal(id="acct1", kind="user")):
        entry = json.loads(obs.JsonFormatter().format(record))
    assert entry["principal"] == "acct1"
    assert "abc" not in entry["msg"] and "tok123" not in entry["msg"] and "x=1" in entry["msg"]


def test_metrics_need_the_bearer_and_are_off_without_a_token():
    client = make_client()
    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics", headers={"Authorization": "Bearer wrong"}).status_code == 401
    ok = client.get("/metrics", headers={"Authorization": f"Bearer {TOKEN}"})
    assert ok.status_code == 200 and "split_video_http_requests_total" in ok.text
    assert make_client({}).get("/metrics").status_code == 404


def test_finished_jobs_and_queue_depth_are_exposed():
    jobs = InProcessJobQueue(max_workers=1)
    unwatch = obs.watch_jobs(jobs)
    try:
        jobs.wait(jobs.submit("analysis", lambda ctx: 1), timeout=10)
        text = scrape()
    finally:
        unwatch()
        jobs.shutdown()
    assert 'split_video_jobs_total{kind="analysis",status="done"}' in text
    assert 'split_video_job_duration_seconds_count{kind="analysis",status="done"}' in text
    assert 'split_video_queue_jobs{kind="render",state="queued"} 0.0' in text


def test_rate_limit_rejections_are_counted_by_scope():
    rate_limited("account", Decision(False, 1.0, 60))
    assert 'split_video_rate_limit_rejections_total{scope="account"}' in scrape()


def test_bare_api_key_and_share_tokens_are_scrubbed():
    from split_video.observability import scrub

    assert scrub("bad key svk_abc123 and link svs_def456") == "bad key [redacted] and link [redacted]"
