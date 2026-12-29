"""Global capacity admission: refuse new uploads while the service's storage is nearly full (SPL-243).

The capacity model's rule is "refuse uploads above 85% disk": it protects Postgres and the object store, which share the
node, from a few big uploads filling it. Jobs are admitted by `limits.LimitedJobs` (no more than 20 queued overall,
503 `queue.full`, SPL-227); this module is the other half.

What "full" means differs by backend, so the measure is a small interface, `CapacityMetric.used_fraction()` (0 to 1):

- `LocalDiskMetric(path)`: the filesystem that holds `path` (an object store on the same node: Garage, MinIO, Ceph on a
  local disk), used / (used + available), the number `df` shows.
- `BucketBytesMetric(...)`: the bytes under the deployment's prefix of a bucket against a configured capacity, for a
  store that does not report its disk (a managed bucket with a budget). It lists the bucket, so the answer is cached for
  `ttl` seconds.

`UploadAdmission.check()` raises `CapacityFull` (503 `capacity.full` with `Retry-After`) at or above the threshold. It is
asked once per new upload (a deduplicated file stores nothing and never asks), after the per-user quota. Configuration is
environment only (`from_env`); with neither measure configured nothing is refused here.
"""

from __future__ import annotations

import shutil
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any, Protocol, runtime_checkable

from split_video.limits import LimitError

THRESHOLD_ENV = "SPLIT_VIDEO_ADMISSION_UPLOAD_THRESHOLD"  # percent, default 85; 0 turns the check off
DISK_PATH_ENV = "SPLIT_VIDEO_ADMISSION_DISK_PATH"
CAPACITY_BYTES_ENV = "SPLIT_VIDEO_ADMISSION_CAPACITY_BYTES"
DEFAULT_THRESHOLD_PERCENT = 85.0
RETRY_AFTER_SECONDS = 300.0  # disk does not free up in seconds; five minutes is a polite wait


class CapacityFull(LimitError):
    """The service is too full to take new uploads: 503, `Retry-After`, nothing the caller did."""

    def __init__(self, used_percent: float, threshold_percent: float) -> None:
        super().__init__(
            f"the service's storage is {used_percent:.1f}% full and takes no new uploads above {threshold_percent:g}%",
            "capacity.full",
            RETRY_AFTER_SECONDS,
            used_percent=round(used_percent, 1),
            threshold_percent=threshold_percent,
        )


@runtime_checkable
class CapacityMetric(Protocol):
    def used_fraction(self) -> float:
        """How full the storage is, from 0.0 to 1.0 (above 1.0 is possible for a budget that was exceeded)."""
        ...


class LocalDiskMetric:
    def __init__(self, path: str, disk_usage: Callable[[str], Any] = shutil.disk_usage) -> None:
        self._path = path
        self._disk_usage = disk_usage

    def used_fraction(self) -> float:
        usage = self._disk_usage(self._path)
        denominator = usage.used + usage.free
        return 0.0 if denominator <= 0 else usage.used / denominator


class BucketBytesMetric:
    """Bytes under `prefix` in `bucket` over `capacity_bytes`. `client` is a boto3 S3 client."""

    def __init__(
        self,
        client: Any,
        bucket: str,
        prefix: str,
        capacity_bytes: int,
        ttl: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if capacity_bytes <= 0:
            raise ValueError("the configured capacity must be a positive number of bytes")
        self._client, self._bucket, self._prefix = client, bucket, prefix.strip("/") + "/" if prefix.strip("/") else ""
        self._capacity, self._ttl, self._clock = capacity_bytes, ttl, clock
        self._lock = threading.Lock()
        self._cached: tuple[float, float] | None = None  # (when, fraction)

    def used_fraction(self) -> float:
        with self._lock:
            now = self._clock()
            if self._cached is not None and now - self._cached[0] < self._ttl:
                return self._cached[1]
            total = 0
            for page in self._client.get_paginator("list_objects_v2").paginate(
                Bucket=self._bucket, Prefix=self._prefix
            ):
                total += sum(int(obj["Size"]) for obj in page.get("Contents", []))
            self._cached = (now, total / self._capacity)
            return self._cached[1]


class UploadAdmission:
    def __init__(self, metric: CapacityMetric, threshold_percent: float = DEFAULT_THRESHOLD_PERCENT) -> None:
        if not 0 < threshold_percent <= 100:
            raise ValueError("the admission threshold is a percentage above 0 and at most 100")
        self.metric = metric
        self.threshold_percent = threshold_percent

    def check(self) -> None:
        used = 100 * self.metric.used_fraction()
        if used >= self.threshold_percent:
            raise CapacityFull(used, self.threshold_percent)

    @classmethod
    def from_env(
        cls, env: Mapping[str, str], client: Any = None, bucket: str = "", prefix: str = ""
    ) -> UploadAdmission | None:
        """The admission the environment asks for, or None: `SPLIT_VIDEO_ADMISSION_DISK_PATH` measures a local disk,
        `SPLIT_VIDEO_ADMISSION_CAPACITY_BYTES` the bucket against a budget (the disk wins if both are set);
        `SPLIT_VIDEO_ADMISSION_UPLOAD_THRESHOLD` is the percentage (default 85, 0 = off)."""
        raw = env.get(THRESHOLD_ENV, "").strip()
        try:
            threshold = float(raw) if raw else DEFAULT_THRESHOLD_PERCENT
        except ValueError:
            raise ValueError(f"{THRESHOLD_ENV} must be a percentage, got {raw!r}") from None
        if threshold == 0:
            return None
        path = env.get(DISK_PATH_ENV, "").strip()
        if path:
            return cls(LocalDiskMetric(path), threshold)
        capacity = env.get(CAPACITY_BYTES_ENV, "").strip()
        if capacity:
            try:
                size = int(capacity)
            except ValueError:
                raise ValueError(f"{CAPACITY_BYTES_ENV} must be a whole number of bytes, got {capacity!r}") from None
            return cls(BucketBytesMetric(client, bucket, prefix, size), threshold)
        return None
