# Upload path (browser to object store)

SPL-228. How a file gets from the browser into a user's bucket prefix, and the limits on the way. The API shapes are in [storage backends](storage-backends.md#resumable-upload-resumable_uploadpy) and [API](../api.md); the browser code is in [frontend](../frontend.md#the-media-tab).

```
browser                          API (behind the tunnel)           object store
  | hash the file (worker, 8 MiB at a time)                              |
  |-- POST /uploads {name,size,sha256} ->|  dedup? -> complete, nothing to send
  |-- POST /uploads/{id}/parts [n] ----->|  presigned PUT per part       |
  |-- PUT part n (no cookie, no headers of ours) ----------------------->|  64 MiB each, 3 at a time
  |-- POST /uploads/{id}/complete ------>|  join, hash, probe, caps ---->|
  |-- POST /assets/register ------------>|
```

## What goes through the API and what does not

Only small JSON. The file bytes go to the object store with a presigned URL, so the tunnel's body limit, the API's bandwidth and its request timeouts never see them. The browser enforces this in three ways: parts are sent by `xhrTransport` (not the API client), a storage request carries no `withCredentials`, cookie, `X-CSRF-Token` or `Authorization`, and `e2e/hosted-upload.spec.ts` fails if any API request carries more than 4 KB of body. The older `POST /assets/upload` (raw body through the API) stays for local mode only; the hosted browser never calls it, and a hosted server refuses it (403 `upload.use_resumable`, SPL-247).

Cookie-authenticated calls (start, parts, complete, register, logout) send `X-CSRF-Token`, the token from `GET /auth/session` ([identity](identity.md)). A storage host on the same origin as the app would receive the session cookie on every XHR; production keeps storage on its own origin (an S3 endpoint or a separate host name), and the bucket's presigned URL is the only credential it needs.

## Cloudflare Tunnel request-body limit (checked 2026-12-29)

Verified against Cloudflare's documentation:

