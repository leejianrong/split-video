"""`split-video admin`: operate a hosted deployment (SPL-241, SPL-242). Run on the server, with database access.

Operator commands, not agent capabilities: there is no MCP twin, and the only HTTP twin is the invite routes the invite
screen needs (`editor/admin_routes.py`). The connection string comes only from `SPLIT_VIDEO_DATABASE_URL`; it is never an
argument and never printed. Every command prints JSON (the shapes `admin.py` builds) and writes an audit entry whose
actor is `cli:<your OS user>` (override with `--actor`). Errors are the catalogue's payload on stdout, exit code 1.
"""

from __future__ import annotations

import getpass
import json
from typing import Any

import typer

from split_video import cli_errors

admin_app = typer.Typer(help="Hosted mode: invites, accounts, keys and the audit log. Run on the server.")
invite_app = typer.Typer(help="Single-use invite codes for sign-up.")
user_app = typer.Typer(help="Accounts.")
keys_app = typer.Typer(help="API keys of an account.")
admin_app.add_typer(invite_app, name="invite")
admin_app.add_typer(user_app, name="user")
admin_app.add_typer(keys_app, name="keys")
report_app = typer.Typer(help="Abuse reports: list, add (from an email), resolve (dismiss or take down).")
quarantine_app = typer.Typer(help="Uploads held back by the content scan.")
admin_app.add_typer(report_app, name="report")
admin_app.add_typer(quarantine_app, name="quarantine")

ACTOR_OPT = typer.Option("", "--actor", help="Who is acting, for the audit log (default: cli:<your OS user>).")


def _emit(payload: Any) -> None:
    typer.echo(json.dumps(payload, indent=2))


def _service(pool: Any, actor: str, with_data: bool = False):
    from split_video.admin import AdminService
    from split_video.identity_service import IdentityService
    from split_video.postgres_identity import PostgresIdentityStore
    from split_video.postgres_invites import PostgresAuditLog, PostgresInviteStore
    from split_video.postgres_safety import PostgresQuarantine, PostgresReportStore

    identity = IdentityService(PostgresIdentityStore(pool))
    return AdminService(
        identity,
        PostgresInviteStore(pool),
        PostgresAuditLog(pool),
        actor or f"cli:{getpass.getuser()}",
        lifecycle=lifecycle_from_env(pool, identity.store) if with_data else None,
        reports=PostgresReportStore(pool),
        quarantine=PostgresQuarantine(pool),
    )


def lifecycle_from_env(pool: Any, identity_store: Any, env: dict[str, str] | None = None):
    """The data lifecycle over the object store named by `SPLIT_VIDEO_S3_*`; None when no bucket is configured."""
    from split_video.lifecycle import Lifecycle
    from split_video.postgres_lifecycle import PostgresBlocklist, PostgresTenantData
    from split_video.s3_media_store import S3Config, S3MediaStore, tenant_prefix

    try:
        config = S3Config.from_env(env)
    except RuntimeError:
        return None
    client = config.client()

    def media_for(tenant: str) -> S3MediaStore:
        if not tenant:
            raise ValueError("a tenant id is required")
        return S3MediaStore(client, config.bucket, tenant_prefix(config.prefix, tenant))

    return Lifecycle(identity_store, PostgresTenantData(pool), media_for, PostgresBlocklist(pool))


def _pool() -> Any:
    from split_video import postgres_store

    try:
        return postgres_store.pool_from_env()
    except RuntimeError as exc:
        raise typer.BadParameter(str(exc)) from None


def _run(actor: str, action: Any, with_data: bool = False) -> None:
    """Open the pool, build the service, print what `action(service)` returns; a refusal is the catalogue's payload."""
    from split_video.identity_service import IdentityError

    pool = _pool()
    with pool:
        try:
            _emit(action(_service(pool, actor, with_data)))
        except IdentityError as exc:
            raise cli_errors.fail(exc, True) from None


