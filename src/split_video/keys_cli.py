"""`split-video keys usage`: what an account's API keys have used (requests, bytes uploaded, render minutes).

An operator command for hosted mode: it reads the same Postgres tables as `GET /api/v1/usage` and the MCP `get_usage`
tool and prints exactly their JSON (`usage.usage_report`). The connection string comes only from
`SPLIT_VIDEO_DATABASE_URL`. A signed-in person gets the same report from the API with their own key; the remote CLI
(SPL-225) will wrap that.
"""

from __future__ import annotations

import json
import os

import typer

from split_video import cli_errors, usage

keys_app = typer.Typer(help="Hosted mode: API key usage.")


def _storage(account: str) -> dict | None:
    """Stored bytes against the quota, when the object store is configured (`SPLIT_VIDEO_S3_*`), else None."""
    from split_video.quota import StorageQuota
    from split_video.s3_media_store import S3Config, S3MediaStore, tenant_prefix

    try:
        config = S3Config.from_env()
    except RuntimeError:
        return None
    media = S3MediaStore(config.client(), config.bucket, tenant_prefix(config.prefix, account))
    return StorageQuota.from_env(os.environ).report(media)


@keys_app.command("usage")
def usage_cmd(
    account: str = typer.Option(..., "--account", help="The account id (`GET /api/v1/whoami` shows yours)."),
    key: str = typer.Option("", "--key", help="Only this API key id."),
    days: int = typer.Option(usage.DEFAULT_DAYS, "--days", min=1, max=usage.MAX_DAYS, help="UTC days, today included."),
) -> None:
    """Print the account's usage per API key as JSON."""
    from split_video import postgres_store
    from split_video.identity_service import IdentityError, IdentityService
    from split_video.postgres_identity import PostgresIdentityStore
    from split_video.postgres_limits import PostgresUsageStore

    try:
        pool = postgres_store.pool_from_env()
    except RuntimeError as exc:
        raise typer.BadParameter(str(exc)) from None
    with pool:
        service = IdentityService(PostgresIdentityStore(pool))
        meter = usage.UsageMeter(PostgresUsageStore(pool))
        try:
            report = usage.usage_report(service, meter, account, days, key or None, storage=_storage(account))
        except (IdentityError, ValueError) as exc:
            raise cli_errors.fail(exc, True) from None
    typer.echo(json.dumps(report, indent=2))


def register(app: typer.Typer) -> None:
    app.add_typer(keys_app, name="keys")
