# Identity: accounts and sessions (hosted mode)

Cards SPL-220 (sessions), SPL-222 (keys and device flow) and SPL-221 (isolation) ([ADR 0005](../adr/0005-hosted-service.md)). Local mode is unchanged: no sign-in, one `local` principal, and every `/api/v1/auth/*` route answers `501 auth.not_configured`. Install the libraries with `pip install 'split-video[hosted]'` (adds PyJWT with `cryptography`).

## What the engine does and what it leaves to a provider

The engine is an OpenID Connect relying party. It never sees a password. A person signs in at an identity provider; the engine checks the provider's signed id token and keeps a session. It speaks only the standard: authorization code with PKCE, the discovery document, and id tokens validated against the provider's JWKS. Nothing in it is specific to one product.

| Provider | Notes |
| --- | --- |
| Zitadel (self-hosted) | Recommended for the k3s cluster. Create a Web application with the code flow and PKCE, add the callback URL below. Issuer is the instance URL. |
| Keycloak (self-hosted) | Create a client in a realm, "Standard flow" on, "Client authentication" on or off (PKCE S256 is sent either way), valid redirect URI = the callback URL. Issuer is `https://HOST/realms/REALM`. |
| Authentik, a hosted provider | Anything that publishes `/.well-known/openid-configuration` and signs id tokens with RS/PS/ES/EdDSA keys. |

Nothing is deployed by this repository. Whichever provider runs, enforce its own protections (lockout, MFA, rate limits on its login page); the engine adds nothing there.

## Configuration

All from the environment, never from arguments. Secrets come from the cluster's secret store.

| Variable | Meaning |
| --- | --- |
| `SPLIT_VIDEO_OIDC_ISSUER` | Issuer URL (https, or http on loopback). Its discovery document must name exactly this issuer. |
| `SPLIT_VIDEO_OIDC_CLIENT_ID` | The client id registered at the provider. |
| `SPLIT_VIDEO_OIDC_REDIRECT_URI` | `https://<public host>/api/v1/auth/callback`. Its scheme and host also define the origin trusted for changes (below), and `http` switches the cookie to its non-`__Host-` form for development. |
| `SPLIT_VIDEO_OIDC_CLIENT_SECRET` | Optional. Without it the client is public and PKCE alone protects the code. |
| `SPLIT_VIDEO_OIDC_SCOPES` | Optional, default `openid email profile`; must contain `openid`. |
| `SPLIT_VIDEO_SESSION_SECRET` | At least 32 random characters. Signs the short-lived login-flow cookie. |
| `SPLIT_VIDEO_SIGNUP_EMAILS` | Comma-separated emails allowed to create an account (the provider must say the email is verified). |
| `SPLIT_VIDEO_SIGNUP` | `open` admits everyone the provider vouches for. Use it only when the provider itself is invite-only. |

With neither sign-up variable set, the deployment is **closed**: people who already have an account can sign in; nobody new can.

## Sign-up gate (where invites plug in)

