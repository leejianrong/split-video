"""Rate limits, job admission and usage counting (SPL-227) with fake clocks and in-memory stores."""

import pytest

from split_video.identity import Principal, acting_as
from split_video.jobs import RENDER, InProcessJobQueue
from split_video.limits import Decision, Governor, InMemoryRateLimiter, LimitedJobs, LimitError, Limits, refill_and_take
from split_video.usage import Counts, InMemoryUsageStore, UsageMeter, day_of


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


def principal(user="u1", key="k1"):
    return Principal(id=user, kind="user", credential="key" if key else "session", key_id=key)


# --- configuration ---------------------------------------------------------------------------------------------------


def test_the_defaults_are_the_capacity_models():
    lim = Limits.from_env({})
    assert (lim.renders_running_per_user, lim.renders_queued_per_user, lim.queued_overall) == (1, 5, 20)
    assert lim.public_rpm < lim.key_rpm < lim.user_rpm  # sign-in routes are the tightest


def test_limits_are_configured_by_environment_and_zero_turns_one_off():
    lim = Limits.from_env({"SPLIT_VIDEO_LIMIT_KEY_RPM": "60", "SPLIT_VIDEO_LIMIT_QUEUED_OVERALL": "0"})
    assert lim.key_rpm == 60 and lim.queued_overall == 0 and lim.user_rpm == Limits().user_rpm


@pytest.mark.parametrize("bad", ["many", "-1", "1.5"])
def test_a_bad_limit_names_the_variable(bad):
    with pytest.raises(ValueError, match="SPLIT_VIDEO_LIMIT_USER_RPM"):
        Limits.from_env({"SPLIT_VIDEO_LIMIT_USER_RPM": bad})


# --- the token bucket ------------------------------------------------------------------------------------------------


def test_a_bucket_allows_its_burst_then_refills_at_the_rate():
    clock = Clock()
    limiter = InMemoryRateLimiter(clock)
    assert all(limiter.hit("k", 60, 3).allowed for _ in range(3))
    refused = limiter.hit("k", 60, 3)
    assert not refused.allowed and refused.limit == 60 and 0.9 < refused.retry_after <= 1.0  # one token a second
    clock.now += 1.0
    assert limiter.hit("k", 60, 3).allowed and not limiter.hit("k", 60, 3).allowed
    clock.now += 600
    assert sum(limiter.hit("k", 60, 3).allowed for _ in range(10)) == 3  # never more than the burst


def test_buckets_are_independent():
    limiter = InMemoryRateLimiter(Clock())
    assert limiter.hit("a", 60, 1).allowed and not limiter.hit("a", 60, 1).allowed
    assert limiter.hit("b", 60, 1).allowed


def test_the_bucket_step_is_pure():
    level, decision = refill_and_take(0.5, 0.0, 60, 5)
    assert level == 0.5 and decision == Decision(False, 30 / 60.0 * 1.0, 60)
    assert refill_and_take(0.0, 2.0, 30, 5)[0] == 0.0  # one token refilled, one taken


# --- the governor ----------------------------------------------------------------------------------------------------


def governor(**overrides):
    clock = Clock()
    meter = UsageMeter(InMemoryUsageStore(), clock)
    gov = Governor(Limits(**overrides), InMemoryRateLimiter(clock), meter)
    gov.clock = clock
    return gov


def test_a_key_is_limited_on_its_own_and_other_keys_of_the_account_carry_on():
    gov = governor(key_rpm=60, key_burst=2, user_rpm=6000, user_burst=1000)
    assert gov.admit(principal(key="k1")) is None and gov.admit(principal(key="k1")) is None
    refused = gov.admit(principal(key="k1"))
    assert isinstance(refused, LimitError) and refused.error_code == "rate.limited"
    assert refused.details["scope"] == "API key" and refused.details["retry_after"] >= 1
    assert gov.admit(principal(key="k2")) is None


def test_the_account_limit_covers_all_its_keys_and_the_browser():
    gov = governor(key_rpm=6000, key_burst=1000, user_rpm=60, user_burst=3)
    assert gov.admit(principal(key="k1")) is None
    assert gov.admit(principal(key="k2")) is None
    assert gov.admit(principal(key="")) is None  # a browser session: no key bucket, the account's
    assert gov.admit(principal(key="k3")).details["scope"] == "account"
    assert gov.admit(principal("someone-else", "k1")) is None


def test_requests_are_counted_per_key_but_refused_ones_are_not():
    gov = governor(key_rpm=60, key_burst=2)
    for _ in range(5):
        gov.admit(principal())
    assert gov.meter.totals("u1", day_of(gov.clock()))["k1"].requests == 2
    assert gov.meter.totals("u1", day_of(gov.clock())).get("k2") is None


def test_public_routes_have_their_own_tighter_per_address_bucket():
    gov = governor(public_rpm=60, public_burst=2)
    assert gov.admit_public("1.2.3.4") is None and gov.admit_public("1.2.3.4") is None
    assert gov.admit_public("1.2.3.4").details["scope"] == "address"
    assert gov.admit_public("5.6.7.8") is None
    assert governor(public_rpm=0).admit_public("x") is None


