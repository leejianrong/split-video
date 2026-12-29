# Content safety: scanning, quarantine, reports and takedown (SPL-233)

Hosted mode only. Built and tested on fake data (a Python script stands in for a scanner, moto S3, a scratch Postgres); nothing is deployed, **no scanner is installed** and this repo ships no signatures. Code: `content_scanner.py`, `quarantine.py`, `reports.py`, `postgres_safety.py` (tables in migration 8), `upload_guard.py`, `resumable_upload.py`, `admin.py`, `admin_cli.py`, `report_cli.py`, `editor/report_routes.py`. Threat model rows C1 and C2 ([threat model](threat-model.md)).

## What this is, and is not

The [threat model](threat-model.md) chose "known-bad hashes only, no content scanning in beta". This work adds the hook so that choice can change without code: a scanner interface that does nothing by default. It does not decide to scan, does not pick a scanner, and does not touch the policy for illegal content (C2: do not review it; remove, preserve what the law requires, report as the law requires). That stays a decision for the operator and their lawyer.

## The scanner hook

`ContentScanner.scan(path)` answers `clean`, `infected` or `error`. Two implementations:

- `NoopScanner` (the default): everything is clean. The result is still recorded.
- `CommandScanner`: runs an operator-configured program on the staged file, with a timeout. No shell is involved. Environment: `SPLIT_VIDEO_SCAN_COMMAND` (a command line; `{path}` is replaced by the file, else the file is appended; for example `clamdscan --no-summary {path}`), `SPLIT_VIDEO_SCAN_TIMEOUT` (seconds, default 600), `SPLIT_VIDEO_SCAN_INFECTED_EXIT` (default 1). Exit 0 is clean; the infected code is a match; anything else, a timeout or a program that cannot start is `error`.

It runs in `complete`, on the same staged copy the validation gate used, after the gate and the hash checks and **before the file becomes visible** (the upload is not `complete`, so it cannot be registered, served or downloaded). The result is written into the upload's record (`scan`: `verdict`, `scanner`, `detail`, `at`; the detail is the scanner's first line, never file content).

| Verdict | What happens |
|---|---|
| clean | the upload completes as before |
| infected | the file is copied to `.split-video-quarantine/<upload_id>/<name>` in the owner's area, the original and the upload record are deleted, a row goes into `sv_quarantine`, and the caller gets 422 `upload.quarantined`. The hash is not blocked automatically (a false positive would block everyone): use a takedown if it is really bad. |
| error | fail closed: the file is deleted and the caller gets 503 `upload.scan_unavailable` and may retry. An outage never lets unscanned files in. |

A held copy is never served: the media route, the download route and asset registration answer as for a missing file for ids in the service's own areas (`service_areas.py`), the export leaves them out and the library never lists dot directories. It still counts against the owner's storage until the operator deletes it.

Operator commands (JSON, audit logged, run on the server):

- `split-video admin quarantine list [--status held|deleted|all]`
- `split-video admin quarantine delete ID [--confirm ID]`: a dry run unless the id is repeated; then it deletes the bytes (`quarantine.delete` audit entry).

There is no "release" command: if a match was wrong, the owner uploads the file again after the operator has fixed the scanner.

## Reports

A report is `{reason, sha256?, media_id?, details}` with `reason` one of `copyright`, `illegal`, `abuse`, `other` and details at most 2000 characters; it needs a hash, a `media_id` (its hash is looked up in the reporter's own upload records) or words. It is stored in `sv_reports` with a status: `open`, `resolved` or `dismissed`.

| Door | Command |
|---|---|
| HTTP | `POST /api/v1/reports`, and `GET /api/v1/reports` for your own reports (write scope to file, read to list) |
| MCP | `report_content` |
| CLI (on the server) | `split-video abuse-report create --account ID ...` |

All three return the same JSON (`id`, `status`, `reason`, `details`, `sha256`, `media_id`, `created_at`). Filing is rate limited per account, separately from the general request limits: five at once and then one a minute (`reports_rpm`, `reports_burst` in [limits](limits.md)); invalid reports count, so a script cannot probe the validation for free.

**There is no public report route.** The threat model's "report address" is an email address for strangers, and nothing in the service is public yet (shared links, SPL-223, are not built), so a stranger has no content to name. When public sharing is built it needs a rate limited public form by address (the existing per-address bucket) and that is a new decision; until then an emailed complaint is recorded by the operator with `admin report add`.

## The operator's side

All of it is on the server, dry run first where it destroys data, and every step writes an audit entry (actor, action, target):

- `split-video admin report list [--status open|resolved|dismissed|all]`: newest first, with the reporter.
- `split-video admin report add --reason R [--sha256 H] [--details T]`: record a complaint that came by email (`report.add`).
- `split-video admin report resolve ID --action dismiss [--note T]`: close it (`report.resolve`).
- `split-video admin report resolve ID --action takedown [--confirm HASH] [--note T]`: the [SPL-242 takedown](lifecycle.md#purge-and-takedown-operators) of the report's hash. Without `--confirm` it prints the takedown plan (which accounts hold it, how many objects and bytes) and changes nothing. With the hash repeated it blocks the hash, removes the media for every user (`media.takedown` audit entry) and marks the report `resolved` (`report.resolve`). A report with no hash is `report.no_content_hash`: add the hash first.

The abuse policy in the threat model says reported content is removed "usually within a day"; nothing here sends mail or pages anyone, so the operator must look at `report list`. Deploying an alert on new open reports belongs with the deployment work.

## Tests

`tests/unit/test_content_safety.py` (scanner verdicts, timeout and missing program, quarantine and the doors that refuse it, scanner failure, reports and their limit, the admin steps and audit entries, the commands), `tests/integration/test_hosted_reports.py` (HTTP and MCP, parity, rate limit, scopes), and the route matrix in `tests/integration/test_tenant_isolation.py`. The first runs in the CI `hosted-contract` job.
