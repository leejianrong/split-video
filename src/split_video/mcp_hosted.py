"""The MCP server over streamable HTTP, for the hosted process (SPL-224, docs/hosted/agents.md).

One `create_server` instance serves every user. What makes it per-user is a `ContextVar` holding the caller's
`Principal`: the project store, media store and job queue handed to the tools are thin proxies that look the
principal up on each call and delegate to *that user's* tenant stores (`TenantStoreProvider`) and to a job queue that
stamps and filters jobs by owner. The tools themselves are the stdio server's tools, unchanged, so a result has the same
JSON as the CLI and the HTTP routes; nothing is kept between requests (stateless transport), so there is no shared
state between users to leak.

`HostedMcp` is the ASGI app mounted at `/mcp`. It authenticates `Authorization: Bearer <api key>` through
`IdentityService.principal_for_key` (the same resolution as the HTTP API: scopes, expiry, revocation, disabled
accounts), refuses cookies, and enforces the key's scopes per tool: a tool the server marks read-only needs `read`,
the render tools need `render`, every other tool needs `write`. Tools the key cannot call are hidden from `tools/list`.

There is no local filesystem in hosted mode: paths the tools take are ids inside the caller's own prefix in the object
store (`S3MediaStore.resolve` refuses an escape), and files come in through the `*_upload` tools.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from split_video import queue_depth
from split_video.editor.auth import bearer_token_of, identity_refusal, limit_response
from split_video.identity import Principal, acting_as, acting_principal, can_see_job
from split_video.identity_service import IdentityError, IdentityService
from split_video.jobs import JobInfo, JobQueue, UnknownJobError
from split_video.limits import Governor
from split_video.mcp_server import INSTRUCTIONS, create_server, error_text
from split_video.media_store import MediaStore, MovableMediaStore, MultipartMediaStore, PresigningMediaStore
from split_video.reports import ReportService
from split_video.shares import ShareService
from split_video.store import ProjectStore
from split_video.store_provider import StoreProvider
from split_video.trash import TrashingProjectStore
from split_video.usage import usage_report

MCP_PATH = "/mcp"
# Starting one of these needs the `render` scope, as the HTTP routes in `editor/auth.RENDER_PATHS` do.
RENDER_TOOLS = frozenset({"render_timeline", "queue_renders", "export_project", "split_by_silence", "highlights_video"})
MAX_BODY_BYTES = 4 * 1024 * 1024  # a tool call is JSON; files go through presigned upload URLs, never through it

HOSTED_INSTRUCTIONS = (
    INSTRUCTIONS
    + """
This is a hosted workspace: every path is inside your own private storage, never a local disk. Bring a file in with
start_upload / get_upload_part_urls / complete_upload (PUT the bytes to the URLs yourself, never through a tool call),
then use its `media_id` as the video path or scan_library it. Renders run on workers: queue_renders (render_timeline
is refused), poll with get_job `wait_seconds=25`, and fetch the finished file with get_download_url (a presigned URL:
GET it yourself, never through a tool call).
"""
)


def current_principal() -> Principal:
    principal = acting_principal()
    if principal is None:  # only reachable by code that runs outside a request or in a thread that lost the context
        raise PermissionError("no authenticated caller")
    return principal


def _proxy_class(name: str, *protocols: type) -> type:
    """A class forwarding every member of `protocols` to `self._target()`, the caller's own store of the moment.

    The members are declared on the class (not found through `__getattr__`) because the engine asks
    `isinstance(media, MultipartMediaStore)`, and a runtime protocol check only sees what the class itself has."""
    members = {m for p in protocols for m in vars(p) if not m.startswith("_")}

    def forward(member: str) -> property:
        return property(lambda self: getattr(self._target(), member))

    namespace: dict[str, Any] = {m: forward(m) for m in members}
    namespace["__init__"] = lambda self, target: object.__setattr__(self, "_target", target)
    return type(name, (), namespace)


_ProjectStoreProxy = _proxy_class("ProjectStoreProxy", ProjectStore, TrashingProjectStore)
_MediaStoreProxy = _proxy_class(
    "MediaStoreProxy", MediaStore, MultipartMediaStore, PresigningMediaStore, MovableMediaStore
)


def tenant_stores(provider: StoreProvider) -> tuple[ProjectStore, MediaStore]:
    """A `ProjectStore` and a `MediaStore` that are the current caller's own."""
    store = _ProjectStoreProxy(lambda: provider.project_store(current_principal()))
    media = _MediaStoreProxy(lambda: provider.media_store(current_principal()))
    return store, media  # type: ignore[return-value]