# --- admission to the job queue --------------------------------------------------------------------------------------


def hold():
    """A job that never gets to run: the queue has no free worker (every slot is taken by `blocker`)."""
    return lambda ctx: None


@pytest.fixture
def queue():
    import threading

    gate = threading.Event()
    started = threading.Event()

    def block(ctx):
        started.set()
        gate.wait(10)

    jobs = InProcessJobQueue(max_workers=1)
    blocker = jobs.submit("analysis", block)  # takes the only worker, so everything else waits
    assert started.wait(10)  # until it runs it still counts as queued
    yield jobs
    gate.set()
    jobs.wait(blocker, 10)
    jobs.shutdown()


def test_a_user_may_have_five_renders_waiting_and_the_sixth_is_refused(queue):
    jobs = LimitedJobs(queue, Limits(), UsageMeter(InMemoryUsageStore()))
    for _ in range(5):
        jobs.submit(RENDER, hold(), owner="u1")
    with pytest.raises(LimitError) as refused:
        jobs.submit(RENDER, hold(), owner="u1")
    assert refused.value.error_code == "queue.user_limit" and refused.value.details["limit"] == 5
    assert refused.value.status_for_code() == 429
    jobs.submit(RENDER, hold(), owner="u2")  # someone else's quota is their own
    jobs.submit("proxy", hold(), owner="u1")  # and only renders count against it


def test_the_service_refuses_new_work_above_twenty_queued(queue):
    jobs = LimitedJobs(queue, Limits(), UsageMeter(InMemoryUsageStore()))
    for n in range(20):
        jobs.submit("proxy", hold(), owner=f"user{n}")
    with pytest.raises(LimitError) as refused:
        jobs.submit("proxy", hold(), owner="user99")
    assert refused.value.error_code == "queue.full" and refused.value.status_for_code() == 503


def test_a_refused_render_of_a_batch_fails_alone_and_the_others_carry_on(queue):
    jobs = LimitedJobs(queue, Limits(renders_queued_per_user=2), UsageMeter(InMemoryUsageStore()))
    ids = [jobs.submit(RENDER, hold(), owner="u1", group="batch") for _ in range(3)]
    states = [queue.status(i).state for i in ids]
    assert states == ["queued", "queued", "error"]
    failed = queue.status(ids[2])
    assert failed.error_info["code"] == "queue.user_limit" and failed.group == "batch"


def test_limits_set_to_zero_admit_everything(queue):
    jobs = LimitedJobs(queue, Limits(renders_queued_per_user=0, queued_overall=0), UsageMeter(InMemoryUsageStore()))
    for _ in range(30):
        jobs.submit(RENDER, hold(), owner="u1")


def test_the_owner_defaults_to_the_acting_principal_and_its_key_is_remembered_for_the_renders(queue):
    store = InMemoryUsageStore()
    jobs = LimitedJobs(queue, Limits(), UsageMeter(store))
    with acting_as(principal("u7", "k7")):
        job_id = jobs.submit(RENDER, hold())
    assert queue.status(job_id).owner == "u7" and store.take_job(job_id) == ("k7", "u7")


# --- usage -----------------------------------------------------------------------------------------------------------


def test_the_meter_buffers_and_flushes_on_an_interval_and_on_demand():
    clock, store = Clock(), InMemoryUsageStore()
    meter = UsageMeter(store, clock, flush_seconds=10)
    meter.add("k1", "u1", requests=1)
    meter.add("k1", "u1", requests=1)
    assert store.totals("u1", "2000-01-01") == {}  # still buffered
    clock.now += 11
    meter.add("k1", "u1", requests=1)  # the interval has passed: written
    assert store.totals("u1", "2000-01-01")["k1"].requests == 3
    meter.add("k1", "u1", bytes_uploaded=5)
    assert meter.totals("u1", "2000-01-01")["k1"] == Counts(3, 5, 0.0)  # asking flushes


def test_an_upload_is_counted_once_and_a_render_when_its_job_finishes():
    meter = UsageMeter(InMemoryUsageStore())
    meter.upload_completed("tok", "k1", "u1", 1000)
    meter.upload_completed("tok", "k1", "u1", 1000)
    meter.remember_job("j1", "k1", "u1")
    meter.job_finished("j1", 90.0)
    meter.job_finished("j1", 90.0)  # settled once
    meter.job_finished("unknown", 5.0)
    assert meter.totals("u1", "2000-01-01") == {"k1": Counts(0, 1000, 90.0)}


def test_a_failed_flush_keeps_the_counts():
    class Down(InMemoryUsageStore):
        broken = True

        def add(self, deltas):
            if self.broken:
                raise OSError("database is down")
            super().add(deltas)

    store = Down()
    meter = UsageMeter(store)
    meter.add("k1", "u1", requests=2)
    with pytest.raises(OSError):
        meter.flush()
    store.broken = False
    assert meter.totals("u1", "2000-01-01")["k1"].requests == 2
