"""Global capacity admission (SPL-243): the measures, the threshold and the refusal. Jobs above 20 queued overall are
SPL-227's `queue.full` (tests/integration/test_hosted_limits.py), not repeated here."""

import collections

import pytest

from split_video.admission import (
    CAPACITY_BYTES_ENV,
    DISK_PATH_ENV,
    THRESHOLD_ENV,
    BucketBytesMetric,
    CapacityFull,
    LocalDiskMetric,
    UploadAdmission,
)

Usage = collections.namedtuple("Usage", "total used free")


class Fixed:
    def __init__(self, fraction):
        self.fraction = fraction

    def used_fraction(self):
        return self.fraction


def test_uploads_are_refused_at_the_threshold_and_not_below():
    assert UploadAdmission(Fixed(0.849)).check() is None
    for fraction in (0.85, 0.9, 1.2):
        with pytest.raises(CapacityFull) as full:
            UploadAdmission(Fixed(fraction)).check()
        assert full.value.error_code == "capacity.full" and full.value.status_for_code() == 503
        assert full.value.retry_after_header == "300"
        assert full.value.details["threshold_percent"] == 85.0
    assert UploadAdmission(Fixed(0.5), threshold_percent=40).metric.used_fraction() == 0.5
    with pytest.raises(CapacityFull):
        UploadAdmission(Fixed(0.5), threshold_percent=40).check()
    with pytest.raises(ValueError):
        UploadAdmission(Fixed(0), threshold_percent=0)


def test_the_local_disk_measure_is_what_df_shows():
    metric = LocalDiskMetric("/data", disk_usage=lambda path: Usage(total=1000, used=850, free=100))
    assert metric.used_fraction() == pytest.approx(850 / 950)  # reserved blocks are neither used nor free
    assert LocalDiskMetric("/data", disk_usage=lambda p: Usage(0, 0, 0)).used_fraction() == 0.0
    assert 0.0 <= LocalDiskMetric("/").used_fraction() <= 1.0  # the real call works


@pytest.fixture(params=["s3-moto", "s3-real"])
def area(request, s3_area):
    return s3_area(request.param)


def test_a_bucket_is_measured_against_its_budget_and_the_answer_is_cached(area):
    client, bucket, prefix = area
    now = [0.0]
    metric = BucketBytesMetric(client, bucket, prefix, capacity_bytes=1000, ttl=60, clock=lambda: now[0])
    assert metric.used_fraction() == 0.0
    client.put_object(Bucket=bucket, Key=f"{prefix}ann/a.mp4", Body=b"x" * 600)
    assert metric.used_fraction() == 0.0  # cached: listing a bucket on every request would be slow
    now[0] += 61
    assert metric.used_fraction() == pytest.approx(0.6)
    client.put_object(Bucket=bucket, Key=f"{prefix}bob/b.mp4", Body=b"x" * 300)
    now[0] += 61
    assert metric.used_fraction() == pytest.approx(0.9)
    with pytest.raises(CapacityFull):
        UploadAdmission(metric).check()
    with pytest.raises(ValueError):
        BucketBytesMetric(client, bucket, prefix, 0)


def test_only_the_deployments_own_prefix_is_counted(area):
    client, bucket, prefix = area
    client.put_object(Bucket=bucket, Key=f"{prefix}ann/a.mp4", Body=b"x" * 100)
    client.put_object(Bucket=bucket, Key=f"{prefix.rstrip('/')}-other/z.mp4", Body=b"x" * 5000)
    assert BucketBytesMetric(client, bucket, prefix, 1000).used_fraction() == pytest.approx(0.1)


def test_the_environment_picks_the_measure_and_the_threshold(area):
    client, bucket, prefix = area
    assert UploadAdmission.from_env({}) is None  # nothing configured: nothing refused here
    disk = UploadAdmission.from_env({DISK_PATH_ENV: "/", THRESHOLD_ENV: "70"})
    assert isinstance(disk.metric, LocalDiskMetric) and disk.threshold_percent == 70
    budget = UploadAdmission.from_env({CAPACITY_BYTES_ENV: "5000"}, client, bucket, prefix)
    assert isinstance(budget.metric, BucketBytesMetric) and budget.threshold_percent == 85.0
    assert UploadAdmission.from_env({DISK_PATH_ENV: "/", THRESHOLD_ENV: "0"}) is None  # off
    both = UploadAdmission.from_env({DISK_PATH_ENV: "/", CAPACITY_BYTES_ENV: "5000"}, client, bucket, prefix)
    assert isinstance(both.metric, LocalDiskMetric)
    for env in ({THRESHOLD_ENV: "high"}, {CAPACITY_BYTES_ENV: "lots"}):
        with pytest.raises(ValueError):
            UploadAdmission.from_env(env, client, bucket, prefix)