class PrincipalJobs:
    """The job queue as the current caller sees it: jobs they submit are theirs (`owner`), and another user's job id is
    simply unknown, exactly as on the HTTP routes (`identity.can_see_job`)."""

    def __init__(self, jobs: JobQueue) -> None:
        self._jobs = jobs

    def _owner(self, owner: str | None) -> str:
        return owner if owner is not None else current_principal().id

    def _mine(self, job_id: str) -> JobInfo:
        info = self._jobs.status(job_id)
        if not can_see_job(info.owner, current_principal()):
            raise UnknownJobError("unknown job id")
        return info

    def submit(self, kind, work, *, label=None, total=0, owner=None, group=None):  # type: ignore[no-untyped-def]
        return self._jobs.submit(kind, work, label=label, total=total, owner=self._owner(owner), group=group)

    def record_done(self, kind, *, result=None, label=None, total=0, owner=None):  # type: ignore[no-untyped-def]
        return self._jobs.record_done(kind, result=result, label=label, total=total, owner=self._owner(owner))

    def record_failed(self, kind, *, owner=None, **kwargs):  # type: ignore[no-untyped-def]
        return self._jobs.record_failed(kind, owner=self._owner(owner), **kwargs)

    durable = property(lambda self: getattr(self._jobs, "durable", False))

    def concurrency(self, kind: str) -> int:
        return self._jobs.concurrency(kind)

    def status(self, job_id: str) -> JobInfo:
        return self._mine(job_id)

    def cancel(self, job_id: str) -> JobInfo:
        self._mine(job_id)
        return self._jobs.cancel(job_id)

    def result(self, job_id: str) -> Any:
        self._mine(job_id)
        return self._jobs.result(job_id)

    def wait(self, job_id: str, timeout: float | None = None) -> JobInfo:
        self._mine(job_id)
        return self._jobs.wait(job_id, timeout)

    def list(self, **kwargs: Any) -> list[JobInfo]:
        me = current_principal()
        return [i for i in self._jobs.list(**kwargs) if can_see_job(i.owner, me)]

    def subscribe(self, listener):  # type: ignore[no-untyped-def]
        raise NotImplementedError("job events are not offered to MCP tools")


def tool_scope(name: str, read_only: frozenset[str]) -> str:
    if name in RENDER_TOOLS:
        return "render"
    return "read" if name in read_only else "write"


class ScopePolicy:
    """`ToolPolicy` for hosted mode: the tool's scope must be one the calling key holds."""

    def __init__(self) -> None:
        self.read_only: frozenset[str] = frozenset()

    def _allowed(self, name: str) -> bool:
        return tool_scope(name, self.read_only) in current_principal().scopes

    def visible(self, name: str) -> bool:
        return self._allowed(name)

    def check(self, name: str) -> None:
        need = tool_scope(name, self.read_only)
        if need not in current_principal().scopes:
            raise ToolError(
                error_text(
                    IdentityError(
                        f"this API key does not have the `{need}` scope that {name} needs",
                        "auth.insufficient_scope",
                        tool=name,
                        needs=need,
                    )
                )
            )


def build_server(
    provider: StoreProvider,
    jobs: JobQueue,
    usage: Callable[[int, str | None], dict[str, Any]] | None = None,
    reports: ReportService | None = None,
    shares: ShareService | None = None,
) -> MCPServer:
    """The one tool server for every user of a hosted process (see the module docstring)."""
    store, media = tenant_stores(provider)
    policy = ScopePolicy()
    server = create_server(
        Path("."),
        store,
        media,
        PrincipalJobs(jobs),
        policy=policy,
        instructions=HOSTED_INSTRUCTIONS,
        inline_render=False,
        caller=current_principal,
        usage=usage,
        reports=reports,
        shares=shares,
        depth=lambda: queue_depth.report(jobs),
    )
    policy.read_only = server.read_only  # type: ignore[attr-defined]  # known only once the tools are registered
    return server


