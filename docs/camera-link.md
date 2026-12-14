# Linked camera files

Recording tools can write the camera to its own file, which is far better for editing than a baked-in overlay. Here a
camera file is linked to a recording with a start offset, and it stays in sync while you cut: cutting the main clip cuts
the linked one. Live capture is not part of this.

## The link

A link says: the camera file (an asset) was recorded alongside the primary recording (the video whose own timeline is
edited) and **started `offset` seconds after it**. Primary time `t` is camera time `t - offset`, so a camera that started
before the recording has a negative offset. It is stored in the recording's timeline project (`links`, project format
version 12; a version 11 file loads without links and is stamped 12 by the next save). A camera clip plays at its primary's speed ([Clip speed](compose.md#clip-speed)).

Each link gets a track of its own, `link-<link id>`, an upper video track. Its clips are **derived**: every save of the
timeline rewrites them from the primary's clips on the main track. So cutting, trimming, splitting, moving or removing a
primary clip (by `apply_ops`, the split tools or undo) does the same to its camera clip, with no extra call. Moments the
camera file has no picture for (before it started, after it ended) get no camera clip.

- A new camera clip is a small picture in the bottom-right corner (`x` 0.82, `y` 0.82, `scale` 0.3) with its sound muted,
  because the primary's sound is the reference. Change them with `set_clip_properties`; the changes are kept when the track
  is rewritten (the second half of a split clip starts from the first half's).
- Lock the track (`set_track_flags`) to stop it following the main clip, for hand editing. `DELETE` / `unlink` removes the
  link and the track.
- Only the recording's own timeline is supported, not named timeline projects.

## Setting the offset

By hand: `offset` in seconds. Or estimated from the sound of both files (`estimate`): the first ten minutes of each are
decoded as mono 4 kHz audio by ffmpeg and cross-correlated with an FFT. The answer is `{"offset", "confidence"}`.
`confidence` is 0 to 1 (`1 - second best peak / best peak`); a clear shared sound is near 1, unrelated sound near 0. Linking
with `estimate` is refused below 0.3; estimating on its own always answers so you can judge. An offset beyond the ten
minutes is not found: give it by hand. Both files need an audio track.

## The document

Every surface returns the same JSON:

```json
{"video": "talk.mp4", "revision": 4,
 "links": [{"id": "9f2c1a7e", "primary": "a_...", "camera": "a_...", "offset": 3.0, "camera_duration": 1800.0,
            "track": "link-9f2c1a7e"}]}
```

Writes add `link` (the new link's row) and, when the offset was estimated, `estimate`
(`{"primary", "camera", "offset", "confidence", "analysed_seconds"}`). `revision` is the timeline's revision, which writes
take as `If-Match` / `--base-revision` / `base_revision` (stale: 409 `revision_conflict`, nothing written).

| Surface | Read | Write |
|---|---|---|
| HTTP | `GET /api/v1/project/camera-links?path=VIDEO` | `POST` (`{"camera", "offset"?, "estimate"?}`), `PATCH /project/camera-links/{id}` (`{"offset"}`), `DELETE /project/camera-links/{id}`; `POST /project/camera-offset` (`{"camera"}`) measures only |
| CLI | `split-video camera-link list VIDEO` | `add VIDEO CAMERA [--offset S \| --estimate]`, `offset VIDEO LINK SECONDS`, `remove VIDEO LINK`, `estimate VIDEO CAMERA`; `--base-revision`, `--json` |
| MCP | `get_camera_links`, `estimate_camera_offset` | `link_camera`, `set_camera_offset`, `unlink_camera` |

404 for an unknown asset or link, 422 for a refused link (already linked, offset not a number, estimate too uncertain,
no audio, the recording has no clip on the main track).