- Traffic through a Tunnel public hostname passes through Cloudflare's proxy like any proxied site, so the zone's **maximum upload size** applies to every request body: **100 MB on Free and Pro, 200 MB on Business, up to 5 GB on Enterprise** (adjustable on the zone's Network page). Source: [Default cache behavior, "Maximum upload size"](https://developers.cloudflare.com/cache/concepts/default-cache-behavior/). The page also says large uploads can fail on connection or read timeouts before reaching the size limit, and suggests splitting into smaller chunks or using an unproxied (DNS-only) record.
- Timeouts that apply as well: 125 s proxy read timeout (a 524 when the origin has not answered), 30 s write timeout, 900 s idle timeout, and "when both layers apply [CDN and Tunnel], the shorter timeout takes precedence". Source: [Connection limits](https://developers.cloudflare.com/fundamentals/reference/connection-limits/).
- The Tunnel's own pages ([common errors](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/troubleshoot-tunnels/common-errors/)) state no separate body-size limit for `cloudflared`; the cap is the zone's.

What follows for this design:

1. A 64 MiB part (67.1 MB) is under the 100 MB Free and Pro cap, so even a part that did go through the tunnel would pass. It is also what answers "which part size does the Tunnel body limit set" (the M4 question in [mvp-scope](mvp-scope.md)): keep parts at or below 64 MiB while the zone is on Free or Pro. Do not raise `PART_SIZE`.
2. Parts do not go through the tunnel at all when the object store has its own endpoint. If the store is published through the same Tunnel hostname, the 100 MB cap and the timeouts above apply to each part, and a slow uplink may need smaller parts (about 64 MiB in 125 s needs 4.3 Mbit/s up).
3. **The `complete` call is the one that can time out.** The server joins the parts and reads the whole file once to hash and probe it (storage backends: "up to 10 GB read inside the request"), which for a large file outlasts the 125 s read timeout and the tunnel answers 524 while the server carries on. The browser treats a lost answer from `complete` as "wait": it polls `GET /uploads/{id}` every 5 s for up to 15 minutes, asks `complete` again if the upload is still open, and registers when it reports `complete`. Moving the hash, probe and gate into a job (workers) would remove the wait; until then this is the behaviour to test against the real tunnel.
4. API calls other than `complete` are small JSON and unaffected.

## Validation gate (SPL-238)

`complete` runs `upload_validation.validate` on the joined file, after the SHA-256 check and before the caps; code in `upload_validation.py` and `resumable_upload.py`. Threat model rows U1 to U4. Any failure deletes the object and the upload record: a rejected upload leaves nothing stored (and no `by-hash` entry, so the file is not "known").

| Step | Refuses | Code |
|---|---|---|
| Text sniff of the first 8 KiB | a file that is all printable text: HLS/M3U playlists, `ffconcat` or concat scripts, DASH/XML manifests, SDP, `.pls`, any notes file, whatever its extension | `upload.unsafe_input` (415) |
| Container allow-list (ffprobe with `-format_whitelist`, then `format_name`) | anything but MP4/MOV, Matroska/WebM, AVI, MPEG-TS, MPEG-PS, FLV, ASF, Ogg, MP3, WAV, FLAC, AAC. HLS, concat, DASH, image sequences, RTSP and GIF never reach a demuxer. | `upload.unsupported_format` (415) |
| Streams | more than 16; none that is video or audio; a video, audio or subtitle codec off the list (common web, camera and broadcast codecs, any `pcm_*`; cover art may be a still image). Data and attachment streams are tolerated, never decoded. | `upload.unsupported_format` / `media.unreadable` |
| Caps | over 6 h, 4096 px wide or high, 60 fps (10 GB is checked earlier, at start and on every part); no duration at all (empty container, zero samples) | `upload.limit_exceeded` / `media.unreadable` |

What is not covered: the probe reads headers, so a file that is valid at the front and corrupt deeper is accepted and fails later in the job that decodes it (jobs have timeouts and a worker pod per job is N2). The 6 h and 60 fps caps bound the frame count (about 1.3 million frames) without a separate counter.

**Every ffmpeg and ffprobe process in hosted mode is hardened**, not just the probe. The hosted API and `split-video worker` call `ffmpeg.set_hardened()` (the env `SPLIT_VIDEO_HARDEN_FFMPEG=1` does the same for any process). `ffmpeg.harden` then adds `-protocol_whitelist file,pipe` before each `-i` (`pipe,fd` for an input fed through stdin, which ffmpeg implements with `fd`), replacing any wider list, and `-nostdin` for ffmpeg (ffprobe has no such option and is always started with stdin closed). The only places a process may be started are `ffmpeg.run_command` and `ffmpeg.spawn`; `tests/unit/test_upload_validation.py` parses the source and fails on any other `subprocess` call (tesseract's `--version` is the one named exception), and a test shows a hardened ffmpeg does not fetch a URL named in an HLS playlist while an unhardened one given the same wide whitelist does. Local mode is unchanged. Not covered by the whitelist: filters that open files by name (`subtitles=`, `movie=`) take only paths the server builds, never a name from the upload; PyAV inside faster-whisper opens only the staged file. The worker pod's missing network (N2) is the second layer.

## Bucket CORS

A browser PUT to another origin is a cross-origin request with a preflight. The bucket needs a CORS rule for the app's origin, and nothing else:

```
AllowedOrigins: https://<public host>        (the app's origin, never *)
AllowedMethods: PUT, GET, HEAD
AllowedHeaders: *                           (the signed headers; the browser also sends Range for playback)
ExposeHeaders:  ETag, Content-Length, Content-Range, Accept-Ranges
MaxAgeSeconds:  3600
```

Credentials are not allowed or needed. If this is missing the browser reports a network error with no status, so the upload retries five times and then stops with "Part N could not be sent"; the first thing to check is the bucket's CORS. Plain `<video src>` playback from a presigned URL needs no CORS; it is the PUT that does. Setting CORS is a deployment step, not part of this code.

## Resume and failure behaviour

| Event | What the browser does |
|---|---|
| Part PUT fails (network, 5xx, 408, 429) | retry up to 5 times, waits 1, 2, 4, 8 s (jittered, capped at 30 s), same URL |
| Part PUT answers 401 or 403 (URL expired) | ask for a fresh URL, retry |
| Other 4xx from storage | stop, `upload.part_rejected`, names the part |
| Tab closed, reload, laptop sleeps | the upload id is kept in `localStorage` by name, size and modified time; choosing the file again asks `GET /uploads/{id}`, skips the stored parts and does not hash again |
| The upload expired (24 h lifecycle) or was dropped | `upload.not_found` clears the memory and the upload starts over |
| Pause | in-flight requests are aborted, stored parts stay; Resume re-reads the stored list |
| Cancel | `DELETE /uploads/{id}`, memory cleared |
| File changed while sending | `complete` answers `upload.checksum_mismatch`; the copy is discarded |

The `localStorage` entry holds an upload id, a name and a size. It is not a credential: an upload id is only usable by its owner's session.
