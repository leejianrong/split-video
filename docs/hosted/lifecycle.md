# Quota, retention, export and deletion (SPL-215, SPL-242)

Hosted mode only. Built and tested on fake data (moto S3, a scratch Postgres); nothing is deployed and nothing here has run against real data. The numbers come from the [capacity model](capacity-model.md). Code: `quota.py`, `upload_guard.py`, `blocklist.py`, `lifecycle.py`, `postgres_lifecycle.py`, `admin.py` and the commands in `admin_cli.py` and `account_cli.py`.

## Storage quota

Each user may store **50 GB** (`SPLIT_VIDEO_QUOTA_STORAGE_BYTES`, a number of bytes; `0` turns it off). Used storage is every byte under the user's prefix of the object store (originals, renders, derived files, upload state) plus the **declared size of unfinished uploads**, which is reserved when the upload starts, so ten parallel uploads cannot together overshoot. It is counted from the store each time, not from a counter, so deleting a file frees room at once and nothing can drift.

It is checked three times for a resumable upload: when it starts (a file the user already has is deduplicated and costs nothing), when part URLs are requested, and again just before the parts are joined (the quota may have been lowered, or another upload may have used the room). Refusal: **413 `quota.storage_exceeded`**, with `details.used`, `details.limit` and `details.requested` in bytes. The same error comes back over MCP and the CLI, since they share `resumable_upload.py`. The bytes themselves go straight to the object store, so a client that never calls `complete` cannot exceed the check by more than the parts it sends before the next call; an abandoned multipart upload is removed by the bucket's lifecycle rule ([storage backends](storage-backends.md)).

Usage is visible where the other usage is: `GET /api/v1/usage`, the MCP `get_usage` tool and `split-video keys usage` carry `storage`: `used_bytes`, `uploading_bytes`, `limit_bytes` (null without a quota), `remaining_bytes`, `percent`.

## Retention

`split-video admin sweep` applies the capacity model's rules. It is a **dry run unless `--execute`** and prints what it would remove (counts, bytes, the first 50 items):

| What | Rule | Notes |
| --- | --- | --- |
| Renders | 30 days after the render job finished | found through the done `render` jobs and the file each wrote (`out_id`); the timeline can render it again. The "user can pin" idea of the capacity model is not built. |
| Derived files (proxies, thumbnails, caches under `.split-video-cache/`) | not written for 30 days | S3 records no reads, so "unused" is approximated by "not rewritten"; they are rebuilt on demand. |
| Accounts closed by their owner | 30 days after closing | the account is purged like `admin purge`. |
| Trash (deleted projects and assets) | 7 days after the delete | see [trash](trash.md); the one rule an owner can also apply early (`trash purge`). |
| Originals | kept while the account is active | |

Run it from a timer once there is somewhere to run it (deployment is not part of this work). Options: `--renders-days N`, `--derived-days N`, `--trash-days N` (default 7). A swept run writes one `retention.sweep` audit entry. The trash rule is built ([trash](trash.md)).

## Closing an account, and export

`POST /api/v1/account/close` with `{"confirm": "<your account id>"}` (browser session only): sessions and keys end now, sign-in says `403 account.closed`, and the sweep deletes the account's data 30 days later. An operator can undo it before then: `split-video admin user reopen ACCOUNT_ID`.

`GET /api/v1/account/export` (read scope; CLI `split-video account export --account ID`, run on the server) is the way out. It returns one JSON: `projects` (each project's sidecar `filename` and its `document`, unchanged, plus its undo `history`: write the documents to those names and any split-video opens them; `split-video db export` writes the same files) and `media` (every original and render with its size and a presigned `url`, valid `expires_in` seconds, at most an hour; ask again for fresh ones). Derived files and upload state are left out. There is no MCP tool for it: it is an account-owner action, not an agent capability.

## Purge and takedown (operators)

Both are CLI only, run on the server, dry runs by default and audited.

- `split-video admin purge ACCOUNT_ID` prints what would go: object count and bytes, project and job rows. Only `--confirm ACCOUNT_ID` (the id repeated exactly; anything else is `admin.confirm_mismatch` and nothing happens) deletes: the account is suspended first, then its objects (and unfinished multipart uploads), its project and job rows, and the account with its keys, sessions and usage. Other accounts are untouched; `S3MediaStore.delete_all` refuses to run on a store without a prefix, so it cannot wipe a bucket. The audit log keeps the ids and counts (`user.purge`).
- `split-video admin takedown SHA256 [--reason T]` lists the accounts that hold a file with that hash. Only `--confirm SHA256` acts: it **blocks the hash first** (`sv_blocked_hashes`), then removes the media, its derived files and its upload records for every user, and aborts unfinished uploads of it. From then on `upload.blocked` (403) refuses a start that announces the hash, and a file whose real SHA-256 is blocked is refused and deleted at the join, so a client that lies about its hash gains nothing. What it does not do: renders made from the file, and project documents that name it, stay (they are the user's own work); remove those with `purge` if the case needs it. A takedown writes a `media.takedown` audit entry.

## Data (migration 7)

`sv_accounts.closed_at` and `sv_blocked_hashes` (`sha256`, `blocked_by`, `blocked_at`, `reason`). No public file format changed.

## Tests

`tests/unit/test_storage_quota.py` (quota at all three points, reservations, dedup, a lowered limit, blocked and lying hashes), `tests/unit/test_lifecycle.py` (purge, takedown, sweep with a moved clock, closure, export with working links, the commands) and `tests/integration/test_hosted_account.py` (export and close over HTTP), all on moto S3 and Postgres; the route matrix lists the two account routes. They are in the CI `hosted-contract` job.
