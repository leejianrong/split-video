# Identity: accounts and sessions (hosted mode)

Cards SPL-220 (this page), SPL-221 and SPL-222 ([ADR 0005](../adr/0005-hosted-service.md)). Local mode is unchanged: no sign-in, one `local` principal, and every `/api/v1/auth/*` route answers `501 auth.not_configured`. Install the libraries with `pip install 'split-video[hosted]'` (adds PyJWT with `cryptography`).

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
- The session token is 256 random bits in the cookie; the database keeps only its SHA-256. Sessions last 14 days. A failed or stale attempt is `400 auth.login_failed`; a person without an account on a closed deployment is `403 auth.signup_closed`; a disabled account is `403 auth.account_disabled`.

## Using a session from a browser

`GET /api/v1/auth/session` returns the account, the credential kind and, for a session, a `csrf_token`. The app sends it as `X-CSRF-Token` on every request that is not `GET`/`HEAD`/`OPTIONS`; a missing or wrong token is `403` `{"error": "csrf"}`. If the request carries an `Origin` header it must be the deployment's own origin (from the redirect URI), or it is refused too. `SameSite=Lax` is the first line of defence and these two checks the second. Requests that authenticate with a bearer API key (SPL-222) carry no ambient credential and are exempt. `POST /api/v1/auth/logout` ends the session and clears the cookie.

All of this is enforced in `AuthMiddleware` (`editor/auth.py`) before routing, so a route added later cannot skip it. `PUBLIC_PATHS` is the whole list of routes reachable without credentials: `/api/v1/auth/login` and `/api/v1/auth/callback`.

## Data (migration 3)

`split-video db migrate` adds `sv_accounts` (`id`, `issuer`, `subject`, unique together, `email`, `name`, `disabled`) and `sv_sessions` (`token_hash`, `account_id`, `csrf_token`, `expires_at`). Expired sessions are deleted whenever a new one is written. No public file format changed.

## Not built here

Per-user isolation of the stores (SPL-221), API keys and the device flow (SPL-222), MCP bearer wiring (SPL-224), invitations (SPL-241), the admin CLI (suspend, purge: threat-model N5) and a sign-in screen in the frontend.
