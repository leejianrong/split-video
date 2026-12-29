# 0005: Hosted service

Status: accepted (2026-12-25, Jian). Board cards: SPL-208 (this ADR), epics SPL-E26 to SPL-E32. Builds on [0002](0002-agent-first-hosted-ready.md).

Decisions are recorded below. Nothing here is built or deployed. Design overview: the artifact shared with Jian on 2026-12-23.

## Context

Goal: anyone can upload a recording and edit it in the browser, and their own agents can make the same edits over MCP or the CLI. ADR 0002 already put the engine behind five seams (engine, API, storage, jobs, identity). Hosting means giving each seam a remote implementation. It does not mean a rewrite.

What exists today: `ProjectStore` and `MediaStore` (local disk and in-memory), an in-process job queue, a `Principal` on every request with an optional bearer token, a versioned `/api/v1` with committed OpenAPI, revisioned writes (409 on stale), SSE progress, MCP over stdio, a CLI.

What does not: remote storage, a durable queue and workers, accounts, per-user isolation, MCP over HTTP, remote CLI, upload at scale, operations, billing.

## Decision (proposed)

- **One codebase, two deployment modes.** Local mode stays the default and keeps the sidecar-file rule. Hosted mode swaps implementations behind the same interfaces. No hosted-only engine rules.
- **Storage.** `MediaStore` on an S3-compatible object store (presigned upload, range reads). `ProjectStore` on Postgres; the revision column is the concurrency check. Local projects import and export as the existing sidecar JSON.
- **Jobs.** A durable queue (Postgres-backed to start) and stateless worker containers for ffmpeg, proxies, transcription and analysis, each with CPU, memory and time limits. Same submit, status, cancel, result interface; progress still over SSE.
- **Identity.** Accounts and sessions through a managed identity provider, not hand-rolled auth. Agents get scoped, revocable API keys (and an OAuth device flow for the CLI). Every store call carries the `Principal`; ownership is checked in the stores, not in routes.
- **Agent access.** MCP over streamable HTTP with bearer auth, and `split-video --server URL` for the CLI. Same JSON as local. Agents upload and download through URLs, never bytes through a tool call.
- **Browser.** Direct-to-storage resumable upload, proxies and range or HLS playback for preview, conflict UI on 409 so a browser and an agent can edit one project.
- **Phasing.** MVP is sign-in, upload, edit, render, and MCP with a key, for invited users. Quotas and billing come after real usage data. Public sign-up waits for the abuse controls.

## Decisions (2026-12-23, Jian)

1. **Where it runs: the homelab k3s cluster.** The code sticks to the S3 API, Postgres and containers so it stays movable.
2. **Who first: invite-only beta.**
3. **Spend: no cloud bill, so no cap.** Capacity limits instead: per-user storage quotas, concurrent-render caps per user and overall, a visible queue depth. SPL-209 becomes a capacity model (disk, CPU, home upload bandwidth).
4. **Transcription: CPU workers first**, measured before wider use.
5. **Uploaded content policy:** SPL-210.

6. **Reaching the cluster: a Cloudflare Tunnel**, with sign-in, invite-only accounts and per-key rate limits (no open ports at home). Tunnel providers often cap request body size, so uploads go direct to the object store on its own address, not through the API route; confirm the limit before building the upload path (SPL-228).

Identity provider (decided 2026-12-29): the engine speaks standard OIDC and is provider-agnostic; a self-hosted one on the cluster (Zitadel or Keycloak) is recommended. See [identity](../hosted/identity.md). Backups and a single node mean no availability promise; invitees are told so.

Planning documents from SPL-209 to SPL-211: [capacity model](../hosted/capacity-model.md), [threat model and abuse policy](../hosted/threat-model.md), [MVP scope and milestones](../hosted/mvp-scope.md). Job queue and workers: [workers](../hosted/workers.md). Logs and metrics: [observability](../hosted/observability.md).

## Risks

- Home upload bandwidth and ffmpeg time are the limits; one long render can pin a worker. Quotas and caps first.
- Multi-hour uploads fail often; resumable upload is not optional.
- User videos are private and may be copyrighted or sensitive; deletion and takedown must work before sign-up opens.
- Per-user isolation is a security boundary: cross-user access tests gate every route.

## Out of scope

Collaborative real-time editing (cursors, presence), native apps, an editing marketplace, self-serve enterprise features.
