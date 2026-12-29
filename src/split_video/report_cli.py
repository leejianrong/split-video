"""`split-video abuse-report create`: file an abuse report for an account (SPL-233), the same JSON as `POST /api/v1/reports`.

Run on the server like `account export` (the connection strings come only from `SPLIT_VIDEO_DATABASE_URL` and
`SPLIT_VIDEO_S3_*`); `--account` is the account that is reporting. The operator's own side is `split-video admin report`.
"""

from __future__ import annotations

import json

import typer

from split_video import cli_errors, resumable_upload
from split_video.limits import LimitError
from split_video.reports import ReportError

report_app = typer.Typer(help="Hosted mode: report content for the operator to review.")


@report_app.command("create")
def create_cmd(
    account: str = typer.Option(..., "--account", help="The reporting account's id."),
    reason: str = typer.Option(..., "--reason", help="copyright, illegal, abuse or other."),
    sha256: str = typer.Option("", "--sha256", help="The content's SHA-256 (64 hex digits)."),
    media_id: str = typer.Option("", "--media-id", help="A file in that account's library (its hash is looked up)."),
    details: str = typer.Option("", "--details", help="What is wrong (at most 2000 characters)."),
) -> None:
    """File a report as `--account`. Rate limited like the HTTP route."""
    from split_video import postgres_store
    from split_video.limits import Limits, report_limit
    from split_video.postgres_identity import PostgresIdentityStore
    from split_video.postgres_limits import PostgresRateLimiter
    from split_video.postgres_safety import PostgresReportStore
    from split_video.reports import ReportService
    from split_video.s3_media_store import S3Config, S3MediaStore, tenant_prefix

    try:
        pool = postgres_store.pool_from_env()
        config = S3Config.from_env()
        limits = Limits.from_env()
    except (RuntimeError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from None
    with pool:
        if PostgresIdentityStore(pool).get_account(account) is None:
            raise cli_errors.fail(ValueError(f"no account {account!r}"), True)
        media = S3MediaStore(config.client(), config.bucket, tenant_prefix(config.prefix, account))
        service = ReportService(
            PostgresReportStore(pool), resumable_upload.hash_of, report_limit(PostgresRateLimiter(pool), limits)
        )
        try:
            result = service.create(
                account, media, reason=reason, details=details, sha256=sha256 or None, media_id=media_id or None
            )
        except (ReportError, LimitError) as exc:
            raise cli_errors.fail(exc, True) from None
    typer.echo(json.dumps(result, indent=2))


def register(app: typer.Typer) -> None:
    app.add_typer(report_app, name="abuse-report")
