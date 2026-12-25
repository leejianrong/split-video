"""`split-video db`: set up the hosted Postgres schema and move projects between sidecar files and the database.

An operator command for hosted mode (docs/hosted/storage-backends.md), not an agent capability, so it has no API or
MCP twin. The connection string comes only from `SPLIT_VIDEO_DATABASE_URL`; it is never an argument and never printed.
Sidecar files stay the public format: `import` stores each file's JSON unchanged, `export` writes it back.
"""

from __future__ import annotations

import json
from pathlib import Path

import typer

from split_video import cli_errors
from split_video.local_store import LocalProjectStore
from split_video.timeline import TimelineError

db_app = typer.Typer(help="Hosted mode: the Postgres schema and moving projects to and from sidecar files.")

ROOT_ARG = typer.Argument(..., exists=True, file_okay=False, help="Workspace directory holding the sidecar files.")
TENANT_OPT = typer.Option("", "--tenant", help="Whose projects: the user or tenant id the store is scoped to.")
JSON_OPT = typer.Option(False, "--json", help="Print machine-readable JSON.")


def _pool():
    from split_video import postgres_store

    try:
        return postgres_store, postgres_store.pool_from_env()
    except RuntimeError as exc:
        raise typer.BadParameter(str(exc)) from None


def _report(as_json: bool, payload: dict, line: str) -> None:
    typer.echo(json.dumps(payload, indent=2) if as_json else line)


@db_app.command("migrate")
def migrate_cmd(as_json: bool = JSON_OPT) -> None:
    """Create or upgrade the schema (safe to repeat, and to run from several replicas at once)."""
    module, pool = _pool()
    with pool:
        version = module.migrate(pool)
    _report(as_json, {"schema_version": version}, f"schema is at version {version}")


@db_app.command("import")
def import_cmd(
    root: Path = ROOT_ARG,
    tenant: str = TENANT_OPT,
    overwrite: bool = typer.Option(False, "--overwrite", help="Replace projects that already exist in the database."),
    as_json: bool = JSON_OPT,
) -> None:
    """Copy every project under ROOT (with its undo log) into the database."""
    module, pool = _pool()
    with pool:
        module.migrate(pool)
        store = module.PostgresProjectStore(pool, tenant)
        try:
            count = store.import_documents(LocalProjectStore(root).export_documents(), overwrite=overwrite)
        except TimelineError as exc:
            raise cli_errors.fail(exc, as_json) from None
    _report(as_json, {"imported": count, "tenant": tenant}, f"imported {count} project(s)")


@db_app.command("export")
def export_cmd(
    root: Path = ROOT_ARG,
    tenant: str = TENANT_OPT,
    overwrite: bool = typer.Option(False, "--overwrite", help="Replace sidecar files that already exist."),
    as_json: bool = JSON_OPT,
) -> None:
    """Write every project of the tenant to sidecar files under ROOT (with its undo log)."""
    module, pool = _pool()
    with pool:
        store = module.PostgresProjectStore(pool, tenant)
        try:
            count = LocalProjectStore(root).import_documents(store.export_documents(), overwrite=overwrite)
        except TimelineError as exc:
            raise cli_errors.fail(exc, as_json) from None
    _report(as_json, {"exported": count, "tenant": tenant}, f"exported {count} project(s)")


def register(app: typer.Typer) -> None:
    app.add_typer(db_app, name="db")
