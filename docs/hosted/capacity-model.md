# Hosted capacity model (SPL-209)

Planning numbers for the invite-only beta on one homelab k3s node ([ADR 0005](../adr/0005-hosted-service.md)). No cloud bill, so the limits are disk, CPU and home upload bandwidth. **Everything marked (est.) is an estimate; "measured" means a number from this repo or from a run on this machine on 2026-12-25.**

## Assumptions

| Assumption | Value | Basis |
| --- | --- | --- |
| Node | 16 threads, 32 GB RAM, 2 TB usable disk (est.) | this dev box has 16 threads and 31 GB; disk for the node is a guess, Jian to confirm |
| Source video | 1080p, 5 to 15 Mbps (OBS, phone, screen), typical 8 Mbps | est.; 4K or high-bitrate camera files are 3x or more |
| Home link | 50 Mbps up, 500 Mbps down (est.) | Jian to confirm; the model scales linearly |
| Beta size | 10 to 20 invitees, 1 to 3 active at once | ADR 0005 |
| Node is not shared | the worker pool owns the node | this box is shared by about 25 agents, so timings below are a floor on a busy day, not a ceiling |

## Disk per hour of source video

| Item | Size per source hour | Basis |
| --- | --- | --- |
| Original | 2.2 to 6.8 GB, typical 3.6 GB (5 / 15 / 8 Mbps) | arithmetic; the dominant cost |
| Proxy (640 px, 15 fps, crf 28, 64 kbps mono) | 0.1 to 0.5 GB | measured 0.095 GB/h on a synthetic low-motion clip; real footage is higher (est.) |
| Thumbnail strip (one JPEG sprite, at most 240 tiles) | under 1 MB | `proxy.py` `MAX_TILES`; measured 28 KB for 15 tiles |
| Waveform and analysis sidecars (audio classes, scenes, time index) | 1 to 10 MB | est. |
| Transcript with word timestamps | 0.1 to 1 MB | est. (about 8,000 words per hour, from `docs/decisions/transcription.md`) |
| One render, 1080p crf 20 | 1.3 to 3.6 GB per rendered hour (3 to 8 Mbps) | measured 7 Mbps on a synthetic clip; a 15-minute reel is 0.3 to 0.9 GB |

Per source hour with three 15-minute renders kept: **about 5 GB typical, 2.5 to 12 GB range**. Originals are 70 to 90 percent of it. Derived files (proxy, thumbnails, sidecars) can be rebuilt and are the first to evict. Uploads are deduplicated by content hash (SPL-214), which saves nothing across different users' files but helps re-uploads.

## CPU time per hour of video

| Job | Cost per source hour | Basis |
| --- | --- | --- |
| Proxy plus thumbnails | about 20 core-minutes; about 1.5 min wall on 16 threads | measured: 30 s 1080p30 clip, 10.1 CPU-s, 1.4 s wall (`veryfast`, 640 px) |
| Render 1080p30 (`veryfast`, crf 20) | about 75 core-minutes; 6 to 10 min wall alone on 16 threads, 15 to 25 min if two run at once | measured: 30 s clip, 37.2 CPU-s, 6.0 s wall, about 0.8 GB RAM each (`docs/e2e-agent-test.md`). Per hour of *output*, not source. Captions, overlays, multi-track and 4K cost more (est. 1.5 to 3x) |
| Waveform / audio analysis | about 30 s | measured 0.1 s on 30 s of audio; `docs/media-report.md` says about 30 s |
| Scene and screen-activity signals | a few minutes (est.) | `docs/library.md`: "minutes of ffmpeg per hour" |
| Transcription `base.en` | 2.5 to 3 min (RTF 0.04 to 0.05), about 0.8 GB RAM | measured in `docs/decisions/transcription.md` (1 h file: 146 s) |
| Transcription `small.en` (repo default) | about 9 to 10 min (RTF 0.15), 0.9 GB RAM, 4 threads is best | same doc and `docs/analysis.md` (about 6x real time) |
| OCR plus vision captions (90-min screen stream) | about 19 min, 1.8 GB RAM | `docs/decisions/vision-and-ocr.md` |

