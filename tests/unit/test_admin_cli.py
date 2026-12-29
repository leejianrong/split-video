"""`split-video admin ...` against a real Postgres (SPL-241, SPL-242): the commands, their JSON and the audit log."""

import json
import os
import uuid

import pytest

pytestmark = pytest.mark.usefixtures("pg_pool")


@pytest.fixture
def cli(monkeypatch, pg_pool):
    from typer.testing import CliRunner

    from split_video.cli import app

    monkeypatch.setenv("SPLIT_VIDEO_DATABASE_URL", os.environ["SPLIT_VIDEO_TEST_DATABASE_URL"])
    actor = f"test-{uuid.uuid4().hex}"

    def run(*args, ok=True):
        result = CliRunner().invoke(app, ["admin", *args, "--actor", actor])
        assert (result.exit_code == 0) == ok, result.output
        return json.loads(result.stdout)

    run.actor = actor
    yield run
    with pg_pool.connection() as conn:
        conn.execute("DELETE FROM sv_invites WHERE created_by = %s", (actor,))


@pytest.fixture
def account(pg_pool):
    from split_video.accounts import Account
    from split_video.postgres_identity import PostgresIdentityStore

    issuer = f"https://test-{uuid.uuid4().hex}.example"
    made = PostgresIdentityStore(pg_pool).create_account(
        Account(uuid.uuid4().hex, issuer, "sub", "who@example.test", "Who", 1.0)
    )
    yield made
    with pg_pool.connection() as conn:
        conn.execute("DELETE FROM sv_accounts WHERE issuer = %s", (issuer,))


def test_invite_create_list_revoke(cli):
    made = cli("invite", "create", "--email", "Dana@Example.test", "--days", "3", "--note", "for dana")
    assert made["code"].startswith("svi_") and made["email"] == "dana@example.test" and made["status"] == "open"
    mine = [i for i in cli("invite", "list")["invites"] if i["id"] == made["id"]]
    assert mine and "code" not in mine[0] and mine[0]["created_by"] == cli.actor
    assert cli("invite", "revoke", made["id"])["status"] == "revoked"
    gone = cli("invite", "revoke", "nope", ok=False)
    assert gone["code"] == "invite.not_found"


def test_suspend_keys_and_admin_flag_each_leave_an_audit_entry(cli, account, pg_pool):
    from split_video.identity_service import IdentityService
    from split_video.postgres_identity import PostgresIdentityStore

    service = IdentityService(PostgresIdentityStore(pg_pool))
    _, secret = service.create_key(account, "agent", ["read"])
    assert cli("keys", "revoke", "--user", account.id) == {"account": account.id, "revoked": 1}
    assert service.principal_for_key(secret) is None
    assert cli("user", "suspend", account.id, "--reason", "abuse")["suspended"] is True
    assert cli("user", "unsuspend", account.id)["suspended"] is False
    assert cli("user", "make-admin", account.id)["admin"] is True
    assert cli("user", "remove-admin", account.id)["admin"] is False
    assert any(u["id"] == account.id for u in cli("user", "list", "--limit", "1000")["users"])
    entries = cli("audit", "--target", account.id)["entries"]
    assert [e["action"] for e in entries] == [
        "user.remove_admin",
        "user.make_admin",
        "user.unsuspend",
        "user.suspend",
        "keys.revoke",
    ]
    assert all(e["actor"] == cli.actor and e["at"] > 0 for e in entries)
    assert entries[3]["details"] == {"reason": "abuse"}


def test_an_unknown_user_is_the_catalogue_payload(cli):
    for args in (("user", "suspend", "nope"), ("keys", "revoke", "--user", "nope")):
        assert cli(*args, ok=False)["code"] == "admin.user_not_found"


def test_the_audit_log_is_append_only_in_the_database_itself(pg_pool):
    import psycopg

    from split_video.audit import AuditEntry
    from split_video.postgres_invites import PostgresAuditLog

    log = PostgresAuditLog(pg_pool)
    marker = f"test-{uuid.uuid4().hex}"
    log.append(AuditEntry(1.0, marker, "x.y", marker, {"n": 1}))
    for sql in (
        "UPDATE sv_audit_log SET actor = 'nobody' WHERE actor = %s",
        "DELETE FROM sv_audit_log WHERE actor = %s",
    ):
        with pytest.raises(psycopg.errors.RaiseException), pg_pool.connection() as conn:
            conn.execute(sql, (marker,))
    assert log.list(5, target=marker)[0].details == {"n": 1}