`accounts.SignupGate.admits(claims)` is the single decision point for creating an account. The shipped gates are `ClosedSignup` (default), `EmailAllowList` and `OpenSignup`. The invite system (SPL-241) is a gate that checks a single-use invitation: implement `admits`, pass it to `IdentityService`, nothing else changes. An existing account never goes through the gate, so revoking an invitation later does not lock out an account; use `IdentityService.disable(account_id)` for that (it ends the account's sessions at once and refuses it from then on).

## Sign-in flow

```
browser                    split-video API                           provider
GET /api/v1/auth/login ──> state, nonce, PKCE verifier into a
                           signed 10-minute cookie (sv_login) ─302─> /authorize?code_challenge=...
                                                                      sign in
GET /api/v1/auth/callback?code&state <─────────────────────────────── redirect
   cookie state must equal ?state ── POST /token (code + verifier) ─> id token
   verify signature, iss, aud, exp, iat, nonce
   find or create the account (the sign-up gate runs only for a new one)
<── 302 to the app, Set-Cookie: __Host-sv_session (Secure, HttpOnly, SameSite=Lax, Path=/)
```

- An id token is accepted only when it is signed with an asymmetric algorithm (`none` and `HS*` are refused, which also closes the key-confusion attack), by a key the provider publishes (the JWKS is refetched at most every 30 s when a `kid` is unknown, so rotation works), and `iss`, `aud` (with `azp` when there are several), `exp`, `iat`, `sub` and this login's `nonce` all check out.
- An account is the pair issuer + subject, never the email, which can change at the provider. Its random `id` is the principal id and the tenant everywhere else.
- `return_to` is accepted only as a path on this server (`/...`, not `//`, no backslash, no scheme).
- The session token is 256 random bits in the cookie; the database keeps only its SHA-256. Sessions last 14 days. A failed or stale attempt is `400 auth.login_failed`; a person without an account on a closed deployment is `403 auth.signup_closed`; a suspended account is `403 account.suspended`, on every route and MCP call ([invites and admin](invites.md)).

## Using a session from a browser

`GET /api/v1/auth/session` returns the account, the credential kind and, for a session, a `csrf_token`. The app sends it as `X-CSRF-Token` on every request that is not `GET`/`HEAD`/`OPTIONS`; a missing or wrong token is `403` `{"error": "csrf"}`. If the request carries an `Origin` header it must be the deployment's own origin (from the redirect URI), or it is refused too. `SameSite=Lax` is the first line of defence and these two checks the second. Requests that authenticate with a bearer API key carry no ambient credential and are exempt. `POST /api/v1/auth/logout` ends the session and clears the cookie.

All of this is enforced in `AuthMiddleware` (`editor/auth.py`) before routing, so a route added later cannot skip it. `PUBLIC_PATHS` is the whole list of routes reachable without credentials: sign-in (`/auth/login`, `/auth/callback`) and the device flow (`/auth/device`, `/auth/device/code`, `/auth/device/token`).

## API keys for agents (SPL-222)

An agent sends `Authorization: Bearer svk_...`. A key is made in the browser (a key cannot mint, list or revoke keys, so a leaked key cannot spread): `POST /api/v1/auth/keys` with `{name, scopes, expires_in_days}`, `GET /api/v1/auth/keys`, `DELETE /api/v1/auth/keys/{id}`. The secret is in the creation response only; the database keeps its SHA-256, the first 12 characters for display (`prefix`), the scopes, the expiry (always set, 1 to 365 days, default 90), `last_used_at` (written at most once a minute) and `revoked_at`. At most 50 active keys per account. Revoking, expiry and disabling the account take effect on the next request. A bearer header that is not a valid key is a plain 401: it never falls back to a cookie.

| Scope | Lets the key |
| --- | --- |
| `read` | any `GET`, including the media bytes and the event stream |
| `write` | any change except starting a render or an export |
| `render` | start a render or an export (`POST /compose/export`, `/compose/render-queue`, `/compose/projects/{name}/render`, `/assets/{id}/split`, `/assets/{id}/highlights-video`) |

The scopes do not include each other: a key that renders and edits has `write render`, one that only looks has `read`. The check is in `AuthMiddleware` (`required_scope`), by method and path, so it covers every route. A key may always revoke itself (`POST /auth/logout`). The same resolution, `IdentityService.principal_for_key(secret)`, is what the MCP server calls (`mcp_hosted.py`, [agents](agents.md)), so both doors give the same `Principal`.

## `split-video login` (OAuth device flow, RFC 8628)

```bash
split-video login --server https://edit.example.com            # prints a URL and a code, opens the browser
split-video logout --server https://edit.example.com           # revokes the key on the server, forgets it locally
```

`POST /api/v1/auth/device/code` (form fields `scope`, `client_name`) returns `device_code`, `user_code` (`BCDF-GHJK`, no vowels), `verification_uri`, `verification_uri_complete`, `expires_in` (600 s) and `interval` (5 s). The person opens `/api/v1/auth/device` (a small page: it needs a session, so it sends them through sign-in first) and approves or denies the code, with the usual CSRF token. The CLI polls `POST /api/v1/auth/device/token` with `grant_type=urn:ietf:params:oauth:grant-type:device_code`: 400 `authorization_pending` while waiting, `slow_down` (5 s added) when it polls too fast, `access_denied`, `expired_token`, `invalid_grant`, and on approval 200 with the key as `access_token`, once (the code is spent atomically, so two pollers cannot both get one). The key belongs to whoever approved, has the requested scopes and a 90-day expiry. `login` stores it in `$SPLIT_VIDEO_CONFIG_DIR` (else `~/.config/split-video`) as `credentials.json`, mode 0600, and never prints it. The other CLI commands do not use it yet (the remote CLI is SPL-225).

Device codes are secrets only the CLI holds; the user code is short because a person reads it, so it is only useful to someone who is signed in, and approving the wrong one is the phishing case RFC 8628 describes: the page shows the account and says to approve only a code your own terminal displays. The public device routes are rate limited per client address in the app ([limits](limits.md)); a Cloudflare WAF rule in front is still worth adding.

## Per-user isolation (SPL-221)

The signed-in account's id is the **tenant**. Nothing downstream is handed an owner to check; each user simply gets their own stores:

| What | Scoped by |
| --- | --- |
| Projects | `PostgresProjectStore(pool, tenant)`: every query carries `tenant = <account id>`, so another user's project name is "not found" |
| Media, uploads, proxies, caches | `S3MediaStore` under the prefix `<SPLIT_VIDEO_S3_PREFIX>/<account id>/`; upload state, the content-hash dedup index and presigned URLs all live under it, so identical bytes from two users are two objects and dedup never reveals or reuses another user's file |
| Jobs | The API process's `PostgresJobQueue(pool, None)` files each job under its `owner` (the caller) as the tenant, which is what the worker builds that job's stores from, and the routes and the SSE bus show a caller only jobs they own (`identity.can_see_job`). This is the one boundary that is a check at the route layer plus the tenant column, not a physically separate store |
| API keys | Every key query names the owning account; another account's key id is unknown (404) |
| Sessions | The cookie names a session row, which names one account |

`TenantStoreProvider` (`store_provider.py`) builds and caches the pair per principal id, and `create_hosted_app` (`hosted_app.py`, `split-video hosted`) is the one place that assembles Postgres, the object store, the durable queue and the identity. Other users' resources are **404, never 403**, so ids cannot be probed for existence. In-memory per-process state in the app (open-project caches, idempotency keys, preview chunks) is keyed by principal id as well.

`tests/integration/test_tenant_isolation.py` is the gate for every route: it lists every path under `/api/v1` as public, account, static, stream or tenant data, and fails when a route is in none of them, so a new route cannot ship unclassified. Every tenant route is then called as a second user with the first user's ids (asset, project, job, upload, media path, key) and must answer 404 (or 400/422 for an invalid request, or a normal answer about the caller's own data for the few routes that name nothing); nothing may carry the owner's data. The same file proves that no route answers without credentials, that a read-only key cannot change anything on any route, and that each render route needs `render`. `test_tenant_isolation_backends.py` repeats the boundary on moto S3, Postgres and the assembled app: another user's upload id is 404 on all four upload routes, identical bytes are not deduplicated across users, and job rows carry their owner as tenant.

Known limits: the app's per-process caches are keyed by principal but are in memory (a restart drops them); the event bus watches one project store, so project events (not job events) are not delivered per user yet; transcription, analysis, scenes, on-screen text, silence splits and waveforms run as worker jobs ([workers](workers.md)); only `library_scan` and `preview_range` still hold closures and fail with a job error on the durable queue; an admin who reads the database sees everything (operator trust, threat model).

## Data (migrations 3 and 4)

`split-video db migrate` adds `sv_accounts` (`id`, `issuer`, `subject`, unique together, `email`, `name`, `disabled`) and `sv_sessions` (`token_hash`, `account_id`, `csrf_token`, `expires_at`) in migration 3, then `sv_api_keys` and `sv_device_grants` in migration 4. Expired sessions and old device grants are deleted whenever a new one is written. No public file format changed.

## Not built here

`split-video hosted` is the entry point but nothing is deployed from here; the remote CLI (SPL-225). Invitations and the admin CLI are in [invites](invites.md).
