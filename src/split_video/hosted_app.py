"""The hosted API process: the editor app over Postgres, the object store and a real identity.

`create_hosted_app(env)` is the one place hosted mode is assembled (docs/hosted/identity.md). Each signed-in user gets
their own stores through a `TenantStoreProvider` (their account id is the tenant: their rows in Postgres, their prefix in the
bucket), jobs go to the durable queue that workers drain (`postgres_jobs.py`), and every request authenticates as a
user (session cookie or API key). Nothing here is reachable in local mode, which keeps `create_app`'s defaults.

Configuration is environment only: `SPLIT_VIDEO_DATABASE_URL`, `SPLIT_VIDEO_S3_*`, `SPLIT_VIDEO_OIDC_*`,
`SPLIT_VIDEO_SESSION_SECRET`, `SPLIT_VIDEO_QUOTA_STORAGE_BYTES`, `SPLIT_VIDEO_ADMISSION_*` and the sign-up settings. Run the schema migration first (`split-video db migrate`).
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

from fastapi import FastAPI

from split_video import ffmpeg, postgres_store, resumable_upload
from split_video.admission import UploadAdmission
from split_video.content_scanner import scanner_from_env
from split_video.editor.app import create_app
from split_video.editor.identity_auth import HostedAuth
from split_video.editor.schemas import StateParams
from split_video.identity import acting_principal
from split_video.jobs import PREVIEW_RANGE, RENDER, render_concurrency_from_env
from split_video.limits import CLIENT_IP_HEADER_ENV, Governor, LimitedJobs, Limits, report_limit
from split_video.mcp_hosted import mount_mcp
from split_video.media_store import UploadedPart
from split_video.observability import UPLOAD_BYTES, ObservabilityMiddleware, watch_jobs
from split_video.oidc import OidcClient
from split_video.postgres_identity import PostgresIdentityStore
from split_video.postgres_invites import PostgresAuditLog, PostgresInviteStore
from split_video.postgres_jobs import PostgresJobQueue
from split_video.postgres_lifecycle import PostgresBlocklist
from split_video.postgres_limits import PostgresRateLimiter, PostgresUsageStore
from split_video.postgres_safety import PostgresQuarantine, PostgresReportStore
from split_video.postgres_shares import PostgresShareStore
from split_video.quota import StorageQuota
from split_video.reports import ReportService
from split_video.s3_media_store import S3Config, S3MediaStore, tenant_prefix
from split_video.shares import ShareService
from split_video.store_provider import TenantStoreProvider
from split_video.upload_guard import UploadGuard
from split_video.usage import UsageMeter, settle_renders

DEFAULTS = StateParams(silence_threshold=-35.0, min_silence_duration=2.0, min_song_length=30.0, padding=0.5)


def create_hosted_app(env: Mapping[str, str] | None = None, *, oidc: OidcClient | None = None) -> FastAPI:
    """The app for `env` (default: the process environment). `oidc` replaces the client built from `SPLIT_VIDEO_OIDC_*`."""
    env = dict(os.environ) if env is None else env
    ffmpeg.set_hardened()  # hosted: ffmpeg and ffprobe only ever open local files and pipes (SPL-238)
    pool = postgres_store.pool_from_env(dict(env))
    config = S3Config.from_env(env)
    client = config.client()
    limits = Limits.from_env(env)
    meter = UsageMeter(PostgresUsageStore(pool))
    quota = StorageQuota.from_env(env)
    admission = UploadAdmission.from_env(env, client, config.bucket, config.prefix)
    guard = UploadGuard(
        quota, PostgresBlocklist(pool), admission, scanner_from_env(env), PostgresQuarantine(pool)
    )  # the scanner is a no-op unless the operator set SPLIT_VIDEO_SCAN_COMMAND
    limiter = PostgresRateLimiter(pool)
    governor = Governor(limits, limiter, meter, env.get(CLIENT_IP_HEADER_ENV), quota)
    provider = TenantStoreProvider(
        lambda tenant: postgres_store.PostgresProjectStore(pool, tenant),
        lambda tenant: MeteredS3MediaStore(
            client, config.bucket, tenant_prefix(config.prefix, tenant), meter=meter, upload_guard=guard
        ),
    )
    queue = PostgresJobQueue(pool, None, kind_limits={RENDER: render_concurrency_from_env(), PREVIEW_RANGE: 1})
    jobs = LimitedJobs(queue, limits, meter)
    identity = HostedAuth.from_env(
        env, PostgresIdentityStore(pool), oidc, invites=PostgresInviteStore(pool), audit=PostgresAuditLog(pool)
    )
    identity.shares = ShareService(PostgresShareStore(pool), identity.service)
    reports = ReportService(PostgresReportStore(pool), resumable_upload.hash_of, report_limit(limiter, limits))
    app = create_app(
        Path("."), DEFAULTS, provider=provider, jobs=jobs, identity=identity, governor=governor, reports=reports
    )
    mount_mcp(
        app, provider, jobs, identity.service, governor=governor, reports=reports, shares=identity.shares
    )  # agents: MCP over HTTP at /mcp, bearer key
    app.add_middleware(ObservabilityMiddleware, env=env)  # added last, so outermost
    _count_renders_and_flush(app, queue, meter)
    return app


class MeteredS3MediaStore(S3MediaStore):
    """The caller's prefix of the bucket, counting the bytes of each resumable upload against the API key that sent it
    (once, when the parts are joined; see `usage.py`)."""

    def __init__(self, *args: Any, meter: UsageMeter, upload_guard: UploadGuard | None = None) -> None:
        super().__init__(*args)
        self._meter = meter
        self.upload_guard = upload_guard  # asked by `resumable_upload`: takedown blocklist, storage quota

    def multipart_complete(self, media_id: str, token: str, parts: list[UploadedPart]) -> None:
        super().multipart_complete(media_id, token, parts)
        who = acting_principal()
        UPLOAD_BYTES.inc(sum(p.size for p in parts))
        if who is not None and who.key_id:
            self._meter.upload_completed(token, who.key_id, who.id, sum(p.size for p in parts))


def _count_renders_and_flush(app: FastAPI, queue: PostgresJobQueue, meter: UsageMeter) -> None:
    """Settle finished renders' minutes while the app runs, and write the buffered counts when it stops."""
    inner = app.router.lifespan_context

    @contextlib.asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[Any]:
        stop = settle_renders(queue, meter)
        unwatch = watch_jobs(queue)
        try:
            async with inner(application) as state:
                yield state
        finally:
            unwatch()
            stop()
            meter.flush()

    app.router.lifespan_context = lifespan
