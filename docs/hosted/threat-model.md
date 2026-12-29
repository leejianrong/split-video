# Hosted threat model and abuse policy (SPL-210)

Scope: the invite-only beta on a homelab k3s node, reached through a Cloudflare Tunnel ([ADR 0005](../adr/0005-hosted-service.md)). Nothing is built yet; "mitigation" is what the design must do, mapped to board cards. Card numbers are SPL-n; "new" cards are proposals at the end.

## Assets

| Asset | Why it matters |
| --- | --- |
| Users' recordings and renders | private, possibly sensitive, possibly copyrighted |
| API keys, sessions, the identity provider | a key is full access to one user's work |
| The node, its LAN, Jian's other homelab services | a breakout reaches the home network |
| Postgres and object store | all user data; also the only copy (no HA) |
| Home uplink and disk | shared, finite ([capacity model](capacity-model.md)) |
| Jian's legal position | hosting others' content from a home address |

## Actors

| Actor | Can | Cannot |
| --- | --- | --- |
| Invited user | upload, edit, render, mint keys for their own projects | see others' data |
| Malicious invitee | the same, with hostile files and a scripted client | bypass quotas if limits are server-side |
| Leaked API key | whatever its scope allows, until revoked | act as another user |
| Agent gone wrong | loops, deletes, floods renders with a valid key | exceed the key's scope and rate limit |
| Outsider reaching the tunnel | hit the public hostname, guess URLs, try credentials | reach the cluster except through the tunnel's routes |

## Threats and mitigations

Priority: P0 before the first invite, P1 before the beta grows, P2 before public sign-up.

