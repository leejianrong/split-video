"""`split-video trash`: delete with undo for an account (SPL-244), the same JSON as the `/api/v1/trash` routes.

Run on the server like `account export` (the connection strings come only from `SPLIT_VIDEO_DATABASE_URL` and
`SPLIT_VIDEO_S3_*`); `--account` is the account whose projects and assets these are. Hosted workspaces only. `delete-*`
moves to the trash for 7 days, `restore` brings an item back, `purge` empties one now; `admin sweep` removes what is older.
"""

from __future__ import annotations

import json
from typing import Any

import typer

from split_video import cli_errors, trash
from split_video.media_import import ImportError_
from split_video.media_store import MediaError
from split_video.timeline import ProjectNotFoundError, TimelineError

trash_app = typer.Typer(help="Hosted mode: delete with undo (7 days). Run on the server.")
ACCOUNT = typer.Option(..., "--account", help="The account id.")


def _run(account: str, step: Any, *args: Any, uses_media: bool = True) -> None:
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
            result = step(store, media, *args) if uses_media else step(store, *args)
        except (ImportError_, ProjectNotFoundError, TimelineError, MediaError) as exc:
            raise cli_errors.fail(exc, True) from None
    typer.echo(json.dumps(result, indent=2))


@trash_app.command("list")
def list_cmd(account: str = ACCOUNT) -> None:
    """What the account deleted in the last 7 days."""
    _run(account, trash.list_trash, uses_media=False)


@trash_app.command("delete-project")
def delete_project_cmd(name: str = typer.Argument(..., help="The project's name."), account: str = ACCOUNT) -> None:
    """Move a project to the trash."""
    _run(account, trash.delete_project, name, uses_media=False)


@trash_app.command("delete-asset")
def delete_asset_cmd(asset_id: str = typer.Argument(..., help="An asset id."), account: str = ACCOUNT) -> None:
    """Move an asset's file to the trash and drop it from the library."""
    _run(account, trash.delete_asset, asset_id)


@trash_app.command("restore")
def restore_cmd(item_id: str = typer.Argument(..., help="An id from `trash list`."), account: str = ACCOUNT) -> None:
    """Bring a deleted project or asset back."""
    _run(account, trash.restore, item_id)


@trash_app.command("purge")
def purge_cmd(item_id: str = typer.Argument(..., help="An id from `trash list`."), account: str = ACCOUNT) -> None:
    """Delete an item for good now (frees its storage). Cannot be undone."""
    _run(account, trash.purge, item_id)


def register(app: typer.Typer) -> None:
    app.add_typer(trash_app, name="trash")
