"""HTTP route for the caller's usage per API key: `GET /usage` (SPL-227, `usage.py`)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from split_video import usage
from split_video.editor.auth import principal_dependency
from split_video.editor.errors import api_error
from split_video.error_catalogue import REGISTRY
from split_video.identity import Principal
from split_video.identity_service import IdentityError, IdentityService
from split_video.usage import UsageMeter


class KeyUsageOut(BaseModel):
    key_id: str
    name: str
    prefix: str
    scopes: list[str]
    revoked: bool
    expired: bool
    last_used_at: float | None
    requests: int
    bytes_uploaded: int
    render_seconds: float
    render_minutes: float


class UsageTotalsOut(BaseModel):
    requests: int
    bytes_uploaded: int
    render_seconds: float
    render_minutes: float


class StorageOut(BaseModel):
    used_bytes: int = Field(
        description="Everything stored for the account, plus the declared size of unfinished uploads."
    )
    uploading_bytes: int = Field(description="Of `used_bytes`, what unfinished uploads have reserved.")
    limit_bytes: int | None = Field(description="The storage quota; null when there is none.")
    remaining_bytes: int | None
    percent: float | None


class UsageOut(BaseModel):
    account: str
    days: int
    since: str = Field(description="The first UTC day counted (YYYY-MM-DD); today is the last.")
    keys: list[KeyUsageOut]
    totals: UsageTotalsOut
    storage: StorageOut | None = Field(
        None, description="Stored bytes against the storage quota (hosted object store)."
    )


def make_router(
    service: IdentityService | None,
    meter: UsageMeter | None,
    storage: Callable[[Principal], dict[str, Any] | None] | None = None,
) -> APIRouter:
    router = APIRouter()

    @router.get("/usage", response_model=UsageOut)
    def get_usage(
        days: int = Query(
            usage.DEFAULT_DAYS, ge=1, le=usage.MAX_DAYS, description="How many UTC days, today included."
        ),
        key_id: str | None = Query(None, description="Only this API key (an id from `GET /auth/keys`)."),
        principal: Principal = principal_dependency,
    ) -> dict[str, Any]:
        """The account's usage per API key: requests, bytes uploaded (resumable uploads, counted when completed) and
        render minutes (output duration of finished renders, credited to the key that queued them). Counters are
        per UTC day and flushed every few seconds. CLI `keys usage`, MCP `get_usage`."""
        if service is None or meter is None:
            raise api_error(501, IdentityError("usage is only counted on a hosted server", "auth.not_configured"))
        try:
            return usage.usage_report(
                service, meter, principal.id, days, key_id, storage=storage(principal) if storage else None
            )
        except IdentityError as exc:
            raise api_error(REGISTRY[exc.error_code].status, exc) from None

    return router
