"""Who is calling: the `Principal` every request is made on behalf of.

Local mode (the default) has exactly one principal, `LOCAL_PRINCIPAL`, and nothing is checked.
With an API token configured (see `editor/auth.py`) a request that presents it is the `token`
principal. In hosted mode every caller is a `user` whose `id` is the account id (`accounts.py`); code that cares
about the difference should branch on `kind` rather than on `id`.

The principal's `id` is what jobs record as their `owner`, and what a `StoreProvider` (see
`store_provider.py`) keys the stores it hands out on. This module imports nothing else from the
engine and no web framework.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal

PrincipalKind = Literal["local", "token", "user"]

# What a credential may do: `read` (GET), `write` (any other method) and `render` (starting an export or render job).
# A browser session and the local principal hold all three; an API key holds the ones it was issued with.
SCOPES = ("read", "write", "render")


@dataclass(frozen=True)
class Principal:
    id: str
    name: str | None = None
    kind: PrincipalKind = "local"
    scopes: frozenset[str] = frozenset(SCOPES)
    credential: str = ""  # how the caller proved who they are, for hosted users: "session", "key" or "share"
    key_id: str = ""  # the API key's id when `credential` is "key" (what usage is counted against); else empty
    share_id: str = ""  # a share link's id when `credential` is "share" (shares.py); `id` is then the owner's
    share_project: str = ""  # the one project a share link opens


# The one user of a local, single-user install; also the owner of jobs nobody submitted on a request's behalf.
LOCAL_PRINCIPAL = Principal(id="local", name="Local user", kind="local")


def can_see_job(owner: str | None, principal: Principal) -> bool:
    """Whether `principal` may see and act on a job recorded with `owner`.

    A job with no owner (submitted outside any request, e.g. by in-process code) belongs to the
    local principal only."""
    if owner is None:
        return principal.kind == "local"
    return owner == principal.id


# Who is calling, for code that has no request in hand: the job queue's admission check, usage metering and the MCP
# tool stores. Set by whatever authenticated the caller (`AuthMiddleware`, `HostedMcp`) around the work it runs.
_acting: ContextVar[Principal | None] = ContextVar("split_video_acting_principal", default=None)


def acting_principal() -> Principal | None:
    """The principal the current request or tool call runs as, or None outside one."""
    return _acting.get()


@contextlib.contextmanager
def acting_as(principal: Principal) -> Iterator[None]:
    token = _acting.set(principal)
    try:
        yield
    finally:
        _acting.reset(token)
