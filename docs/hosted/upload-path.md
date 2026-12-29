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
3. **The `complete` call is the one that can time out.** The server joins the parts and reads the whole file once to hash and probe it (storage backends: "up to 10 GB read inside the request"), which for a large file outlasts the 125 s read timeout and the tunnel answers 524 while the server carries on. The browser treats a lost answer from `complete` as "wait": it polls `GET /uploads/{id}` every 5 s for up to 15 minutes, asks `complete` again if the upload is still open, and registers when it reports `complete`. Moving the hash and probe into a job (SPL-238 / workers) would remove the wait; until then this is the behaviour to test against the real tunnel.
4. API calls other than `complete` are small JSON and unaffected.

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
