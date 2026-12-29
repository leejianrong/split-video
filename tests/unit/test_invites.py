"""Invites (SPL-241): single use, expiry, revoke, email binding, hashed storage, the gate, on memory and Postgres."""

import threading

import pytest

from split_video.accounts import ClosedSignup, EmailAllowList, IdentityClaims, hash_secret
from split_video.admin import AdminError, AdminService
from split_video.identity_service import IdentityService, InviteInvalid, SignupClosed
from split_video.invites import InviteGate, new_invite


class Clock:
    now = 1_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def world(identity_store, gate_stores, clock):
    accounts, issuer = identity_store
    invites, audit, marker = gate_stores
    service = IdentityService(accounts, InviteGate(ClosedSignup(), invites, clock), clock=clock)
    admin = AdminService(service, invites, audit, marker, clock)

    def claims(subject, email=None, verified=True):
        return IdentityClaims(issuer, subject, email or f"{subject}@example.test", verified, subject)

    return service, admin, invites, claims


def test_a_code_is_shown_once_and_only_its_hash_is_stored(world):
    _, admin, invites, _ = world
    made = admin.create_invite(note="for dana")
    code = made["code"]
    assert code.startswith("svi_") and made["prefix"] == code[:8] and made["status"] == "open"
    stored = invites.get(made["id"])
    assert stored.token_hash == hash_secret(code) and code not in repr(stored)
    assert all("code" not in row for row in admin.list_invites() if row["id"] == made["id"])


def test_a_sign_up_needs_an_invite_and_it_works_once(world):
    service, admin, _, claims = world
    code = admin.create_invite()["code"]
    with pytest.raises(SignupClosed):
        service.sign_in(claims("dana"))
    with pytest.raises(InviteInvalid) as caught:
        service.sign_in(claims("dana"), "svi_wrong")
    assert caught.value.error_code == "invite.invalid"
    assert service.sign_in(claims("dana"), code).subject == "dana"
    with pytest.raises(InviteInvalid):
        service.sign_in(claims("erin"), code)  # spent
    assert service.sign_in(claims("dana")).subject == "dana"  # an existing account signs in without any code
    assert admin.list_invites()[0]["status"] == "used"


def test_an_existing_account_does_not_spend_an_invite(world):
    service, admin, invites, claims = world
    first, second = admin.create_invite()["code"], admin.create_invite()["code"]
    service.sign_in(claims("dana"), first)
    service.sign_in(claims("dana"), second)
    assert sorted(r["status"] for r in admin.list_invites()) == ["open", "used"]


def test_expiry_and_revoke(world, clock):
    service, admin, _, claims = world
    code = admin.create_invite(days=2)["code"]
    clock.now += 2 * 86400
    with pytest.raises(InviteInvalid):
        service.sign_in(claims("dana"), code)
    assert admin.list_invites()[0]["status"] == "expired"
    live = admin.create_invite()
    assert admin.revoke_invite(live["id"])["status"] == "revoked"
    assert admin.revoke_invite(live["id"])["status"] == "revoked"  # idempotent
    with pytest.raises(InviteInvalid):
        service.sign_in(claims("dana"), live["code"])
    with pytest.raises(AdminError) as caught:
        admin.revoke_invite("nope")
    assert caught.value.error_code == "invite.not_found"


def test_a_used_invite_cannot_be_revoked_into_something_else(world):
    service, admin, _, claims = world
    made = admin.create_invite()
    service.sign_in(claims("dana"), made["code"])
    assert admin.revoke_invite(made["id"])["status"] == "used"


def test_an_invite_bound_to_an_email_needs_that_verified_email(world):
    service, admin, _, claims = world
    code = admin.create_invite(email="Dana@Example.test")["code"]
    with pytest.raises(InviteInvalid):
        service.sign_in(claims("eve", "eve@example.test"), code)
    with pytest.raises(InviteInvalid):
        service.sign_in(claims("dana", "dana@example.test", verified=False), code)
    assert service.sign_in(claims("dana", "dana@example.test"), code).email == "dana@example.test"


def test_the_inner_gate_still_admits_without_a_code(identity_store, gate_stores, clock):
    accounts, issuer = identity_store
    invites, _, _ = gate_stores
    service = IdentityService(accounts, InviteGate(EmailAllowList(["ok@example.test"]), invites, clock), clock=clock)
    assert service.sign_in(IdentityClaims(issuer, "ok", "ok@example.test", True)).subject == "ok"
    assert service.signup_mode() == "invite"
    assert IdentityService(accounts, ClosedSignup()).signup_mode() == "closed"


def test_two_people_racing_on_one_code_cannot_both_get_in(identity_store, gate_stores, clock):
    accounts, issuer = identity_store
    invites, audit, marker = gate_stores
    service = IdentityService(accounts, InviteGate(ClosedSignup(), invites, clock), clock=clock)
    code = AdminService(service, invites, audit, marker, clock).create_invite()["code"]
    results, barrier = [], threading.Barrier(6)

    def go(n):
        barrier.wait()
        try:
            service.sign_in(IdentityClaims(issuer, f"racer{n}", f"r{n}@example.test", True), code)
            results.append("in")
        except InviteInvalid:
            results.append("out")

    threads = [threading.Thread(target=go, args=(n,)) for n in range(6)]
    [t.start() for t in threads]
    [t.join(30) for t in threads]
    assert sorted(results) == ["in"] + ["out"] * 5


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [({"days": 0}, "lasts"), ({"days": 91}, "lasts"), ({"email": "nope"}, "email"), ({"note": "x" * 201}, "note")],
)
def test_bad_invite_requests_are_refused(kwargs, message):
    with pytest.raises(ValueError, match=message):
        new_invite("me", **kwargs)


def test_the_admin_actions_are_audited(world):
    service, admin, _, claims = world
    made = admin.create_invite(email="dana@example.test")
    admin.revoke_invite(made["id"])
    log = admin.audit_log(limit=10, target=made["id"])
    assert [e["action"] for e in log] == ["invite.revoke", "invite.create"]
    assert all(e["actor"] == admin.actor and e["at"] > 0 for e in log)
    assert "code" not in str(log) and made["code"] not in str(log)
