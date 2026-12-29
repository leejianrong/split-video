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

ACTOR_OPT = typer.Option("", "--actor", help="Who is acting, for the audit log (default: cli:<your OS user>).")


def _emit(payload: Any) -> None:
    typer.echo(json.dumps(payload, indent=2))


def _service(pool: Any, actor: str):
    from split_video.admin import AdminService
    from split_video.identity_service import IdentityService
    from split_video.postgres_identity import PostgresIdentityStore
    from split_video.postgres_invites import PostgresAuditLog, PostgresInviteStore

    return AdminService(
        IdentityService(PostgresIdentityStore(pool)),
        PostgresInviteStore(pool),
        PostgresAuditLog(pool),
        actor or f"cli:{getpass.getuser()}",
    )


def _pool() -> Any:
    from split_video import postgres_store

    try:
        return postgres_store.pool_from_env()
    except RuntimeError as exc:
        raise typer.BadParameter(str(exc)) from None


def _run(actor: str, action: Any) -> None:
    """Open the pool, build the service, print what `action(service)` returns; a refusal is the catalogue's payload."""
    from split_video.identity_service import IdentityError

    pool = _pool()
    with pool:
        try:
            _emit(action(_service(pool, actor)))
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


@keys_app.command("revoke")
def keys_revoke(
    user: str = typer.Option(..., "--user", help="The account id."),
    actor: str = ACTOR_OPT,
) -> None:
    """Revoke every API key of an account."""
    _run(actor, lambda a: a.revoke_keys(user))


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
