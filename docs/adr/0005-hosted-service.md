# 0005: Hosted service

Status: proposed (2026-12-23). Board cards: SPL-208 (this ADR), epics SPL-E26 to SPL-E32. Builds on [0002](0002-agent-first-hosted-ready.md).

Open decisions for Jian are marked **Decide**. Nothing here is built, deployed or paid for.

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

## Decide

1. **Cloud and region.** Recommendation: whichever provider Jian already has an account with; keep the code to S3, Postgres and containers so it stays movable.
2. **Who first.** Invite-only beta for friends and a few creators, or open sign-up. Recommendation: invite-only.
3. **Spend ceiling.** Storage, egress and compute are the cost; SPL-209 estimates it per hour of video. Recommendation: set a monthly cap and hard per-user quotas before anyone outside uploads.
4. **Transcription.** Run it on our workers (GPU cost) or call a paid API. Recommendation: CPU workers first, measure.
5. **Uploaded content policy.** Streams contain screens, tokens and faces. Redaction (SPL-E23) exists; what we scan for, keep and delete is SPL-210.

## Risks

- Egress and ffmpeg time dominate cost; one long render can pin a worker. Limits and quotas first.
- Multi-hour uploads fail often; resumable upload is not optional.
- User videos are private and may be copyrighted or sensitive; deletion and takedown must work before sign-up opens.
- Per-user isolation is a security boundary: cross-user access tests gate every route.

## Out of scope

Collaborative real-time editing (cursors, presence), native apps, an editing marketplace, self-serve enterprise features.