@invite_app.command("create")
def invite_create(
    email: str = typer.Option("", "--email", help="Only a person with this verified email can use it."),
    days: int = typer.Option(7, "--days", min=1, max=90, help="How long it stays valid."),
    note: str = typer.Option("", "--note", help="A reminder, for example who it is for."),
    actor: str = ACTOR_OPT,
) -> None:
    """Create an invite. The JSON has `code`: shown once, only its hash is stored."""
    _run(actor, lambda a: a.create_invite(email=email or None, days=days, note=note))


@invite_app.command("list")
def invite_list(actor: str = ACTOR_OPT) -> None:
    """List invites with their status (open, used, expired, revoked). Never the codes."""
    _run(actor, lambda a: {"invites": a.list_invites()})


@invite_app.command("revoke")
def invite_revoke(
    invite_id: str = typer.Argument(..., help="An id from `invite list`."), actor: str = ACTOR_OPT
) -> None:
    """Revoke an invite (a used one stays used)."""
    _run(actor, lambda a: a.revoke_invite(invite_id))


@user_app.command("list")
def user_list(
    limit: int = typer.Option(100, "--limit", min=1, max=1000),
    offset: int = typer.Option(0, "--offset", min=0),
    actor: str = ACTOR_OPT,
) -> None:
    """List accounts, newest first."""
    _run(actor, lambda a: {"users": a.list_users(limit, offset)})


@user_app.command("suspend")
def user_suspend(
    user_id: str = typer.Argument(..., help="An account id from `user list`."),
    reason: str = typer.Option("", "--reason", help="Kept in the audit log."),
    actor: str = ACTOR_OPT,
) -> None:
    """Suspend an account: its sessions end and every request and API key of it gets 403 `account.suspended`."""
    _run(actor, lambda a: a.suspend(user_id, reason))


@user_app.command("unsuspend")
def user_unsuspend(user_id: str = typer.Argument(...), actor: str = ACTOR_OPT) -> None:
    """Lift a suspension."""
    _run(actor, lambda a: a.unsuspend(user_id))


@user_app.command("make-admin")
def user_make_admin(user_id: str = typer.Argument(...), actor: str = ACTOR_OPT) -> None:
    """Give an account the admin flag (the invite routes). This is the only way to set it."""
    _run(actor, lambda a: a.set_admin(user_id, True))


@user_app.command("remove-admin")
def user_remove_admin(user_id: str = typer.Argument(...), actor: str = ACTOR_OPT) -> None:
    """Take the admin flag away."""
    _run(actor, lambda a: a.set_admin(user_id, False))


@user_app.command("reopen")
def user_reopen(user_id: str = typer.Argument(...), actor: str = ACTOR_OPT) -> None:
    """Undo an account's closure (its data is deleted 30 days after the owner closed it)."""
    _run(actor, lambda a: a.reopen(user_id))


@admin_app.command("purge")
def purge_cmd(
    user_id: str = typer.Argument(..., help="An account id from `user list`."),
    confirm: str = typer.Option("", "--confirm", help="Repeat the account id to really delete. Without it: a dry run."),
    actor: str = ACTOR_OPT,
) -> None:
    """Delete an account's objects, projects, jobs and the account itself. A DRY RUN unless `--confirm USER_ID` is
    given: it prints what would go. This cannot be undone."""
    _run(actor, lambda a: a.purge_user(user_id, confirm or None), with_data=True)


@admin_app.command("takedown")
def takedown_cmd(
    sha256: str = typer.Argument(..., help="The file's SHA-256 (64 hex digits)."),
    confirm: str = typer.Option("", "--confirm", help="Repeat the hash to really act. Without it: a dry run."),
    reason: str = typer.Option("", "--reason", help="Kept in the audit log."),
    actor: str = ACTOR_OPT,
) -> None:
    """Block a content hash from being uploaded again and remove that media for every user. A DRY RUN unless
    `--confirm HASH` is given."""
    _run(actor, lambda a: a.takedown(sha256, confirm or None, reason), with_data=True)