def _unauthorized(detail: str) -> JSONResponse:
    return JSONResponse(
        status_code=401,
        content={"detail": detail, "error": "unauthorized"},
        headers={"WWW-Authenticate": 'Bearer realm="split-video"'},
    )


class HostedMcp:
    """ASGI app for `/mcp`: bearer-authenticate, then hand the request to the SDK's stateless streamable-HTTP handler
    with the caller set as the current principal."""

    def __init__(self, server: MCPServer, service: IdentityService, *, governor: Governor | None = None) -> None:
        self.server = server
        self.service = service
        # The SDK builds its session manager along with its Starlette app, which we do not use; we mount the manager.
        server.streamable_http_app(
            streamable_http_path="/",
            stateless_http=True,
            json_response=True,
            max_request_body_size=MAX_BODY_BYTES,
            # DNS-rebinding protection guards credentials a browser attaches by itself; this endpoint accepts only an
            # explicit bearer header, so the localhost-only default would just reject the real hostname.
            transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        )
        self.manager = server.session_manager
        self.governor = governor

    @contextlib.asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        async with self.manager.run():
            yield

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        secret = bearer_token_of(dict(scope["headers"]).get(b"authorization", b"").decode("latin-1"))
        try:
            principal = None if secret is None else await run_in_threadpool(self.service.principal_for_key, secret)
        except IdentityError as exc:  # a genuine key of a suspended account
            await identity_refusal(exc)(scope, receive, send)
            return
        if principal is None:
            await _unauthorized("Send `Authorization: Bearer <api key>` with a valid, unrevoked API key.")(
                scope, receive, send
            )
            return
        if self.governor is not None:
            limited = await run_in_threadpool(self.governor.admit, principal)
            if limited is not None:
                await limit_response(limited)(scope, receive, send)
                return
        with acting_as(principal):
            await self.manager.handle_request(scope, receive, send)


def mount_mcp(
    app: Any,
    provider: StoreProvider,
    jobs: JobQueue,
    service: IdentityService,
    *,
    governor: Governor | None = None,
    reports: ReportService | None = None,
    shares: ShareService | None = None,
) -> HostedMcp:
    """Serve MCP at `/mcp` on `app` (the hosted FastAPI app), running the SDK's session manager with its lifespan.
    Not part of the OpenAPI schema or of `/api/v1`: it is the one documented path outside the versioned API."""
    usage: Callable[[int, str | None], dict[str, Any]] | None = None
    if governor is not None:
        meter = governor.meter
        quota = governor.quota

        def report(days: int, key_id: str | None) -> dict[str, Any]:
            who = current_principal()
            storage = quota.report(provider.media_store(who)) if quota is not None else None
            return usage_report(service, meter, who.id, days, key_id, storage=storage)

        usage = report

    mcp = HostedMcp(build_server(provider, jobs, usage, reports, shares), service, governor=governor)
    inner = app.router.lifespan_context

    @contextlib.asynccontextmanager
    async def lifespan(application: Any) -> AsyncIterator[Any]:
        async with mcp.running(), inner(application) as state:
            yield state

    app.router.lifespan_context = lifespan
    app.add_middleware(_Dispatch, mcp=mcp)  # not a Mount: a Mount would answer `/mcp` with a redirect to `/mcp/`
    app.state.mcp = mcp
    return mcp


class _Dispatch:
    """Send `/mcp` and `/mcp/` to the MCP app; everything else goes on to the editor app."""

    def __init__(self, app: ASGIApp, mcp: HostedMcp) -> None:
        self.app = app
        self.mcp = mcp

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"].rstrip("/") == MCP_PATH:
            await self.mcp(scope, receive, send)
        else:
            await self.app(scope, receive, send)
