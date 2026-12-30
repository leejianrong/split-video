"""Helpers for talking to the hosted app's `/mcp` endpoint with the official MCP client, in process."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator

import httpx2
from conftest import HOSTED_ORIGIN, hosted_defaults
from fake_oidc import sign_in
from fastapi.testclient import TestClient
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from split_video.editor.app import create_app
from split_video.ffmpeg import MediaInfo
from split_video.jobs import InProcessJobQueue
from split_video.mcp_hosted import mount_mcp
from split_video.media_store import InMemoryMediaStore
from split_video.store import InMemoryProjectStore
from split_video.store_provider import TenantStoreProvider

API = "/api/v1"
URL = f"{HOSTED_ORIGIN}/mcp"


class McpWorld:
    """A hosted app (in-memory tenant stores, real keys and scopes through the fake provider) with `/mcp` mounted."""

    def __init__(self, tmp_path, hosted, idp, *, governor=None, jobs=None, reports=None):
        self.media: dict[str, InMemoryMediaStore] = {}
        self.projects: dict[str, InMemoryProjectStore] = {}
        self.provider = TenantStoreProvider(
            lambda tenant: self.projects.setdefault(tenant, InMemoryProjectStore()),
            lambda tenant: self.media.setdefault(tenant, InMemoryMediaStore()),
        )
        self.jobs = jobs if jobs is not None else InProcessJobQueue()
        self.app = create_app(
            tmp_path,
            hosted_defaults(),
            provider=self.provider,
            jobs=self.jobs,
            identity=hosted,
            governor=governor,
            reports=reports,
        )
        self.mcp = mount_mcp(
            self.app, self.provider, self.jobs, hosted.service, governor=governor, reports=reports, shares=hosted.shares
        )
        self.hosted, self.idp = hosted, idp
        self.accounts: dict[str, TestClient] = {}

    def browser(self, who: str) -> TestClient:
        if who not in self.accounts:
            client = TestClient(self.app, base_url=HOSTED_ORIGIN, follow_redirects=False)
            sign_in(client, self.idp, who)
            info = client.get(f"{API}/auth/session").json()
            client.account_id = info["account"]["id"]
            client.headers.update({"X-CSRF-Token": info["csrf_token"]})
            self.accounts[who] = client
        return self.accounts[who]

    def key(self, who: str, scopes=("read", "write", "render"), name="agent") -> str:
        response = self.browser(who).post(f"{API}/auth/keys", json={"name": name, "scopes": list(scopes)})
        assert response.status_code == 201, response.text
        return response.json()["secret"]

    def add_media(self, who: str, path: str, size: int = 2048, duration: float = 60.0) -> None:
        account = self.browser(who).account_id
        self.media.setdefault(account, InMemoryMediaStore()).add(
            path, b"x" * size, info=MediaInfo(duration, 320, 240, True)
        )

    @contextlib.asynccontextmanager
    async def serving(self) -> AsyncIterator[None]:
        """The app's lifespan (it runs the MCP session manager); TestClient does not enter it unless used as a context."""
        async with self.app.router.lifespan_context(self.app):
            yield

    @contextlib.asynccontextmanager
    async def client(self, secret: str) -> AsyncIterator[Client]:
        http = httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=self.app),
            headers={"Authorization": f"Bearer {secret}"},
            timeout=30,
        )
        async with http, Client(streamable_http_client(URL, http_client=http)) as client:
            yield client

    def raw(self) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=self.app), timeout=30)


async def call(client, tool, /, **arguments):
    result = await client.call_tool(tool, arguments)
    assert not result.is_error, result.content
    return result.structured_content


async def call_error(client, tool, /, **arguments) -> str:
    result = await client.call_tool(tool, arguments)
    assert result.is_error, result.structured_content
    return result.content[0].text


def error_of(text: str) -> dict:
    """The catalogue payload in a tool error's text (it may follow a short prefix such as `Error executing tool x:`)."""
    import json

    return json.loads(text[text.index("{") :])
