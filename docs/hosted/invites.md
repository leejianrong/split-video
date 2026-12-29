# Invites, admin and the audit log (SPL-241, SPL-242)

Sign-up on a hosted deployment is closed unless something admits the person. Invites are that something: single-use codes an operator hands out. Nothing here is deployed (ADR 0005); it is built and tested against a fake identity provider and a scratch Postgres.

## How a person gets in

1. An operator creates an invite: `split-video admin invite create` (on the server) or `POST /api/v1/admin/invites` (an admin's browser session). The code looks like `svi_...`; it is shown once and only its SHA-256 is stored.
2. The operator sends the code to the person over any channel.
3. The sign-in screen asks `GET /api/v1/auth/config`. When it answers `{"signup": "invite"}` the screen shows an **Invite code** field; the button then submits a form (`POST /api/v1/auth/login`, fields `invite` and `return_to`) instead of following a link.
4. The server seals the code into the login-flow cookie (`sv_login`: signed, HttpOnly, Secure, 10 minutes, scoped to `/api/v1/auth`) and redirects (303) to the identity provider. The code is never in a URL, so it is in no access log, no `Referer` and no browser history; a code in the query string of `GET /auth/login` is not read at all.
5. On the callback, if the provider vouches for the person and they have no account yet, the gate spends the invite and creates the account. A person who already has an account signs in as always and the code stays unspent.

An invite works **once**, until it **expires** (7 days by default, 1 to 90), unless **revoked**. It may be **bound to an email**: then only a person whose provider-verified email matches (case-insensitive) can use it. Spending is one atomic `UPDATE ... WHERE` (unused, unrevoked, unexpired, email matches), so two people racing on one code cannot both get in. A bad code is always `403 invite.invalid`, whichever of those reasons applies, so a wrong guess teaches nothing; the per-address limit on the sign-in routes ([limits](limits.md)) and 144 bits of randomness do the rest.

The gate is `InviteGate` (`invites.py`) wrapped around the deployment's own gate (`SPLIT_VIDEO_SIGNUP_EMAILS`, `SPLIT_VIDEO_SIGNUP=open`): whoever that admits needs no code. `GET /auth/config` reports `invite` whenever the invite gate is there, `open` for open sign-up without it, and `closed` otherwise.

## The admin flag

An account is an administrator when its `admin` column is true. The flag is set **only** by `split-video admin user make-admin ACCOUNT_ID` (and cleared by `remove-admin`), run on the server with database access: no HTTP route, MCP tool or API key can set it. To bootstrap, sign in once so the account exists, find its id with `admin user list`, and run `make-admin`.

The admin HTTP routes are the three the invite screen needs, and they need a browser **session** of an admin (a key never qualifies, whatever its scopes): `POST /admin/invites`, `GET /admin/invites`, `DELETE /admin/invites/{invite_id}`. Anyone else gets `403 admin.required`. They are classified `ADMIN` in the route matrix (`tests/integration/test_tenant_isolation.py`), which fails if one stops refusing a non-admin.

## Commands

All of `split-video admin` run on the server, read `SPLIT_VIDEO_DATABASE_URL`, print JSON (errors as the catalogue's payload, exit 1) and write one audit entry each. `--actor` overrides the audit actor (default `cli:<your OS user>`).

| Command | Does |
| --- | --- |
| `invite create [--email E] [--days N] [--note T]` | Creates an invite; the JSON has the `code`, shown once. |
| `invite list` | Every invite with its `status` (`open`, `used`, `expired`, `revoked`), never the code. |
| `invite revoke ID` | Revokes (a used invite stays `used`). |
| `user list [--limit N] [--offset N]` | Accounts, newest first, with `suspended` and `admin`. |
| `user suspend ID [--reason T]` / `user unsuspend ID` | See below. |
| `user make-admin ID` / `user remove-admin ID` | The admin flag. |
| `keys revoke --user ID` | Revokes every API key of the account; returns how many. |
| `user reopen ID` | Undoes an account closure. |
| `audit [--limit N] [--action A] [--target T]` | The audit log, newest first. |

The data commands, `purge`, `takedown` and `sweep`, are dry runs by default: see [quota, retention and deletion](lifecycle.md).

## Suspension

A suspended account (`sv_accounts.disabled`) is refused with **`403 account.suspended`** on every `/api/v1` route (cookie or key), on `/mcp`, and at sign-in. Its sessions and keys are kept but never accepted, so the person sees why instead of a bare sign-in and the keys work again when the suspension is lifted. The check is in `IdentityService`, where a genuine credential is resolved, so a route added later cannot forget it. To end a key for good, revoke it (`keys revoke`). The web app shows "This account is suspended" on its sign-in screen.

## The audit log

`sv_audit_log` records `at`, `actor` (an admin account id, or `cli:<os user>`), `action` (`invite.create`, `invite.revoke`, `user.suspend`, `user.unsuspend`, `user.make_admin`, `user.remove_admin`, `keys.revoke`, and the data actions) and `target` (an account id, invite id or content hash), plus a `details` object (counts, a reason; never a code, key or file content). It is append-only: the application has no update or delete, and a trigger makes the database refuse `UPDATE` and `DELETE` for every client (`TRUNCATE` and dropping the table remain, as for any owner). It outlives the accounts it names, since it holds ids as text, not foreign keys.

## Data (migration 6)

`split-video db migrate` adds `sv_accounts.admin`, `sv_invites` (`id`, `token_hash` unique, `prefix`, `email`, `note`, `created_by`, `created_at`, `expires_at`, `used_at`, `used_by`, `revoked_at`) and `sv_audit_log` with its trigger. No public file format changed.

## Tests

`tests/unit/test_invites.py` (single use, expiry, revoke, email binding, hashing, the racing sign-ups; memory and Postgres), `tests/unit/test_admin_cli.py` (the commands and the append-only trigger on Postgres), `tests/integration/test_hosted_invites.py` (the whole flow through the fake provider, the admin routes, suspension over HTTP and MCP) and the route matrix. The Postgres ones are in the CI `hosted-contract` job.
