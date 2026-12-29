"""Accounts, the sign-up gate and sessions, against the in-memory store and (with a database) Postgres."""

import pytest

from split_video.accounts import ClosedSignup, EmailAllowList, IdentityClaims, OpenSignup, SessionRecord, hash_secret
from split_video.identity_service import AccountSuspended, IdentityService, SignupClosed


class Clock:
    def __init__(self):
        self.now = 1_000.0

    def __call__(self):
        return self.now


def claims(issuer, subject="s1", email="ann@example.test", verified=True, name="Ann"):
    return IdentityClaims(issuer, subject, email, verified, name)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def svc(identity_store, clock):
    store, issuer = identity_store
    return IdentityService(store, OpenSignup(), clock=clock, session_ttl=100), issuer


def test_first_sign_in_creates_an_account_and_the_next_finds_it(svc):
    service, issuer = svc
    first = service.sign_in(claims(issuer))
    again = service.sign_in(claims(issuer))
    assert first.id == again.id and len(first.id) == 32 and first.email == "ann@example.test"
    assert service.sign_in(claims(issuer, subject="s2")).id != first.id


def test_a_changed_email_or_name_refreshes_the_profile_but_not_the_identity(svc):
    service, issuer = svc
    first = service.sign_in(claims(issuer))
    again = service.sign_in(claims(issuer, email="new@example.test", name="Ann B"))
    assert again.id == first.id and (again.email, again.name) == ("new@example.test", "Ann B")


def test_the_same_subject_of_another_issuer_is_another_person(svc):
    service, issuer = svc
    assert service.sign_in(claims(issuer)).id != service.sign_in(claims(issuer + "/other")).id


def test_a_closed_deployment_admits_nobody_new_but_lets_existing_accounts_in(identity_store):
    store, issuer = identity_store
    open_service = IdentityService(store, OpenSignup())
    existing = open_service.sign_in(claims(issuer, "old"))
    closed = IdentityService(store, ClosedSignup())
    assert closed.sign_in(claims(issuer, "old")).id == existing.id
    with pytest.raises(SignupClosed):
        closed.sign_in(claims(issuer, "new"))


def test_email_allow_list_needs_a_verified_listed_email(identity_store):
    store, issuer = identity_store
    service = IdentityService(store, EmailAllowList(["Ann@Example.test", " "]))
    assert service.sign_in(claims(issuer, "a", email="ann@example.test")).email == "ann@example.test"
    for bad in (
        claims(issuer, "b", email="bob@example.test"),
        claims(issuer, "c", verified=False),
        claims(issuer, "d", email=None),
    ):
        with pytest.raises(SignupClosed):
            service.sign_in(bad)


def test_a_session_resolves_until_it_expires_and_keeps_only_a_hash(svc, clock):
    service, issuer = svc
    account = service.sign_in(claims(issuer))
    token, record = service.start_session(account)
    assert record.token_hash == hash_secret(token) and token not in vars(record).values()
    found, rec = service.resolve_session(token)
    assert found.id == account.id and rec.csrf_token == record.csrf_token
    clock.now += 99
    assert service.resolve_session(token) is not None
    clock.now += 2
    assert service.resolve_session(token) is None
    assert service.resolve_session("not-a-token") is None


def test_ending_a_session_and_suspending_an_account_lock_it_out_at_once(svc):
    service, issuer = svc
    account = service.sign_in(claims(issuer))
    token, _ = service.start_session(account)
    service.end_session(token)
    assert service.resolve_session(token) is None
    other, _ = service.start_session(account)
    service.disable(account.id)
    with pytest.raises(AccountSuspended):  # genuine, but suspended: 403 upstream, not a bare 401
        service.resolve_session(other)
    with pytest.raises(AccountSuspended):
        service.sign_in(claims(issuer))
    service.enable(account.id)
    assert service.resolve_session(other) is not None


def test_sessions_are_unique_and_the_store_deletes_by_account(identity_store):
    store, issuer = identity_store
    service = IdentityService(store, OpenSignup())
    a, b = service.sign_in(claims(issuer, "a")), service.sign_in(claims(issuer, "b"))
    ta1, _ = service.start_session(a)
    ta2, _ = service.start_session(a)
    tb, _ = service.start_session(b)
    assert ta1 != ta2
    assert store.delete_sessions_of(a.id) == 2
    assert service.resolve_session(ta1) is None and service.resolve_session(tb) is not None


def test_racing_sign_ups_end_with_one_account(identity_store):
    store, issuer = identity_store
    from split_video.accounts import Account

    one = store.create_account(Account("a" * 32, issuer, "s", None, None, 1.0))
    two = store.create_account(Account("b" * 32, issuer, "s", None, None, 2.0))
    assert one.id == two.id == "a" * 32


def test_session_record_round_trip(identity_store):
    store, issuer = identity_store
    from split_video.accounts import Account

    account = store.create_account(Account("c" * 32, issuer, "s", None, None, 1.0))
    record = SessionRecord("h" * 64, account.id, "csrf", 5.0, 50.0)
    store.put_session(record)
    assert store.get_session("h" * 64, now=10.0) == record
    assert store.get_session("h" * 64, now=50.0) is None