@admin_app.command("sweep")
def sweep_cmd(
    execute: bool = typer.Option(False, "--execute", help="Really delete. Without it: a dry run that prints the plan."),
    renders_days: int = typer.Option(30, "--renders-days", min=1, help="Renders older than this go."),
    derived_days: int = typer.Option(30, "--derived-days", min=1, help="Derived files not written for this long go."),
    trash_days: int = typer.Option(7, "--trash-days", min=1, help="Deleted projects and assets older than this go."),
    actor: str = ACTOR_OPT,
) -> None:
    """The retention rules: renders and derived files 30 days, trash 7 days, accounts closed 30 days. A DRY RUN
    unless `--execute`."""
    _run(
        actor,
        lambda a: a.sweep(execute=execute, renders_days=renders_days, derived_days=derived_days, trash_days=trash_days),
        with_data=True,
    )


@keys_app.command("revoke")
def keys_revoke(
    user: str = typer.Option(..., "--user", help="The account id."),
    actor: str = ACTOR_OPT,
) -> None:
    """Revoke every API key of an account."""
    _run(actor, lambda a: a.revoke_keys(user))


@report_app.command("list")
def report_list(
    status: str = typer.Option("open", "--status", help="open, resolved, dismissed or all."),
    limit: int = typer.Option(100, "--limit", min=1, max=1000),
    actor: str = ACTOR_OPT,
) -> None:
    """List abuse reports, newest first."""
    _run(actor, lambda a: {"reports": a.list_reports(None if status == "all" else status, limit)})


@report_app.command("add")
def report_add(
    reason: str = typer.Option(..., "--reason", help="copyright, illegal, abuse or other."),
    sha256: str = typer.Option("", "--sha256", help="The content's SHA-256, if known."),
    details: str = typer.Option("", "--details", help="What was reported, and by whom (at most 2000 characters)."),
    actor: str = ACTOR_OPT,
) -> None:
    """Record a complaint that came by email, so it is tracked and audited like the others."""
    _run(actor, lambda a: a.add_report(reason, details, sha256 or None))


@report_app.command("resolve")
def report_resolve(
    report_id: str = typer.Argument(..., help="A report id from `report list`."),
    action: str = typer.Option(
        ..., "--action", help="`dismiss`, or `takedown` (block the hash, remove it for everyone)."
    ),
    confirm: str = typer.Option("", "--confirm", help="For takedown: repeat the content hash. Without it: a dry run."),
    note: str = typer.Option("", "--note", help="Kept with the report and in the audit log."),
    actor: str = ACTOR_OPT,
) -> None:
    """Close a report. `takedown` is a DRY RUN unless `--confirm HASH` is given; it then does what `admin takedown`
    does and marks the report resolved."""
    _run(actor, lambda a: a.resolve_report(report_id, action, confirm or None, note), with_data=True)


@quarantine_app.command("list")
def quarantine_list(
    status: str = typer.Option("held", "--status", help="held, deleted or all."),
    actor: str = ACTOR_OPT,
) -> None:
    """Uploads held back by the content scan: who, what, which scanner matched."""
    _run(actor, lambda a: {"held": a.list_quarantine(None if status == "all" else status)})


@quarantine_app.command("delete")
def quarantine_delete(
    entry_id: str = typer.Argument(..., help="An upload id from `quarantine list`."),
    confirm: str = typer.Option("", "--confirm", help="Repeat the id to really delete. Without it: a dry run."),
    actor: str = ACTOR_OPT,
) -> None:
    """Delete a held upload's bytes for good. A DRY RUN unless `--confirm ID` is given."""
    _run(actor, lambda a: a.delete_quarantined(entry_id, confirm or None), with_data=True)


@admin_app.command("audit")
def audit_cmd(
    limit: int = typer.Option(100, "--limit", min=1, max=1000),
    action: str = typer.Option("", "--action", help="Only this action, for example `user.suspend`."),
    target: str = typer.Option("", "--target", help="Only this account, invite or hash."),
    actor: str = ACTOR_OPT,
) -> None:
    """Print the audit log, newest first. Reading it is not itself logged."""
    _run(actor, lambda a: {"entries": a.audit_log(limit, action or None, target or None)})


def register(app: typer.Typer) -> None:
    app.add_typer(admin_app, name="admin")