Not verified: the Whisper numbers were not re-measured here (`faster-whisper` is not installed on this machine, and installing the model for a timing run was out of scope). The repo has two figures for `base.en` (about 3 min per hour measured vs "about 17 min, once" in `docs/e2e-agent-test.md`, a different machine state); re-measure on the real node (proposed card). x264 does not scale linearly with threads: three renders at 5 threads each beat one at 16.

## Bandwidth

| Direction | Effect | Number |
| --- | --- | --- |
| Invitee upload to us | limited by their uplink and our downlink; ours is not the limit | a 4 GB original takes about 11 min at 50 Mbps, 1 h at 10 Mbps |
| Preview streaming (proxy) | our uplink, per viewer | about 0.5 Mbps; 50 viewers fit in 25 Mbps |
| Render download | our uplink is the limit | 1 GB at 50 Mbps up is 2.7 min; 3 concurrent downloads share it; 22 GB per hour at best |
| Original playback or download | avoid: 8 Mbps per viewer, saturates the uplink at 6 viewers | serve proxies, not originals |
| Tunnel body limit | Cloudflare proxies cap a request body (100 MB on Free and Pro, 200 MB Business; verified 2026-12-29 against Cloudflare's docs, see [upload path](upload-path.md#cloudflare-tunnel-request-body-limit-checked-2026-12-29)) | upload in parts of at most 64 MB (S3 multipart); the object store's own hostname must also be under the limit, so "its own address" only helps if it is not proxied |
| ISP upload cap or CGNAT | unknown | Jian to check; a monthly cap would change the render-download quota |

## Recommended defaults (beta)

| Setting | Default | Why |
| --- | --- | --- |
| Storage quota per user | **50 GB** (about 10 source hours) | 20 users is 1 TB at full use, half the disk, with headroom for derived files |
| Max upload per file | **10 GB** and **6 h** duration | 3 h at 8 Mbps is 10.8 GB, so raise it for known cases; bounds one resumable upload |
| Max resolution / fps | 4096 px wide, 60 fps | `frames.py` already caps at 4096; refuse the rest at upload |
| Concurrent renders per user | **1** running, 5 queued | a render saturates the node |
| Concurrent renders overall | **2** (each limited to 8 threads) | repo default is 2; hard limit 8; RAM 0.8 GB each |
| Concurrent transcriptions overall | **1**, `base.en` default, `small.en` on request | CPU first (ADR 0005 #4); 4 threads. Built: `transcription` worker pool, `--kind-limit transcription=1`, model by `SPLIT_VIDEO_TRANSCRIPTION_MODEL` ([workers](workers.md)) |
| Concurrent proxy jobs | 2 overall | cheap, but they delay renders |
| Job timeout | render 2 h, proxy 1 h, transcription 3 h, on-screen text 2 h, other analysis 1 h | the existing watchdog kills hung ffmpeg. A fixed 3 h stands in for "3x real time": a per-job limit would need the duration in the job row |
| Queue depth shown to users | yes (`GET /api/v1/queue`); refuse new jobs above 20 queued, 5 transcriptions, 10 per analysis kind | visible queue depth is an ADR 0005 decision |
| Global admission | refuse uploads above 85% disk | protects Postgres and the object store |
| Retention: renders | 30 days after creation; user can pin | regenerable from the timeline |
| Retention: derived files | evicted after 30 days unused, rebuilt on demand | |
| Retention: originals | kept while the account is active; deleted 30 days after account closure | |
| Deleted project | 7 days in trash, then purged | undo for agent mistakes |
| Backups | Postgres daily, 14 days; originals not backed up in beta (invitees told) | disk cost; see [threat model](threat-model.md) |
| Download quota | 100 GB per user per month (est.) | protects the uplink |

## When to scale out

| Signal | Threshold | Action |
| --- | --- | --- |
| Disk used | above 70% | add disk or an object-store node; lower quotas meanwhile |
| Render wait (p95 queued to started) | above 10 min over a week | second worker node; then raise the overall render cap |
| Transcription backlog | above 1 h of audio queued | second CPU worker, or a GPU node (`--device cuda`, built but never run: no GPU here). Poll `GET /api/v1/queue` for the depth |
| Uplink | above 70% for 15 min at peak | cap downloads, move previews to a CDN-cached path, or a bigger link |
| Beyond friends: sign-up opens or people depend on the service | any | a second node and a backup of originals first; one node is a friends-beta risk only |
