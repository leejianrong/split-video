"""`split-video worker`: run jobs from the hosted job queue until stopped (docs/hosted/workers.md).

An operator command for hosted mode, not an agent capability, so it has no API or MCP twin. Everything comes from
the environment (`SPLIT_VIDEO_DATABASE_URL`, `SPLIT_VIDEO_S3_*`); no secret is ever an argument or printed.
"""

from __future__ import annotations

import logging
import os
import signal
import socket
import threading
import uuid
from dataclasses import replace

import typer

from split_video.job_specs import WorkerEnv
from split_video.jobs import RENDER

KINDS_OPT = typer.Option(None, "--kind", help="Only run jobs of this kind (repeatable). Default: every kind.")
POOL_OPT = typer.Option(
    None,
    "--pool",
    help="Serve a worker pool: transcription, analysis or render (repeatable; adds its kinds to --kind).",
)
DEVICE_OPT = typer.Option(
    None,
    "--device",
    envvar="SPLIT_VIDEO_TRANSCRIPTION_DEVICE",
    help="Where transcription runs: cpu (default) or cuda. Only passed to faster-whisper; needs a GPU build.",
)
CONCURRENCY_OPT = typer.Option(1, "--concurrency", min=1, max=8, help="Jobs this worker runs at once.")
LIMIT_OPT = typer.Option(
    None, "--kind-limit", help="Cap a kind across all workers, as KIND=N (repeatable), e.g. render=2."
)
CPUS_OPT = typer.Option(
    None,
    "--cpus",
    min=1,
    envvar="SPLIT_VIDEO_WORKER_CPUS",
    help="Use only this many CPUs (ffmpeg and x264 size their thread pools from the CPUs they can run on).",
)
USER_LIMIT_OPT = typer.Option(
    None,
    "--user-kind-limit",
    help="Cap a kind per user, as KIND=N (repeatable). Default: render=SPLIT_VIDEO_LIMIT_RENDERS_RUNNING_PER_USER (1).",
)
TIMEOUT_OPT = typer.Option(
    None, "--kind-timeout", help="Hard time limit of a kind in seconds, as KIND=SECONDS (repeatable)."
)


def _pairs(items: list[str] | None, option: str, cast: type) -> dict:
    out = {}
    for item in items or []:
        key, sep, value = item.partition("=")
        try:
            if not sep or not key:
                raise ValueError
            out[key] = cast(value)
        except ValueError:
            raise typer.BadParameter(f"{option} must look like KIND=NUMBER, got {item!r}") from None
    return out


def _user_limits(items: list[str] | None) -> dict[str, int]:
    """The per-user caps: the capacity model's one running render per user unless `--user-kind-limit` says otherwise."""
    from split_video.limits import Limits

    try:
        limits = Limits.from_env()
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from None
    base = {RENDER: limits.renders_running_per_user} if limits.renders_running_per_user else {}
    return {**base, **_pairs(items, "--user-kind-limit", int)}


def limit_cpus(count: int) -> int:
    """Pin this process, and so the ffmpeg children it starts, to `count` of the CPUs it may use (Linux). Without it
    ffmpeg sees every core of the node whatever the container's CPU quota says and starts that many threads. Returns
    how many CPUs are in use; platforms without `sched_setaffinity` are left alone."""
    if not hasattr(os, "sched_setaffinity"):
        return count
    allowed = sorted(os.sched_getaffinity(0))
    os.sched_setaffinity(0, allowed[:count])
    return min(count, len(allowed))


def env_factory(pool: object):
    """`tenant -> WorkerEnv`: that tenant's Postgres projects and its own prefix of the object store."""
    from split_video import postgres_store
    from split_video.postgres_jobs import PostgresJobQueue
    from split_video.s3_media_store import S3Config, S3MediaStore, tenant_prefix

    config = S3Config.from_env()
    client = config.client()

    def env_for(tenant: str) -> WorkerEnv:
        prefix = tenant_prefix(config.prefix, tenant)
        return WorkerEnv(
            tenant=tenant,
            media=S3MediaStore(client, config.bucket, prefix),
            store=postgres_store.PostgresProjectStore(pool, tenant),
            jobs=PostgresJobQueue(pool, tenant),
        )

    return env_for


