"""The Postgres rate limiter and usage store (SPL-227): shared state, atomic buckets, once-only counting.

Needs SPLIT_VIDEO_TEST_DATABASE_URL (skipped without it; runs in the CI `hosted-contract` job).
"""

import os
import threading
import time
import uuid

import pytest

from split_video.limits import Governor, Limits
from split_video.postgres_limits import PostgresRateLimiter, PostgresUsageStore
from split_video.usage import Counts, Delta, UsageMeter, day_of, usage_report

TODAY = "2026-12-29"


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def limiter(pg_pool):
    clock = Clock()
    limiter = PostgresRateLimiter(pg_pool, clock)
    limiter.clock = clock
    limiter.prefix = f"t-{uuid.uuid4().hex}:"
    yield limiter
    with pg_pool.connection() as conn:
        conn.execute("DELETE FROM sv_rate_buckets WHERE bucket LIKE %s", (limiter.prefix + "%",))


def test_the_bucket_allows_its_burst_then_refills(limiter):
    name = limiter.prefix + "a"
    assert [limiter.hit(name, 60, 3).allowed for _ in range(4)] == [True, True, True, False]
    refused = limiter.hit(name, 60, 3)
    assert refused.limit == 60 and 0.9 < refused.retry_after <= 1.0
    limiter.clock.now += 2.0
    assert (
        limiter.hit(name, 60, 3).allowed and limiter.hit(name, 60, 3).allowed and not limiter.hit(name, 60, 3).allowed
    )
    assert limiter.hit(limiter.prefix + "b", 60, 3).allowed  # buckets are independent


def test_concurrent_requests_cannot_overspend_a_bucket(limiter):
    name, results = limiter.prefix + "race", []

    def hit():
        results.append(limiter.hit(name, 60, 5).allowed)

    threads = [threading.Thread(target=hit) for _ in range(20)]
    [t.start() for t in threads]
    [t.join(30) for t in threads]
    assert sum(results) == 5 and len(results) == 20  # the row lock makes read-modify-write atomic


def test_two_replicas_share_the_buckets(pg_pool, limiter):
    other = PostgresRateLimiter(pg_pool, limiter.clock)
    name = limiter.prefix + "shared"
    assert limiter.hit(name, 60, 1).allowed and not other.hit(name, 60, 1).allowed


@pytest.fixture
def account(identity_store, pg_pool):
    """A real account with two keys, so usage rows have something to reference."""
    from split_video.accounts import IdentityClaims, OpenSignup
    from split_video.identity_service import IdentityService

    store, issuer = identity_store
    if not hasattr(store, "_pool"):
        pytest.skip("the usage tables are Postgres only")
    service = IdentityService(store, OpenSignup())
    who = service.sign_in(IdentityClaims(issuer, "s1", "ann@example.test", True, "Ann"))
    k1, _ = service.create_key(who, "agent one", ["read", "write"])
    k2, _ = service.create_key(who, "agent two", ["read"])
    return service, who, k1, k2


def test_usage_is_summed_per_key_across_days_and_flushes(pg_pool, account):
    service, who, k1, k2 = account
    store = PostgresUsageStore(pg_pool)
    store.add([Delta(k1.id, who.id, "2026-12-27", Counts(5, 100, 1.5)), Delta(k1.id, who.id, TODAY, Counts(2, 0, 0.5))])
    store.add([Delta(k1.id, who.id, TODAY, Counts(1, 10, 0.0)), Delta(k2.id, who.id, TODAY, Counts(7))])
    assert store.totals(who.id, "2026-12-27") == {k1.id: Counts(8, 110, 2.0), k2.id: Counts(7)}
    assert store.totals(who.id, TODAY) == {k1.id: Counts(3, 10, 0.5), k2.id: Counts(7)}
    assert store.totals("someone-else", "2026-01-01") == {}


def test_an_event_counts_once_and_a_job_is_settled_once(pg_pool, account):
    service, who, k1, _ = account
    store = PostgresUsageStore(pg_pool)
    delta = Delta(k1.id, who.id, TODAY, Counts(bytes_uploaded=500))
    assert store.add_once("upload:t1", delta) and not store.add_once("upload:t1", delta)
    assert store.totals(who.id, TODAY)[k1.id].bytes_uploaded == 500
    job = f"job-{uuid.uuid4().hex}"
    store.remember_job(job, k1.id, who.id)
    assert store.take_job(job) == (k1.id, who.id) and store.take_job(job) is None
    with pg_pool.connection() as conn:
        conn.execute("DELETE FROM sv_usage_events WHERE event = 'upload:t1'")


def test_the_report_names_the_keys_and_matches_what_was_counted(pg_pool, account):
    service, who, k1, k2 = account
    meter = UsageMeter(PostgresUsageStore(pg_pool))
    gov = Governor(Limits(), PostgresRateLimiter(pg_pool), meter)
    from split_video.identity_service import principal_of

    caller = principal_of(who, credential="key", scopes=frozenset({"read"}), key_id=k1.id)
    assert gov.admit(caller) is None and gov.admit(caller) is None
    meter.upload_completed("tok-report", k1.id, who.id, 2048)
    meter.remember_job("j-report", k1.id, who.id)
    meter.job_finished("j-report", 120.0)
    report = usage_report(service, meter, who.id, days=1)
    by_key = {k["key_id"]: k for k in report["keys"]}
    assert by_key[k1.id]["requests"] == 2 and by_key[k1.id]["bytes_uploaded"] == 2048
    assert by_key[k1.id]["render_minutes"] == 2.0 and by_key[k1.id]["name"] == "agent one"
    assert by_key[k2.id]["requests"] == 0 and report["totals"]["requests"] == 2
    assert report["since"] == day_of(time.time())
    only = usage_report(service, meter, who.id, days=7, key_id=k2.id)
    assert [k["key_id"] for k in only["keys"]] == [k2.id]
    with pytest.raises(Exception, match="unknown key"):
        usage_report(service, meter, who.id, key_id="nope")
    with pg_pool.connection() as conn:
        conn.execute("DELETE FROM sv_usage_events WHERE event = 'upload:tok-report'")


def test_keys_usage_cli_prints_the_report_json(pg_pool, account, monkeypatch):
    import json

    from typer.testing import CliRunner

    from split_video.cli import app

    service, who, k1, k2 = account
    PostgresUsageStore(pg_pool).add([Delta(k1.id, who.id, day_of(time.time()), Counts(4, 99, 30.0))])
    monkeypatch.setenv("SPLIT_VIDEO_DATABASE_URL", os.environ["SPLIT_VIDEO_TEST_DATABASE_URL"])
    run = CliRunner().invoke(app, ["keys", "usage", "--account", who.id, "--days", "1"])
    assert run.exit_code == 0, run.output
    report = json.loads(run.output)
    by_key = {k["key_id"]: k for k in report["keys"]}
    assert by_key[k1.id]["requests"] == 4 and by_key[k1.id]["render_minutes"] == 0.5 and by_key[k2.id]["requests"] == 0
    assert report == usage_report(service, UsageMeter(PostgresUsageStore(pg_pool)), who.id, days=1)  # same JSON
    one = CliRunner().invoke(app, ["keys", "usage", "--account", who.id, "--key", k2.id])
    assert [k["key_id"] for k in json.loads(one.output)["keys"]] == [k2.id]
    assert CliRunner().invoke(app, ["keys", "usage", "--account", "nobody"]).exit_code != 0
