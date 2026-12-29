"""API keys and the device flow of `IdentityService`, on the in-memory store and on Postgres."""

import threading

import pytest

from split_video.accounts import IdentityClaims, OpenSignup, hash_secret
from split_video.identity_service import (
    KEY_TOUCH_SECONDS,
    MAX_ACTIVE_KEYS,
    AccountSuspended,
    DeviceError,
    IdentityError,
    IdentityService,
)


class Clock:
    now = 10_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def world(identity_store, clock):
    store, issuer = identity_store
    service = IdentityService(store, OpenSignup(), clock=clock)

    def person(subject):
        return service.sign_in(IdentityClaims(issuer, subject, f"{subject}@example.test", True, subject))

    return service, person("ann"), person("bob"), store


def test_a_key_is_shown_once_and_only_its_hash_is_kept(world):
    service, ann, _, store = world
    record, secret = service.create_key(ann, "agent", ["read", "write"])
    assert secret.startswith("svk_") and record.prefix == secret[:12] and secret not in record.prefix + record.key_hash
    assert record.key_hash == hash_secret(secret) and record.scopes == ("read", "write")
    assert all(secret not in str(vars(k)) for k in service.list_keys(ann))
    principal = service.principal_for_key(secret)
    assert principal.id == ann.id and principal.kind == "user" and principal.credential == "key"
    assert principal.scopes == frozenset({"read", "write"})


@pytest.mark.parametrize(
    ("name", "scopes", "days"),
    [
        ("", ["read"], 5),
        ("x" * 81, ["read"], 5),
        ("k", [], 5),
        ("k", ["admin"], 5),
        ("k", ["read"], 0),
        ("k", ["read"], 366),
    ],
)
def test_malformed_key_requests_are_refused(world, name, scopes, days):
    service, ann, *_ = world
    with pytest.raises(IdentityError) as caught:
        service.create_key(ann, name, scopes, days)
    assert caught.value.error_code == "auth.invalid_key"


def test_keys_expire_and_can_be_revoked(world, clock):
    service, ann, _, _ = world
    record, secret = service.create_key(ann, "agent", ["read"], days=2)
    clock.now += 2 * 86400 - 1
    assert service.principal_for_key(secret) is not None
    clock.now += 2
    assert service.principal_for_key(secret) is None
    _, secret2 = service.create_key(ann, "agent2", ["read"])
    revoked = service.revoke_key(ann, service.list_keys(ann)[0].id)
    assert revoked.revoked_at == clock.now and service.principal_for_key(secret2) is None
    assert service.revoke_key(ann, revoked.id).revoked_at == clock.now  # idempotent


def test_another_accounts_key_id_is_unknown(world):
    service, ann, bob, _ = world
    record, secret = service.create_key(ann, "agent", ["read"])
    with pytest.raises(IdentityError) as caught:
        service.revoke_key(bob, record.id)
    assert caught.value.error_code == "auth.key_not_found"
    assert service.list_keys(bob) == [] and service.principal_for_key(secret) is not None  # still Ann's and alive


def test_garbage_and_foreign_secrets_resolve_to_nothing(world):
    service, ann, *_ = world
    _, secret = service.create_key(ann, "agent", ["read"])
    for bad in (
        "",
        "svk_",
        "svk_00000000_x",
        secret + "x",
        secret[:-1],
        secret.replace("svk_", "svx_"),
        "Bearer " + secret,
    ):
        assert service.principal_for_key(bad) is None


def test_a_suspended_account_loses_its_keys_at_once_and_gets_them_back_when_lifted(world):
    service, ann, *_ = world
    _, secret = service.create_key(ann, "agent", ["read"])
    service.disable(ann.id)
    with pytest.raises(AccountSuspended) as caught:
        service.principal_for_key(secret)
    assert caught.value.error_code == "account.suspended"
    service.enable(ann.id)
    assert service.principal_for_key(secret) is not None