def _kinds(kinds: list[str] | None, pools: list[str] | None) -> tuple[str, ...] | None:
    """`--kind` plus the kinds of each `--pool`; None (every kind) when neither is given."""
    from split_video.queue_depth import WORKER_POOLS

    chosen = list(kinds or [])
    for pool in pools or []:
        if pool not in WORKER_POOLS:
            raise typer.BadParameter(f"--pool must be one of {', '.join(WORKER_POOLS)}, got {pool!r}")
        chosen += WORKER_POOLS[pool]
    return tuple(dict.fromkeys(chosen)) or None


def worker_cmd(
    kinds: list[str] | None = KINDS_OPT,
    pool: list[str] | None = POOL_OPT,
    device: str | None = DEVICE_OPT,
    concurrency: int = CONCURRENCY_OPT,
    kind_limit: list[str] | None = LIMIT_OPT,
    kind_timeout: list[str] | None = TIMEOUT_OPT,
    user_kind_limit: list[str] | None = USER_LIMIT_OPT,
    cpus: int | None = CPUS_OPT,
) -> None:
    """Claim jobs from the Postgres queue and run them until SIGTERM or Ctrl-C, then hand unfinished ones back."""
    from split_video import ffmpeg, job_work, postgres_store, transcription_worker  # noqa: F401  (job_work registers the handlers)
    from split_video.job_worker import DEFAULT_TIMEOUTS, JobWorker, WorkerConfig
    from split_video.postgres_jobs import JobClaims
    from split_video.queue_depth import DEFAULT_KIND_LIMITS

    ffmpeg.set_hardened()  # hosted: ffmpeg and ffprobe only ever open local files and pipes (SPL-238)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        settings = transcription_worker.Settings.from_env()
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from None
    if device is not None:
        if device not in transcription_worker.DEVICES:
            raise typer.BadParameter(f"--device must be cpu or cuda, got {device!r}")
        settings = replace(settings, device=device)
    transcription_worker.configure(settings)
    config = WorkerConfig(
        kinds=_kinds(kinds, pool),
        concurrency=concurrency,
        kind_limits={**DEFAULT_KIND_LIMITS, **_pairs(kind_limit, "--kind-limit", int)},
        tenant_kind_limits=_user_limits(user_kind_limit),
        timeouts={**DEFAULT_TIMEOUTS, **_pairs(kind_timeout, "--kind-timeout", float)},
    )
    if cpus is not None:
        limit_cpus(cpus)
    try:
        pool = postgres_store.pool_from_env()
        env_for = env_factory(pool)
    except RuntimeError as exc:
        raise typer.BadParameter(str(exc)) from None
    worker_id = f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    typer.echo(f"worker {worker_id} started (kinds: {', '.join(config.kinds) if config.kinds else 'all'})")
    with pool:
        JobWorker(JobClaims(pool, worker_id, lease_seconds=config.lease_seconds), env_for, config).run(stop)
    typer.echo("worker stopped")


def queue_depth_cmd() -> None:
    """Print the queue depth per job kind as JSON (what an autoscaler polls; `GET /api/v1/queue` is the same JSON)."""
    import json

    from split_video import postgres_store, queue_depth
    from split_video.limits import Limits
    from split_video.postgres_jobs import PostgresJobQueue

    try:
        limits = Limits.from_env()
        pool = postgres_store.pool_from_env()
    except (RuntimeError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from None
    with pool:
        typer.echo(json.dumps(queue_depth.report(PostgresJobQueue(pool, None), limits.queue_limits()), indent=2))


def register(app: typer.Typer) -> None:
    app.command("worker")(worker_cmd)
    app.command("queue-depth")(queue_depth_cmd)