| # | Threat | Mitigation | Pri | Cards |
| --- | --- | --- | --- | --- |
| U1 | Malformed media crashes or exploits ffmpeg and the probe (gate built: [upload path](upload-path.md#validation-gate-spl-238)) | ffprobe first, in the worker; reject unknown containers; workers non-root, read-only root, no network, seccomp default, CPU, memory and time limits, pod per job | P0 | SPL-217, new N1, N2 |
| U2 | ffmpeg reads local files or URLs named inside the upload (HLS or concat playlists, `file:` subtitles) | run with `-protocol_whitelist file,pipe` on the single input; refuse playlist-like and image-sequence containers; no network in the pod makes SSRF moot | P0 | new N1, N2 |
| U3 | Huge dimensions, fps, duration or bitrate (decompression bomb), extreme stream counts | caps at upload from the probe: 4096 px, 60 fps, 6 h, 10 GB, few streams; cap on frame-count, not just size | P0 | SPL-214, new N1 |
| U4 | Zip or archive uploads, polyglot files | accept video and audio only, by probe not extension; never unpack archives | P0 | new N1 |
| U5 | Upload fills disk or exhausts bandwidth | per-user quota, global admission at 85% disk, resumable parts abandoned after 24 h | P0 | SPL-215, new N6 |
| X1 | Cross-user read or write (guessed id, missing ownership check) | ownership checked in the stores, not routes; unguessable media ids; presigned URLs short-lived, per object; cross-user test for every route | P0 | SPL-221, SPL-212, SPL-213 |
| X2 | Presigned URL shared or leaked | 15 min expiry for reads, one object and one verb, no listing; object-store bucket private | P0 | SPL-212, SPL-226 |
| K1 | API key leaks (agent transcript, repo, logs) | keys hashed at rest, shown once, prefix visible, scopes (read, edit, render), expiry, revoke; never logged; secret-scanner pattern in log shipping | P0 | SPL-222, SPL-232 |
| K2 | Key used by a runaway agent | per-key rate limit and render cap, usage report, trash for deletes, revisions allow undo ([revisions](../revisions.md)) | P1 | built ([limits](limits.md)), new N7 |
| S1 | A secret visible in an uploaded video is exposed (shared link, logs, our own derived data) | stays private by default; OCR text and scan findings stay in the user's sidecars, masked, never in logs; the existing [redactions](../redactions.md) and [secret scan](../secret-scan.md) are the user's tool; they lower risk, they do not remove it | P1 | SPL-232 (log hygiene), SPL-223 (sharing is view-only by default) |
| C1 | Copyrighted or illegal content | policy below; report address; takedown runs the same day by admin: block the object, revoke shares, keep a hash so it is not re-uploaded; known-bad hashes only, no content scanning in beta (scanner hook, quarantine and reports are built, off by default: [safety](safety.md)) | P1 | SPL-233, new N5 |
| C2 | Illegal content such as CSAM | do not review it; remove, preserve what the law requires, report as the law requires; Jian reads local law before opening beyond friends | P0 for policy, P2 for tooling | SPL-233, SPL-234 |
| R1 | Render or transcription floods starve everyone | per-user and global concurrency, queue cap, per-job timeout, visible queue depth | P0 | SPL-216, SPL-217, built ([limits](limits.md)) |
| R2 | One long upload or download saturates the uplink | per-user download quota, proxies for preview, no original streaming | P1 | SPL-229, SPL-215 |
| T1 | Tunnel exposes more than intended (admin routes, k8s API, Postgres) | tunnel routes only the API and the object-store host; deny by default; admin and metrics on a separate internal listener; no inbound ports at home | P0 | SPL-231, new N3 |
| T2 | Scraping, credential stuffing at the sign-in page | invite-only accounts, Cloudflare WAF rate rule on auth routes, identity provider lockout | P0 | SPL-220, new N3, N4 |
| T3 | Tunnel token stolen | token only in cluster secret; rotate; Cloudflare Access in front of admin | P1 | SPL-231, new N3 |
| T4 | Tunnel body limit breaks uploads or tempts a bypass | multipart parts under the limit; verify the limit (unverified, ~100 MB) | P0 | SPL-228, SPL-214 |
| B1 | Disk failure loses everything (single node) | Postgres daily dump off-box; originals not backed up in beta and invitees are told; restore drill before invites | P0 for Postgres | new N8 |
| B2 | Deleted data remains in backups or derived copies | deletion removes object, proxies, sidecars, DB rows; backups age out in 14 days; stated in the policy | P1 | SPL-215, SPL-234 |
| B3 | A bug or agent deletes a project | 7-day trash (built: [trash](trash.md)); revisions | P1 | new N7 |
| A1 | Invite abused: shared links, account sharing | one account per invite, revocable, admin can suspend and purge | P1 | new N4, new N5 |

## Abuse policy (for invitees)

> This is a private beta run on one person's home server. By using it you agree to the following.
>
> - Upload only video you made or have the right to use. Do not upload anything illegal, or anything that shows other people in a way they would object to.
> - Do not upload files built to break the service, and do not try to read other people's work or probe the service for weaknesses. Report holes to the address you were invited from.
> - Keep your API keys private. Anything done with your key is treated as done by you. Revoke a key if it leaks.
> - Keep to the limits: 50 GB of storage, 1 render at a time. Tools that flood the service will be paused.
> - Your recordings are private to you. The operator can reach them in order to run the service and will not look at them unless needed to stop abuse or respond to a legal request.
> - We remove content that is reported as infringing, usually within a day, and may suspend accounts that break these rules. Delete your project or account at any time; data is gone from the server at once and from backups within 14 days.
> - There is no uptime promise and originals are not backed up. Keep your own copy.

## Proposed new cards

| ID | Card | Epic | Pri |
| --- | --- | --- | --- |
| N1 | Upload validation gate: probe-based allow-list, caps, protocol whitelist, reject playlists | E27 | P0 |
| N2 | Worker pod hardening: non-root, read-only rootfs, seccomp, NetworkPolicy with no egress, namespace isolation | E28 | P0 |
| N3 | Tunnel and edge config: route allow-list, WAF rate rules, Access on admin, origin lockdown | E32 | P0 |
| N4 | Invite system: single-use invite tokens, revoke, one account per invite | E29 | P0 |
| N5 | Admin CLI: suspend user, revoke all keys, purge content, takedown by object hash, audit log | E32 | P0 |
| N6 | Global capacity admission: refuse uploads at disk threshold, queue-depth limit and display | E28 | P1 |
| N7 | Trash and undo for deleted projects and assets (7 days) | E27 | P1 |
| N8 | Backup and restore: Postgres dump off-box, restore drill, documented RPO | E32 | P0 |
| N9 | Measure render and transcription on the real node, update the capacity model | E32 | P1 |

## Prioritised order

1. P0 gate before any invite: SPL-221 with cross-user tests, SPL-222, N4, N1, N2, SPL-217 limits, N3, N5, N8, SPL-215 quota, abuse policy published.
2. P1 in the first month: SPL-227, N6, N7, SPL-233 (hash blocklist), SPL-232 alerts, N9.
3. P2 before public sign-up: SPL-234, content scanning decision, SPL-235 only if money changes hands.