def test_last_used_is_written_at_most_once_a_minute(world, clock):
    service, ann, *_ = world
    _, secret = service.create_key(ann, "agent", ["read"])
    assert service.list_keys(ann)[0].last_used_at is None
    service.principal_for_key(secret)
    first = service.list_keys(ann)[0].last_used_at
    assert first == clock.now
    clock.now += KEY_TOUCH_SECONDS - 1
    service.principal_for_key(secret)
    assert service.list_keys(ann)[0].last_used_at == first
    clock.now += 2
    service.principal_for_key(secret)
    assert service.list_keys(ann)[0].last_used_at == clock.now


def test_there_is_a_cap_on_active_keys(world):
    service, ann, *_ = world
    for i in range(MAX_ACTIVE_KEYS):
        service.create_key(ann, f"k{i}", ["read"])
    with pytest.raises(IdentityError):
        service.create_key(ann, "one too many", ["read"])
    service.revoke_key(ann, service.list_keys(ann)[0].id)
    service.create_key(ann, "fits again", ["read"])


# --- device flow ---------------------------------------------------------------------------------------------------


def test_device_flow_ends_in_one_key_for_the_person_who_approved(world, clock):
    service, ann, bob, _ = world
    code, record = service.start_device("laptop", ["read", "render"])
    assert len(record.user_code) == 8 and record.status == "pending"
    with pytest.raises(DeviceError) as caught:
        service.poll_device(code)
    assert caught.value.error == "authorization_pending"
    assert service.device_for_code(record.user_code[:4].lower() + "-" + record.user_code[4:]).name == "laptop"
    assert service.decide_device(ann, record.user_code, True)
    assert not service.decide_device(bob, record.user_code, True)  # decided once
    clock.now += 6
    key, secret = service.poll_device(code)
    assert key.account_id == ann.id and key.scopes == ("read", "render") and key.name == "CLI: laptop"
    assert service.principal_for_key(secret).id == ann.id
    clock.now += 6
    with pytest.raises(DeviceError) as caught:  # the code is spent
        service.poll_device(code)
    assert caught.value.error == "invalid_grant"


def test_denied_expired_unknown_and_too_fast(world, clock):
    service, ann, *_ = world
    code, record = service.start_device("x", [])
    assert record.scopes == ("read", "render", "write")
    service.decide_device(ann, record.user_code, False)
    clock.now += 6
    with pytest.raises(DeviceError) as caught:
        service.poll_device(code)
    assert caught.value.error == "access_denied"

    code, record = service.start_device("y", ["read"])
    with pytest.raises(DeviceError):
        service.poll_device(code)  # pending, fine
    with pytest.raises(DeviceError) as caught:
        service.poll_device(code)  # again at once
    assert caught.value.error == "slow_down"
    clock.now += 6
    with pytest.raises(DeviceError) as caught:
        service.poll_device(code)  # the interval is 5 s longer now
    assert caught.value.error == "slow_down"
    clock.now += 700
    with pytest.raises(DeviceError) as caught:
        service.poll_device(code)
    assert caught.value.error == "expired_token"
    assert service.device_for_code(record.user_code) is None
    assert not service.decide_device(ann, record.user_code, True)
    with pytest.raises(DeviceError) as caught:
        service.poll_device("not-a-device-code")
    assert caught.value.error == "invalid_grant"


def test_two_devices_polling_at_once_get_one_key(world, clock):
    service, ann, _, store = world
    code, record = service.start_device("race", ["read"])
    service.decide_device(ann, record.user_code, True)
    clock.now += 6
    results, barrier = [], threading.Barrier(4)

    def poll():
        barrier.wait()
        try:
            results.append(service.poll_device(code))
        except DeviceError as exc:
            results.append(exc.error)

    threads = [threading.Thread(target=poll) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    keys = [r for r in results if isinstance(r, tuple)]
    assert len(keys) == 1 and len(service.list_keys(ann)) == 1
