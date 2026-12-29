# Sharing a project by link (hosted mode)

Card SPL-223 ([ADR 0005](../adr/0005-hosted-service.md)). An owner opens one timeline project to someone without an account, for a while, read-only or with edits. Local mode has no accounts, so the routes answer 501 `auth.not_configured` there.

## What a link is

| | |
| --- | --- |
| Role | `view` (look at the timeline and play the recordings it uses) or `edit` (also the project's revisioned writes) |
| Lifetime | 1 to 90 days, default 7; at most 20 active links per project |
| Token | `svs_` plus 24 random bytes, shown once in the creation answer. The database keeps its SHA-256 and the first 8 characters (`prefix`) for the list, like API keys and invites |
| Ends | when it expires, when the owner revokes it, or when its owner is suspended or closed (reopening the account makes unexpired links work again) |

Links open **named timeline projects** (`compose new`, agents, MCP). The browser editor's own per-recording timeline is not shareable yet; the dialog lists your named projects.

## Owner: HTTP, MCP and CLI return the same JSON

| HTTP | MCP tool | CLI (`split-video --server URL`, or after `login`) |
| --- | --- | --- |
| `POST /api/v1/compose/projects/{name}/shares` `{role, expires_in_days}` | `create_share` | `share create NAME --role view\|edit --days 7` |
| `GET /api/v1/compose/projects/{name}/shares` | `list_shares` | `share list NAME` |
| `DELETE /api/v1/compose/projects/{name}/shares/{share_id}` | `revoke_share` | `share revoke NAME ID` |

Creation returns `{id, project, role, prefix, status, created_at, expires_at, revoked_at, token}`; the list has the same without `token`. Another account's project or link id is 404. Creating and revoking need the `write` scope, listing `read`. Errors: `share.invalid` (422), `share.not_found` (404).

## Link holder

The browser opens `/app/#/s/<token>`. The token is in the URL **fragment**, which a browser never sends to a server, so it is in no access log, proxy log or `Referer`. The app reads it and sends `Authorization: Bearer svs_...` on the four routes below. A holder needs no sign-up and never calls `/auth/*`.

| Route | Role | Answer |
| --- | --- | --- |
| `GET /api/v1/share/project` | view, edit | `{role, project}`; `project` is the usual `ProjectOut` with its `revision` |
| `POST /api/v1/share/ops` | edit | an edit-ops document, the same engine and answer as `POST /compose/projects/{name}/ops`; `If-Match` is checked and a stale revision is 409 `revision_conflict` |
| `GET /api/v1/share/assets/{asset_id}/proxy/url` | view, edit | a presigned URL for the proxy of a recording the project uses (15 minutes, that one object). Any other asset is 404 |

An edit link may rearrange, trim and restyle, but `add_clip` is refused (403 `share.op_not_allowed`): it would let the holder pull the owner's other recordings into the project and then play them. Undo, redo, render, export and downloads are not offered to links.

## Where it is enforced

- `AuthMiddleware` (`editor/auth.py`), before routing: a share credential may only reach paths under `/api/v1/share/`, and no other credential may. Everything else, including every owner route, trash, keys, admin and account, is 403 `share_scope` for a link, so a route added later is closed to links by default. A `view` link has only the `read` scope, so `POST /share/ops` is 403 `insufficient_scope` for it.
- The link's `Principal` carries the owner's id (so it reads the owner's stores) and one project name; the `/share/*` routes take the project from the principal, never from the request. No route can name another project.
- `tests/integration/test_tenant_isolation.py` classifies the share routes (`SHARE`) and the two owner routes; `tests/integration/test_share_links.py` sends a link to every other route in the OpenAPI schema and expects 403, and covers wrong role, expiry, revocation, a suspended or closed owner, another account, a session or key on a share route, revisions and MCP.
- Rate limits: a link's requests are charged to the link (`share:<id>`), not to the owner's account.

## Data

Migration 10 adds `sv_shares` (`id`, `token_hash` unique, `prefix`, `owner`, `project`, `role`, `created_at`, `expires_at`, `revoked_at`). No public file format changed.

## Not built

- Log scrubbing: the token is never in a URL, but it is in the `Authorization` header. The observability scrubber (PR #311) should redact `svs_` tokens as it does `svk_` keys; add the pattern once that PR is merged.
- Sharing a recording's own timeline from the browser editor, and downloads of renders by link.
- A sweep of expired link rows (they are small and refused on use).
