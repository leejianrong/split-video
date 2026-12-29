# Hosted MVP scope and milestones (SPL-211)

The smallest slice that is useful to an invited user: **sign in, upload, edit, render, and use the same project from an agent over MCP with a key.** Runs on the homelab k3s node behind a Cloudflare Tunnel ([ADR 0005](../adr/0005-hosted-service.md)). Numbers and limits: [capacity model](capacity-model.md). Risks: [threat model](threat-model.md).

## In

| Capability | Cards |
| --- | --- |
| Invite-only sign-in, sessions, one account per invite | SPL-220 (plus invite gate, new card) |
| Per-user isolation with cross-user tests | SPL-221 |
| Upload up to the limits, resumable, direct to object store | SPL-212, SPL-214, SPL-228 |
| Projects in Postgres, revisions as the concurrency check | SPL-213 |
| Browser edit with proxy preview over range reads | SPL-229 (range reads only) |
| Render in a worker container with limits, progress over SSE | SPL-216, SPL-217, SPL-219 |
| MCP over HTTP with a scoped, revocable API key; URL upload and download | SPL-222, SPL-224, SPL-226 |
| Quota, per-key rate limit, queue depth cap | SPL-215 (quota, retention, export and deletion: built, see [lifecycle](lifecycle.md)), rate limit: [limits](limits.md) |
| Staging and production deployment, logs, disk alert | SPL-231, SPL-232 (minimum) |
| Abuse policy, admin takedown and delete | SPL-233 (minimum), threat model |

## Explicitly out of the MVP

| Out | Card | Comes back when |
| --- | --- | --- |
| Transcription and analysis workers | SPL-218 | built and tested ([workers](workers.md)); running them needs the deployment cards (SPL-231) and a model on the worker, so it is not live |
| Remote CLI | SPL-225 | built and tested (`--server`, [cli](../cli.md#against-a-hosted-server---server)); needs a deployed server to be of use |
| Sharing by link | SPL-223 | after isolation tests have run for a while |
| Conflict UI in the browser | SPL-230 | the server already returns 409; the browser shows a plain "reload" error until then |
| HLS, adaptive streaming | SPL-229 (rest) | proxies over range reads are enough for 10 to 20 users |
| Billing, plans, usage metering | SPL-235 | no spend, so no billing; revisit with real usage |
| Public sign-up, full privacy and terms flow, malware scanning | SPL-233, SPL-234 (rest; drafts of the [privacy notice](privacy.md) and [terms](terms.md) exist, for legal review) | gate for opening sign-up |
| Multi-node, HA, backups of originals | | see "when to scale out" in the capacity model |
| Real-time collaboration, native apps | | ADR 0005 out of scope |

## Milestone order

Epics: E27 storage and data, E28 workers and jobs, E29 identity, E30 remote agent access, E31 browser at scale, E32 operations, safety and billing. M1 and M3 are independent and can run in parallel (two agents at most).

| M | Goal | Cards | Depends on | Jian decides or approves |
| --- | --- | --- | --- | --- |
| M0 | Plans agreed | SPL-209, 210, 211 | none | approve these three docs; confirm disk size, uplink speed and ISP cap; choose the **identity provider** (needed before M3) |
| M1 | Data plane, E27 | SPL-212, SPL-213 (parallel), then SPL-214 | M0 | approve a **staging** namespace on k3s; create object-store and Postgres credentials in `dopbase` (never in chat) |
| M2 | Workers, E28 | SPL-216, then SPL-217 and SPL-219 | 212, 213 | approve the CPU and RAM limits for worker pods |
| M3 | Identity, E29 | SPL-220 (with invite gate), SPL-221, SPL-222 | identity provider decision; 213 for isolation tests | the provider choice and its secrets; the invitee list |
| M4 | Browser, E31 | SPL-228, SPL-229 (range reads) | 212, 214, 220 | confirm the Tunnel body limit, which sets the part size |
| M5 | Agent access, E30 | SPL-224, SPL-226, SPL-227 (rate limit) | 222, 214 | none beyond the key scope list |
| M6 | Gate to invite, E27 and E32 | SPL-215 (quota, retention), SPL-232 (minimum), SPL-233 (minimum), SPL-231 (production) | M1 to M5; threat-model cards below | **production deploy**; **Cloudflare Tunnel token**; approve the abuse policy text; send the first invites |
| M7 | Fast follow | SPL-218, then SPL-225, SPL-230, SPL-223 | M6 plus a week of real use | which of these first, from what invitees ask for |

## Card dependencies

```
212 MediaStore ──┬─> 214 upload ─> 228 browser upload ─> 229 preview
                 ├─> 217 workers
213 ProjectStore ┼─> 216 queue ─> 217 workers ─> 219 SSE, 218 transcription
                 └─> 221 isolation
220 identity ─> 221 isolation ─> 222 API keys ─> 224 MCP HTTP ─> 226 URLs, 225 CLI
                                       └─> 227 rate limits
215 quotas needs 213 and 220; 231 deploy needs images from 212 to 224; 233 and 234 gate public sign-up
```

Nothing here is deployed or built; no card has started. Each production step (M6) waits for Jian's approval, per `CLAUDE.md`.
