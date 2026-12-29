# Preview path (object store to the browser)

SPL-229. How the editor plays a recording in hosted mode, why it is plain range playback and not HLS, and what the proxy file must look like for that to work. The upload side is in [upload path](upload-path.md).

## What plays

The editor never plays the original in hosted mode (up to 10 GB, 4096 px). Each video asset gets a **proxy** when it is added: H.264 and AAC mono in MP4, at most 640 px wide and 15 fps ([library](../library.md)), stored next to the original as a derived object. The preview's composite chunks are rendered by the server as before; the **draft** (the main track's own file, shown while a chunk renders) is the proxy.

```
<video src="https://<store>/<user prefix>/.split-video-cache/gig.mp4.proxy.mp4?X-Amz-...">
   |  Range: bytes=...                     (the browser's own requests, no cookie, no API header)
   v
object store  --206-->  <video>            the API is not in the byte path
```

1. `GET /api/v1/assets/{id}/proxy/url` returns `{url, direct, expires_in, content_type}`. On an object store `direct` is true and `url` is a presigned GET for that one key (15 minutes, signed `Content-Type: video/mp4`). On local files `direct` is false and `url` is `/api/v1/assets/{id}/proxy`, which the editor serves itself; local mode never calls this route.
2. The browser plays `url` in a `<video>` and seeks by `Range` request. `state/playbackUrls.ts` caches the URL per asset and asks again when under 5 minutes remain.
3. Until the proxy exists (`404 no proxy yet`) the editor plays the original through `GET /media/asset/{id}`, which the API streams from the store with ranged reads; it is slower and carries bytes through the API, so it is only the first minutes after an upload.

## Isolation and lifetime

- The asset id is looked up in the caller's own stores first, so another user's asset is `404` before any URL exists (`tests/integration/test_hosted_preview.py`, and the route matrix in `test_tenant_isolation.py`).
- A presigned URL names one key under the caller's own prefix and one verb (GET). It expires after 900 s. It is a bearer capability: anyone holding it can read that file until then, so it is never logged, never put in a project file, and not cached beyond its life. moto does not check signatures, so "a URL for `a` cannot read `b`" is verified on a real S3 server in the `hosted-contract` job (`test_a_presigned_url_covers_one_object_and_one_verb`).
- The response is `video/mp4` because the URL signs `response-content-type` (derived files are stored without a type).
- Cookies and API headers never go to the store: a `<video>` request to another origin carries none unless the element sets `crossorigin="use-credentials"`, which the editor does not.
- Bucket CORS is not needed for plain `<video src>` playback. It is needed only if a future feature reads the bytes with `fetch` (see the PUT rule in [upload path](upload-path.md#bucket-cors); add `GET` and `Range` there).

## HLS or plain range: decision

**Plain range-served MP4 for the MVP; HLS is not built.** [MVP scope](mvp-scope.md) already lists HLS and adaptive streaming as out ("proxies over range reads are enough for 10 to 20 users"). The reasons hold up on the numbers:

- The proxy is small: [capacity model](capacity-model.md) puts it at 0.1 to 0.5 GB per source hour and a stream at about 0.5 Mbit/s per viewer (the measurement is on a synthetic clip; real footage is higher), so 50 viewers fit in 25 Mbit/s of uplink, and a viewer reads only what they play.
- A `<video>` seeks in a faststart MP4 with ranged reads: the browser fetches the index from the front, then the bytes around the target. No segmenting job, no playlist, no player library, nothing to keep in step with the proxy.
- HLS adds a segmenting pass per asset (CPU on the worker node, more objects per recording, a manifest to sign per segment or a path-wide policy), and it buys adaptive bitrate, which a single 640 px rendition does not use.

When to revisit: viewers outside the home network on slow links, a need for several renditions (a 1080p review proxy), or live playback. Then the change is a second derived artifact (segments plus a playlist next to the proxy), and `proxy/url` would return the playlist URL; the field set `{url, direct, expires_in}` does not need to change.

## What the proxy file must satisfy

Range playback works only if the file is built for it. `proxy.py` guarantees all of these, and `tests/unit/test_proxy.py` checks them (`test_proxy_keyframes_are_two_seconds_apart_and_the_index_is_up_front`, `test_proxy_keyframes_are_two_seconds_apart_at_any_frame_rate`); `test_hosted_preview.py` checks the first one again after a round trip through the store.

| Requirement | Why | How |
|---|---|---|
| **Faststart**: the `moov` index before `mdat` | The browser needs the index before it can seek; at the end of the file it would download the whole file first | `-movflags +faststart` |
| **A keyframe at most every 2 s** of video, whatever the frame rate | A seek decodes from the previous keyframe; 2 s of 640 px video is instant, 30 s of it is a visible stall | `-force_key_frames expr:gte(t,n_forced*2) -sc_threshold 0` |
| 640 px wide, at most 15 fps, CRF 28 | Keeps the bytes per second low | encoder settings in `proxy.py` |
| H.264, yuv420p, AAC mono 64 kbit/s | Plays in every browser without a plugin | encoder settings |
| Same duration and timeline as the original | A source time on the original must be the same time in the proxy (the draft seeks to `at`) | the proxy is re-encoded, not trimmed |

A derived proxy that fails these (an old file made before the settings, a proxy from another tool) is rebuilt with `force`, which `proxy.py` already does when its version marker is stale.

## Thumbnail strip and waveform

Both are derived objects in the store and load from it: `GET /assets/{id}/thumbnails` (the sprite, with `Range`), `.../thumbnails/info`, and `GET /assets/{id}/waveform` (JSON) are answered by the API reading the store, and they are small (a sprite of at most 240 tiles, a waveform of a few hundred kB). They stay behind the API rather than presigned: they are fetched once per asset, the API checks the owner on every read, and a presigned URL per thumbnail would be a lot of capability for a little data. `test_thumbnail_strip_and_waveform_load_from_the_store` proves both are produced into and read from an S3 prefix, including a ranged read of the sprite, and that another user gets 404 for each.
