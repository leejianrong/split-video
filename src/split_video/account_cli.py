"""`split-video account export`: an account's data in one JSON (SPL-215), the same manifest as `GET /api/v1/account/export`.

Run on the server (like `split-video keys usage` and `admin`): the connection strings come only from
`SPLIT_VIDEO_DATABASE_URL` and `SPLIT_VIDEO_S3_*`. The JSON lists the projects in the sidecar format, unchanged, and a
presigned download link for every original and render; `jq` and `curl` do the rest.
"""

from __future__ import annotations

import json

import typer

from split_video import cli_errors, lifecycle

account_app = typer.Typer(help="Hosted mode: one account's data.")


@account_app.command("export")
def export_cmd(
    account: str = typer.Option(..., "--account", help="The account id."),
    expires_in: int = typer.Option(
        lifecycle.EXPORT_LINK_SECONDS,
        "--expires-in",
        min=1,
        max=lifecycle.EXPORT_LINK_SECONDS,
        help="Seconds the links work.",
    ),
) -> None:
    """Print the account's projects (sidecar format) and download links for its originals and renders, as JSON."""
    from split_video import postgres_store
    from split_video.postgres_identity import PostgresIdentityStore
    from split_video.s3_media_store import S3Config, S3MediaStore, tenant_prefix

    try:
        pool = postgres_store.pool_from_env()
        config = S3Config.from_env()
    except RuntimeError as exc:
        raise typer.BadParameter(str(exc)) from None
    with pool:
        if PostgresIdentityStore(pool).get_account(account) is None:
            raise cli_errors.fail(ValueError(f"no account {account!r}"), True)
        store = postgres_store.PostgresProjectStore(pool, account)
        media = S3MediaStore(config.client(), config.bucket, tenant_prefix(config.prefix, account))
        try:
            manifest = lifecycle.export_manifest(media, account, list(store.export_documents()), expires_in)
        except (ValueError, lifecycle.LifecycleError) as exc:
            raise cli_errors.fail(exc, True) from None
    typer.echo(json.dumps(manifest, indent=2))


def register(app: typer.Typer) -> None:
    app.add_typer(account_app, name="account")
