"""The hosted API process: the editor app over Postgres, the object store and a real identity.

`create_hosted_app(env)` is the one place hosted mode is assembled (docs/hosted/identity.md). Each signed-in user gets
their own stores through a `TenantStoreProvider` (their account id is the tenant: their rows in Postgres, their prefix in the
bucket), jobs go to the durable queue that workers drain (`postgres_jobs.py`), and every request authenticates as a
user (session cookie or API key). Nothing here is reachable in local mode, which keeps `create_app`'s defaults.

Configuration is environment only: `SPLIT_VIDEO_DATABASE_URL`, `SPLIT_VIDEO_S3_*`, `SPLIT_VIDEO_OIDC_*`,
`SPLIT_VIDEO_SESSION_SECRET` and the sign-up settings. Run the schema migration first (`split-video db migrate`).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from fastapi import FastAPI

from split_video import postgres_store
from split_video.editor.app import create_app
from split_video.editor.identity_auth import HostedAuth
from split_video.editor.schemas import StateParams
from split_video.jobs import PREVIEW_RANGE, RENDER, render_concurrency_from_env
from split_video.mcp_hosted import mount_mcp
from split_video.oidc import OidcClient
from split_video.postgres_identity import PostgresIdentityStore
from split_video.postgres_jobs import PostgresJobQueue
from split_video.s3_media_store import S3Config, S3MediaStore, tenant_prefix
from split_video.store_provider import TenantStoreProvider

DEFAULTS = StateParams(silence_threshold=-35.0, min_silence_duration=2.0, min_song_length=30.0, padding=0.5)


def create_hosted_app(env: Mapping[str, str] | None = None, *, oidc: OidcClient | None = None) -> FastAPI:
    """The app for `env` (default: the process environment). `oidc` replaces the client built from `SPLIT_VIDEO_OIDC_*`."""
    env = dict(os.environ) if env is None else env
    pool = postgres_store.pool_from_env(dict(env))
    config = S3Config.from_env(env)
    client = config.client()
    provider = TenantStoreProvider(
        lambda tenant: postgres_store.PostgresProjectStore(pool, tenant),
        lambda tenant: S3MediaStore(client, config.bucket, tenant_prefix(config.prefix, tenant)),
    )
    jobs = PostgresJobQueue(pool, None, kind_limits={RENDER: render_concurrency_from_env(), PREVIEW_RANGE: 1})
    identity = HostedAuth.from_env(env, PostgresIdentityStore(pool), oidc)
    app = create_app(Path("."), DEFAULTS, provider=provider, jobs=jobs, identity=identity)
    mount_mcp(app, provider, jobs, identity.service)  # agents: MCP over streamable HTTP at /mcp, bearer API key
    return app
