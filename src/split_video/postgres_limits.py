"""Postgres implementations of the rate limiter and the usage store (hosted mode; `limits.py`, `usage.py`).

State lives in the database so every API replica shares it: one bucket row per key, account or address, and one usage row
per key and UTC day. Each bucket hit is one short transaction that locks its row, so concurrent requests of the same key
cannot both spend the last token.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from split_video.limits import Decision, refill_and_take
from split_video.usage import Counts, Delta

PRUNE_EVERY = 2000  # hits between sweeps of buckets idle for an hour (those are full again, so nothing is lost)


class PostgresRateLimiter:
    def __init__(self, pool: Any, clock: Callable[[], float] = time.time) -> None:
        self._pool = pool
        self._clock = clock
        self._hits = 0

    def hit(self, bucket: str, rpm: int, burst: int) -> Decision:
        now = self._clock()
        with self._pool.connection() as conn:
            conn.execute(
                "INSERT INTO sv_rate_buckets (bucket, tokens, updated_at) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                (bucket, float(burst), now),
            )
            tokens, updated = conn.execute(
                "SELECT tokens, updated_at FROM sv_rate_buckets WHERE bucket = %s FOR UPDATE", (bucket,)
            ).fetchone()
            tokens, decision = refill_and_take(tokens, now - updated, rpm, burst)
            conn.execute(
                "UPDATE sv_rate_buckets SET tokens = %s, updated_at = %s WHERE bucket = %s", (tokens, now, bucket)
            )
            self._hits += 1
            if self._hits % PRUNE_EVERY == 0:
                conn.execute("DELETE FROM sv_rate_buckets WHERE updated_at < %s", (now - 3600,))
        return decision


class PostgresUsageStore:
    def __init__(self, pool: Any, clock: Callable[[], float] = time.time) -> None:
        self._pool = pool
        self._clock = clock

    @staticmethod
    def _upsert(conn: Any, d: Delta) -> None:
        conn.execute(
            """
            INSERT INTO sv_key_usage (key_id, day, account_id, requests, bytes_uploaded, render_seconds)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (key_id, day) DO UPDATE SET
                requests = sv_key_usage.requests + EXCLUDED.requests,
                bytes_uploaded = sv_key_usage.bytes_uploaded + EXCLUDED.bytes_uploaded,
                render_seconds = sv_key_usage.render_seconds + EXCLUDED.render_seconds
            """,
            (d.key_id, d.day, d.account_id, d.counts.requests, d.counts.bytes_uploaded, d.counts.render_seconds),
        )

    def add(self, deltas: list[Delta]) -> None:
        if not deltas:
            return
        with self._pool.connection() as conn:
            for d in sorted(deltas, key=lambda d: (d.key_id, d.day)):  # a fixed order, so two flushes cannot deadlock
                self._upsert(conn, d)

    def add_once(self, event: str, delta: Delta) -> bool:
        with self._pool.connection() as conn:
            row = conn.execute(
                "INSERT INTO sv_usage_events (event, created_at) VALUES (%s, %s) ON CONFLICT DO NOTHING RETURNING event",
                (event, self._clock()),
            ).fetchone()
            if row is None:
                return False
            self._upsert(conn, delta)
            return True

    def remember_job(self, job_id: str, key_id: str, account_id: str) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                "INSERT INTO sv_job_keys (job_id, key_id, account_id, created_at) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT DO NOTHING",
                (job_id, key_id, account_id, self._clock()),
            )

    def take_job(self, job_id: str) -> tuple[str, str] | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                "DELETE FROM sv_job_keys WHERE job_id = %s RETURNING key_id, account_id", (job_id,)
            ).fetchone()
        return None if row is None else (row[0], row[1])

    def totals(self, account_id: str, since_day: str) -> dict[str, Counts]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT key_id, sum(requests), sum(bytes_uploaded), sum(render_seconds) FROM sv_key_usage "
                "WHERE account_id = %s AND day >= %s GROUP BY key_id",
                (account_id, since_day),
            ).fetchall()
        return {r[0]: Counts(int(r[1]), int(r[2]), float(r[3])) for r in rows}
