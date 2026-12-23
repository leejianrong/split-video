# Edit operations: batch edits with dry-run

An agent that wants to *change* a timeline (trim three clips, add a title, move a track) should not make a round trip
per edit, and should be able to try the edits before committing them. It sends one **ops document**: a list of the same
single edits the editor, the CLI and MCP already have, applied in order and **atomically**. `dry_run` runs the identical
engine and answers with the resulting project and any errors, writing nothing.

The ops are the incremental sibling of the [edit plan](edit-plan.md), and the two are one design: the same error
report, the same revision rules, the same schema publishing and versioning.

| | Edit plan (`apply_plan`) | Edit ops (`apply_ops`) |
| --- | --- | --- |
| What it is | The whole project: creates it, or replaces it wholesale | A list of incremental edits to a project that exists |
| Needs | `mode` `create`, or `replace` + `base_revision` / `replace_unconditionally` | The project exists; `base_revision` optional |
| Addresses clips by | Nothing: it describes the final result | Id (existing, or `id` you gave an earlier op) |
| Errors | `plan.*`, all at once | `ops.*` (and shared `plan.*`), shape problems all at once, then the first op the project refuses |
| Use it for | A highlights reel from candidates, a fresh short | "Trim clip 3, fade into it, add a caption" on what is already there |

- **Atomic.** The ops run in order on an in-memory `Project` (the pure functions of `timeline_ops`, the rules every single
  edit obeys) and the result is saved with ONE `ProjectStore.update_timeline`, under the store's write lock and the
  caller's `base_revision`. If any op fails, nothing is saved: the project's content and revision are exactly as before.
- **Dry run never writes.** Not the project, not the asset table: a dry run only reads assets (`assets.peek`) and never
  registers, re-hashes or relinks a file. It is tested with a store spy (zero save/create/update calls) and by comparing
  the stored bytes and revision before and after, on the in-memory and the local store.
- **Strict.** Unknown ops and fields are errors that list what is allowed.
- **Same JSON everywhere.** HTTP, CLI and MCP return identical documents.

| Surface | Call |
| --- | --- |
| HTTP | `POST /api/v1/compose/projects/{name}/ops[?dry_run=true]`, body = the ops document, optional `If-Match: "<revision>"`. `GET /api/v1/schemas/edit-ops` serves the schema. |
| CLI | `split-video apply-ops <ops.json or -> [--root DIR] [--base-revision N] [--dry-run] [--continue-on-error] [--json]`. `split-video ops-schema` prints the schema. |
| MCP | `apply_ops(ops, dry_run, base_revision, continue_on_error)` (`ops` is the whole document), `get_edit_ops_schema()` |
| Python | `edit_ops.apply_ops(media, store, doc, dry_run=False, base_revision=None, continue_on_error=False) -> dict`, `edit_ops.validate_ops(...) -> OpsReport` (a dry run's report, valid or not), `edit_ops.migrate_ops(doc)` |

The engine is `src/split_video/edit_ops.py`. The schema is generated from the `OPS` table in that file, the one the
validator reads, and committed as [`docs/schemas/edit-ops.v1.schema.json`](schemas/edit-ops.v1.schema.json) (JSON Schema
draft 2020-12). `make schemas` regenerates it (and the plan's); CI and a test check that both are current.

In the HTTP route the URL names the project: `project` may be left out of the body, and a different one is
`ops.project.mismatch`. The revision may be sent as `If-Match` (HTTP), `--base-revision` (CLI), `base_revision` (MCP) or in
the document; if two are given they must agree (`ops.base_revision.conflict`). `continue_on_error` may be the document's
field or the flag / argument; either one switches it on.

## The format (`schema_version` 1)

```json
{
  "schema_version": 1,
  "project": "best-of",
  "base_revision": 7,
  "ops": [
    {"op": "trim_clip", "clip": "3f9a1c02", "in": 12.5, "out": 41},
    {"op": "add_track", "id": "titles", "kind": "video"},
    {"op": "add_text_clip", "id": "cap1", "track": "titles", "text": "The deploy that failed", "duration": 3},
    {"op": "set_text_properties", "clip": "cap1", "color": "#ffcc00"}
  ]
}
```

### Document

| Field | Type | |
| --- | --- | --- |
| `schema_version` | integer, required | `1`. See [versioning](#versioning). |
| `project` | string, required | Name of the **existing** timeline project (a missing one is the usual not-found error, not a batch error). |
| `base_revision` | integer or null | The revision the ops were written against (from `show_timeline` / `compose show`). If the project has moved on: HTTP 409, CLI exit 3, MCP `revision_conflict`, nothing written. Absent: apply to the latest version. |
| `continue_on_error` | boolean, default false | **Dry run only.** Keep going after a failing op and report every independent problem. Asking for it on a real run is `ops.continue_on_error.needs_dry_run`: a batch with a problem is never written. |
| `ops` | array, required | 1 to 1000 operations, applied in order. |
| `meta` | object | Free-form notes for yourself. Echoed in the response, never stored or validated, not part of `ops_hash`. |

### Addressing clips and tracks: caller-chosen ids

Clips and tracks are addressed by **id** (the ids `show_timeline` lists). Operations that create something (`add_clip`,
`add_text_clip`, `add_track`) take an optional `id`; later ops in the same batch use it as `clip` or `track`. That is
the one mechanism for referring to something the batch itself creates:

```json
{"op": "add_clip", "id": "intro", "asset": "a_0123456789abcdef", "out": 10},
{"op": "set_transition", "clip": "intro", "transition": "crossfade", "duration": 1}
```

Without an `id` the engine generates one, deterministically from the batch's `ops_hash` and the op's position (8 hex
digits, avoiding every id in use), so a dry run predicts exactly the ids the real run will give; it is reported in the
op's `results[].ids`, but no op in the batch can refer to it, so name anything you will need again. An `id` is letters,
digits, `_`, `-`, `.`, at most 64 characters; clip ids and track ids are separate namespaces; an id the project already
uses is `ops.id.duplicate`. Positions (`index`, `to_index`) are **zero-based**.

### Editing a recording's own timeline

The editor edits the timeline of the video that is open (the one `Split by silence` fills with labelled clips), which is
not a named project. The same batches work on it: HTTP `POST /api/v1/project/ops?path=VIDEO[&dry_run=true]`, CLI
`split-video apply-ops OPS --video VIDEO`, MCP `apply_ops(ops, video=VIDEO)`. `project` may be left out of the document
(given, it must name the video). Clip ids and the revision come from `GET /api/v1/project/timeline?path=VIDEO`,
`split-video compose show --video VIDEO` and MCP `show_timeline(video=VIDEO)`. A video with nothing saved is first its
recording as one clip (its clip id is stable from the first read, so a batch based on that read finds its clip). In
Python: `edit_ops.apply_ops(..., target=project.video_ops_target(store, media, video))`.

On the main track (magnetic) `trim_clip` closes the gap by itself: trimming the end of clip 3 by 10 s moves clips 4, 5, ... 10 s
earlier. That is how the timeline's trim handles work, one `trim_clip` per drag. `move_clip` reorders, `place_clip` moves a
clip on a free track in time or to another track of its kind, `set_track_flags` is the lane header's lock, hide and mute.

### Linked clips

A recording's picture and its sound are one clip until you pull them apart. `detach_audio` gives the sound a clip of its
own on an audio track (same source range, start and speed; the video clip's `gain` goes to 0), and the two are *linked*:
they share a `link` id, listed for every clip in `show_timeline`, and are edited together until `unlink_clips`.
`link_clips` links any media clips by hand (groups merge); `unlink_clips` takes clips out of their groups, and a clip left
alone in its group is unlinked too.

What carries over to the others of a group (each edit is one batch step, all or none):

| Edit | On a linked clip |
| --- | --- |
| `trim_clip` | The others are trimmed by the same amount of time at the same edge. A refusal names the clip that cannot take it (`ops.link.range`). |
| `move_clip`, `remove_clip`, `delete_range` on the main track | The clips after it move, and so do their linked clips; a removed clip takes its linked clips with it; a deleted span is cut out of the linked clips too. |
| `place_clip` | Linked clips on free tracks move by the same time. A linked clip on the main track stays (it cannot be placed by time), so placing the sound of a main-track clip changes its **offset**. |
| `split_clip` | Every linked clip the time falls inside is cut too; the right halves are linked to each other and the left halves to each other. |
| `cut_words`, `cut_silences` | The sound is cut with the picture while both play the same part of the recording at the same speed; otherwise `ops.link.cut_offset` (unlink first). |

`linked: false` on `trim_clip`, `move_clip`, `place_clip`, `split_clip`, `remove_clip` or `delete_range` edits one clip
alone and keeps the link. That is how a **J or L cut** is made (trim the sound past or before the picture cut) and how the
sound is offset. Later linked edits keep the offset, because they move both by the same amount.

Where the sound goes: `detach_audio` puts it on `track` if given, else on the first free audio track that holds only linked
clips (a lane of detached sound), else on a new audio track (reported as `ids.track`). Things that belong to the sound move
to it: volume keyframes, ducking, noise reduction and the chosen audio streams; the picture keeps its fades and its own
properties. Not carried over: a music clip with `duck` is lowered by the *main track's* sound, which is silent once the
speech is detached, so detach music-over-speech projects after setting up the mix, or lower the music by hand.

The editor shows linked clips with a chain badge: a click picks a clip with its linked clips, Alt-click picks one, and the
toolbar's linked selection toggle turns the pairing off (its edits are then sent with `linked: false`).

### Operations

Every operation maps 1:1 to a single edit (`timeline_service.<op>` over `timeline_ops.<op>`), and obeys the same rules.
All fields below are exactly the schema's; `in` and `out` are seconds into the source and the numeric ranges are the
clip ranges of the [plan](edit-plan.md#clip).

| `op` | Fields | Does |
| --- | --- | --- |
| `add_clip` | `id`, `track`, `asset` or `source` (one required), `index`, `start`, `in`, `out`, `label` | Add a clip of an asset. `track` defaults to the main video track. On a magnetic track `index` inserts (default: the end) and `start` is an error; on other tracks `start` places (default: after the last clip) and `index` is an error. `out` defaults to the end of the asset. `label` (at most 120 characters) names the clip like a split segment. `source` must already be an asset (`scan_library`): a path is **never registered** by a batch, so a dry run can't write. |
| `trim_clip` | `clip`, `in`, `out` (at least one), `linked` | Change which part of the source the clip uses. On a free track, moving `in` keeps the content where it is in time. |
| `split_clip` | `id`, `clip`, `at` (required), `linked` | Cut a clip in two at `at`, seconds on the timeline, on any track kind. The left half keeps its id, start, crossfade in and properties; the right half (new `id`, reported as `ids.right`) starts where the left ends, uses the source from the cut on, copies the properties (volume, fit, crop, colour, text and style) and is a plain cut (a crossfade belongs to the left half's start; a crossfade of the next clip now joins the right half). The total duration does not change. Refused: a cut less than 0.1 s from either edge or outside the clip (`ops.clip.split_point`), and on the main track a cut inside a crossfade (`ops.clip.split_in_fade`). |
| `set_keyframes` | `clip`, `property` (`x`/`y`/`scale`/`opacity`/`volume`), `keyframes` (both required) | Animate one property of a clip: `keyframes` is a list of `{at, value}` (at most 32), `at` in seconds into the **source** (like `in` and `out`), strictly increasing, from 0. Values use the static property's range (`volume` is a `gain` multiplier, 0 to 4). Replaces that property's keyframes; `[]` removes them. See *Keyframes* below. |
| `move_clip` | `clip`, `to_index`, `linked` | Move a clip within its magnetic track. |
| `remove_clip` | `clip`, `ripple`, `linked` | Remove a clip (the file is untouched). **Ripple delete**: the main track is magnetic, so the clips after it always shift left and `ripple: false` is refused (`ops.delete.ripple_required`). On a free track the default leaves a hole where the clip was; `ripple: true` shifts the later clips of that track left by its length. |
| `delete_range` | `track`, `start`, `end` (both required), `ripple`, `linked` | Delete the span `start`..`end` (seconds on the timeline) from one track (default: the main video track), cutting clips at its edges: a clip inside goes, a clip across an edge keeps the part outside, a clip across both is split (the second half is a new clip, a plain cut with no fade in). Pieces under 0.1 s are dropped. The main track closes the gap (a clip that followed the cut starts as a plain cut, not a crossfade); on a free track `ripple: true` shifts everything after `end` left by `end - start`, the default leaves a hole. Other tracks are untouched, so an overlay stays put unless you delete the same span there too. |
| `set_transition` | `clip`, `transition` (`cut`/`crossfade`), `duration` | Set how the clip joins the one before it. A request that cannot be honoured is an error, not clamped. |
| `set_clip_properties` | `clip`, any of `gain`, `muted`, `denoise`, `duck`, `audio_tracks`, `x`, `y`, `scale`, `opacity`, `brightness`, `contrast`, `saturation`, `fade_in`, `fade_out`, `speed`, `crop`, `fit` (at least one) | Change volume, speed, noise reduction, ducking, audio tracks, placement, colour, fades, crop or canvas fit. `denoise` (0 to 1, 0 = off) cleans the clip's sound of steady noise at render time; `audio_tracks` (a list of 1-based audio stream numbers, as listed in the asset's `audio_tracks`; `null` = all of them, mixed) chooses which audio streams of the source the clip plays (see [Noise reduction and audio tracks](compose.md#noise-reduction-and-audio-tracks)). `duck` (dB, 0 to 18, 0 = off) lowers the clip's sound by about that much while the main track's sound is loud, for music under speech (see [Loudness and ducking](compose.md#loudness-and-ducking)); no effect on a main-track clip. All three are media clips only (a title is `plan.clip.field_not_applicable`); a list that is not distinct whole numbers from 1 is `ops.clip.audio_tracks_invalid`, and a number above the source's stream count (when the asset table knows it) `ops.clip.audio_track_unknown`. `fade_in` / `fade_out` (seconds, 0 to 10) ramp the picture (from and to black; an overlay's transparency) and the sound at the clip's ends; media clips only (a title is `plan.clip.field_not_applicable`) and together at most the clip's length (`ops.clip.fade_too_long`). A trim that makes the clip shorter than its fades shrinks them when drawn, the stored values stay. `split_clip` and `cut_words` keep the fade in on the first piece and the fade out on the last. `speed` (0.25 to 4, 1 = normal) plays the clip's source stretch that many times as fast with the pitch of the sound kept (see [Clip speed](compose.md#clip-speed)): the clip lasts `(out - in) / speed`, so on the main track the clips after it move to close or open the gap, and on a free track a clip that would then overlap a neighbour is refused (`plan.clip.overlap`); media clips only (a title is `plan.clip.field_not_applicable`). `x`, `y`, `scale` and `opacity` apply on the main track too (the fitted picture is scaled, moved and faded on black). `fit` is `letterbox`, `crop` (cover the frame, cut the overflow) or `default` (the render's own `fit`); a clip with its own fit is not in `canvas.needs_reframe`. Only the fields you give change. `crop` is `{"x","y","w","h"}` (fractions of the source frame, see edit-plan.md) or `null` to remove it. |
| `add_text_clip` | `id`, `track` (required), `text`, `duration` (both required), `start`, `font_size`, `color`, `x`, `y` | Add a title to a non-magnetic video track. |
| `set_text_properties` | `clip`, any of `text`, `font_size`, `color` (at least one) | Change a title. |
| `add_track` | `id`, `kind` (`video`/`audio`, required), `magnetic` | Append an empty track on top of the stack (free unless `magnetic`). |
| `remove_track` | `track` | Remove a track and its clips. The last video track stays. |
| `move_track` | `track`, `to_index` | Reorder tracks (later draws on top). |
| `place_clip` | `clip`, `start`, `track`, `linked` | Put a clip at `start` on a free track, optionally moving it to another free track of the same kind. |
| `detach_audio` | `id`, `clip` (required), `track`, `link` | Give a video clip's sound a clip of its own on an audio track: the same source range, start, speed, gain, fades, noise reduction and audio streams, while the video clip's `gain` becomes 0 (and its volume keyframes and ducking move to the sound). The sound goes on `track` (an audio track), else on the first free audio lane that holds only linked clips, else on a new audio track. The new clip's id is reported as `ids.audio`, its track as `ids.track`. The two are linked unless `link: false`; see [Linked clips](#linked-clips). Refused: a clip of an audio track (`ops.detach.not_video`), a title (`ops.detach.not_media`), a clip whose recording has no sound (`ops.detach.no_audio`), a clip that is already detached (`ops.detach.already_detached`). |
| `link_clips` | `clips` (required) | Link 2 to 16 media clips so they are edited together; groups merge. Reported as `ids.link`. |
| `unlink_clips` | `clips` (required) | Take clips out of their groups (a clip left alone in its group is unlinked too). |
| `cut_words` | `asset`, `track`, `spans`, `start_time` + `end_time` (one of `spans` / `start_time` required), `pad` | Delete spoken words by transcript: see [Cutting by transcript](#cutting-by-transcript). |
| `cut_silences` | `asset`, `track`, `min_silence`, `keep` | Remove silences inside the main track's clips, keeping a breathing gap: see [Cutting silences](#cutting-silences). |
| `set_canvas` | `ratio` (`16:9`, `9:16` or `1:1`) | The project's output ratio, saved in the project file. Clips are kept. A render, preview frame or preview range that names no preset or size uses the canvas's preset (`youtube-1080p`, `vertical-1080`, `square-1080`); a project that never chose one keeps the first clip's size. The timeline view (`canvas`: `ratio`, `preset`, `needs_reframe`) lists the main-track clips whose picture, after their crop, is not the canvas's shape: they get letterboxed or cropped by the export's `fit`. |
| `set_loudness` | `target` (required: LUFS from -40 to -5, or `null`) | Normalise the export's sound to that integrated loudness, saved in the project file; `null` removes it. A target out of range is `ops.field.range`. See [Loudness and ducking](compose.md#loudness-and-ducking). |
| `add_chapter` | `id`, `title` (required, at most 100 characters), then **one of** `at` (seconds in the finished video, inside a main-track clip) or `source_at` (a second of the recording, with `asset` unless the main track shows one recording) | A chapter of the finished video. It is stored as a moment of the recording, so it follows its content when clips are cut, trimmed or moved. |
| `set_chapter` | `chapter` (or `id`, the alias `add_chapter`'s field suggests; both only if equal), any of `title`, `at`, `source_at` (+ `asset`) | Retitle a chapter or move it. |
| `remove_chapter` | `chapter` (or `id`) | Delete a chapter. |
| `add_marker` | `id`, `name` (required, at most 100 characters), then **one of** `at` (seconds in the finished video, inside a main-track clip) or `source_at` (a second of the recording, with `asset` unless the main track shows only one) | Add a named marker (a flag for "fix this", "good take"). Markers are not exported. |
| `set_marker` | `marker` (or `id`), any of `name`, `at`, `source_at` (+ `asset`) | Rename a marker or move it. |
| `remove_marker` | `marker` (or `id`) | Delete a marker. |
| `add_redaction` | `id`, `asset`, `start`, `end` (seconds into the recording), `kind` (`blur`, `box`, `mute`, `bleep`), `region` (`{x, y, w, h}`, required for `blur` and `box`, not allowed for `mute` and `bleep`) | Hide a span of a recording in every render and preview. See [redactions](redactions.md). |
| `remove_redaction` | `redaction` (or `id`) | Delete a redaction. |
| `stack_layout` | `clip` (a main-track media clip), `bottom` (a crop `{x,y,w,h}`), optional `top` (crop, default the whole frame), `top_share` (0.2..0.8), `track` (an existing video track for the bottom region), `id` (of the new bottom clip) | A stacked 9:16 short from one clip: sets the canvas to 9:16, crops and places `clip` as the upper region and adds the same span as a muted clip on an overlay track, cropped to `bottom` and placed below. Each region is trimmed around its centre to its box's shape. Results: `ids.clip`, `ids.bottom_clip`, `ids.track`. See compose.md, "Webcam in a screen recording". Errors: `ops.stack.not_main_clip` (the clip is not a media clip on the main track), `ops.stack.invalid` (`top_share` out of range), `plan.clip.crop_invalid`. |

Regions (`crop`, a redaction `region`, a `camera`) are fractions of the frame from 0 to 1, never pixels; the error hint says so and gives an example. An op that changes a chapter, marker or redaction names it with `chapter` / `marker` / `redaction`, or with `id` as the `add_` ops do (both only if equal; different values are `ops.field.conflict`).
| `set_track_flags` | `track`, `locked`, `hidden`, `muted` (at least one) | The timeline's lane toggles. A **locked** track refuses every edit of its clips (`ops.track.locked`) until unlocked; a **hidden** video track is left out of the preview and the export (not the main track, not audio tracks); a **muted** track is silent. Only the flags you give change. The flags are saved with the track and are not part of an edit plan. |

`render` and project creation are not edits and are not ops.

### Cutting by transcript

`cut_words` is edit-by-transcript: delete words and the video under them goes. It needs a stored transcript of the asset
(`transcribe`; see [analysis](analysis.md)) and works on the main (magnetic) track of a project, or of a recording's own
timeline (`--video`).

```json
{"op": "cut_words", "spans": [{"start": 12.4, "end": 12.9}, {"first_word": 410, "last_word": 417}], "pad": 0.03}
```

- **Selecting.** A span is `{start, end}` in **source** seconds of the asset (what `transcript_search` and
  `transcript_range` return; a word is in it when its middle is) or `{first_word, last_word}`, inclusive indexes into the
  transcript's word list (the `word` of a search hit). `start_time` + `end_time` is shorthand for one more time span.
  Give as many spans as you like in one op: that is how a list of fillers goes in one call. `asset` says whose
  transcript; it may be left out when the track uses one asset.
- **Where the cut falls.** Neighbouring selected words are one cut, from the start of the first word to the end of the
  last, widened by `pad` seconds (default 0.03, at most 0.25) on both sides so a syllable is not clipped. The pad never
  reaches past the middle of the gap to a word that stays, so it cannot eat the neighbour. `snap` in the result is how
  far each cut edge moved from the span you asked for.
- **Applying.** The cut comes out of every main-track clip of that asset: clips are split where needed (the extra
  pieces get new ids, generated from the batch like any other), a clip wholly inside the cut is removed, and the track
  closes the gap, so later clips move earlier. A leftover piece under 0.1 s goes with the cut (warning
  `ops.cut_words.sliver_dropped`). Overlay and audio tracks are **not** cut (warning `ops.cut_words.other_tracks`).
  Like every batch it is one undo step.
- **Report.** `results[].detail` of the op lists each cut (`words`, `text`, `first_word`, `last_word`, `source_start`,
  `source_end`, `source_seconds`, `requested`, `snap`, `snap_seconds`) and the totals `max_snap_seconds`,
  `join_fade_seconds`, `removed_words`, `source_seconds`,
  `output_seconds_saved`, `duration_before`, `duration_after`. Run it with `dry_run` first to read it before anything
  is saved. `timeline_service.cut_words(...)` is the single-edit form and returns `(project, report)`.
- **Snap.** The cut always starts and ends in the gap next to a word: a span that lands inside a word takes the whole
  word, and the pad stays inside the gap. `snap` is the signed move of each edge from the span you asked for;
  `snap_seconds` is the larger of the two, `max_snap_seconds` the largest over all cuts, so a plan shows how far it
  moved your span before anything is saved.
- **Join fade.** Two clips of one recording that do not continue each other (every cut by words or silence) are
  joined with a 20 ms audio fade: the end of the clip before fades out and the start of the next fades in
  (`render.JOIN_FADE_SECONDS`, at most a quarter of a short clip), so the sound passes through zero at the join instead
  of jumping between two waveforms (a click). It is a fade pair, not an overlapping crossfade, so the join does not
  change the duration and picture and sound stay in sync. It happens at render time, on the main track only, and
  changes no file format; contiguous clips, clips of different recordings and `crossfade` transitions are untouched.
  `join_fade_seconds` in the report says what will be applied. The test `test_a_cut_between_words_has_no_click_with_the_join_fade`
  renders a generated tone with and without it and compares the step at the join.

Refusals (`ops.cut_words.*`, below): spans outside the transcript, spans that hold no word, no transcript, an asset the
track does not use, a free track, a track that is locked.


### Cutting silences

`cut_silences` removes dead air from the clips of the main (magnetic) track, using the **stored silence scan** of each
asset (`split-video report --prepare` or `propose` makes it; it is never scanned here). Without a scan it is refused
(`ops.cut_silences.no_scan`).

```json
{"op": "cut_silences", "min_silence": 1.0, "keep": 0.25}
```

- A silence of `min_silence` seconds or more (default 1.0, at least 0.5) is cut, but `keep` seconds (default 0.25, at
  most 2) stay on **each** side so the speech does not run together: a 3 s silence loses 2.5 s.
- Where a stored transcript has a word inside a silence interval (the scan and the words can differ by a few tenths at
  an onset) the cut goes around the word, with the same `keep` on both sides (warning
  `ops.cut_silences.words_in_silence`).
- `asset` limits it to one asset (default: every asset the track plays that has a scan; one without is skipped with
  `ops.cut_silences.no_scan`). The cuts are taken out like `cut_words`: clips split, the track closes the gap (no hole,
  captions made from the clips follow), overlay and audio tracks are not cut. One undo step.
- `results[].detail`: `cuts` (`asset`, `source_start`, `source_end`, `source_seconds`, `silence`), `removed_silences`,
  `source_seconds`, `output_seconds_saved`, `duration_before`, `duration_after`, `warnings`. Run it with `dry_run` to read
  the saving before anything is saved. `timeline_service.cut_silences(...)` is the single-edit form.

See [cleaning up speech](cleanup.md) to combine this with filler and false-start cuts in one call.

### Response

```json
{
  "project": "best-of",
  "revision": 8,
  "action": "edited",
  "dry_run": false,
  "applied": 4,
  "ops": 4,
  "clips": 6,
  "duration": 81.5,
  "tracks": [
    {"id": "9f2c1b7e", "kind": "video", "clips": 5, "end": 81.5},
    {"id": "titles", "kind": "video", "clips": 1, "end": 3.0}
  ],
  "results": [
    {"index": 0, "ok": true, "summary": "trimmed clip 3f9a1c02 to 12.5s..41s", "ids": {"clip": "3f9a1c02", "track": "9f2c1b7e"}},
    {"index": 1, "ok": true, "summary": "added video track titles", "ids": {"track": "titles"}},
    {"index": 2, "ok": true, "summary": "added title cap1 to track titles", "ids": {"clip": "cap1", "track": "titles"}},
    {"index": 3, "ok": true, "summary": "set color on title cap1", "ids": {"clip": "cap1", "track": "titles"}}
  ],
  "warnings": [],
  "ops_hash": "5f0c...e1"
}
```

It has the plan's result shape (`project`, `revision`, `action`, `dry_run`, `clips`, `duration`, `tracks`, `warnings`,
`meta`) with `ops_hash` in place of `plan_hash`. `results` has one entry per op: `ids` are the clip and track the op
touched (for a creating op, the id it made). `ops_hash` is the sha256 of the canonical document (after migration, keys
sorted, no spaces, without `meta`).

**Dry run.** `dry_run: true` returns the same document plus `timeline`: the whole resulting project, exactly what
`show_timeline` returns (the API's `ProjectOut`: tracks, clips with asset, `in_point` / `out_point`, start, transition, text and properties, `revision` being the
predicted one). The rest is exactly what the real call returns. `revision` is a **prediction** (the current revision plus
one), not a reservation: another writer can move the project before you apply. A plan's dry run carries the same
`timeline` key, so an agent reads both the same way.

### Errors

A batch with any problem answers **HTTP 422**, **CLI exit 1** (the report as JSON on stdout, a summary on stderr) or an
**MCP tool error** whose text is the compact report. It has the plan report's shape (`path`, `code`, `message`, `hint`)
and also says how far it got:

```json
{
  "error": "ops_invalid",
  "detail": "the batch has 1 problem; nothing was written",
  "ok": false,
  "errors": [
    {
      "path": "/ops/6/clip",
      "code": "ops.clip.not_found",
      "message": "no clip 'ghost'",
      "hint": "clip ids come from show_timeline, or from the `id` of an add_clip / add_text_clip earlier in this batch"
    }
  ],
  "warnings": [],
  "ops_hash": "5f0c...e1",
  "dry_run": false,
  "applied": 6,
  "results": [
    {"index": 0, "ok": true, "summary": "added clip n1 (a_1579d56d69a5329b 40s..50s) to track 9f2c1b7e", "ids": {"clip": "n1", "track": "9f2c1b7e"}},
    {"index": 6, "ok": false, "summary": "no clip 'ghost'", "ids": {}, "code": "ops.clip.not_found"}
  ]
}
```

`path` is a JSON pointer into the document you sent (`/ops/6/clip`: the `clip` field of the op at index 6). `applied` is
how many ops applied in memory before the batch stopped; **nothing was written** whatever its value. On a dry run the
report also has `timeline`: the project as it stands after the ops that did apply.

**Which problems are reported.**

1. **Shape problems are all reported together**, whatever their position: unknown op, unknown field, wrong type, value out
   of range, a missing required field, bad or repeated `id`s. They need no project, so an agent fixes them in one round
   trip. If there are any, the ops are not tried (`applied` 0), unless `continue_on_error` is on.
2. **Then the ops run in order and the first one the project refuses stops the batch.** Later ops usually depend on
   what the failed op would have done (an id it creates, the position of a clip), so going on would only produce
   misleading follow-on errors. This is the default and what a real run always does.
3. **`continue_on_error` (dry run only)** instead goes on and collects every independent problem. An op that refers to an
   id a failed (or skipped) op was to create is reported as `ops.skipped_dependency` and not tried. It is a diagnostic: an
   op on an existing clip that an earlier failed op was meant to change is still tried against the unchanged project.

A stale `base_revision` is not a batch error: it is the usual **409** / exit code **3** / `revision_conflict` tool error
with `current_revision`, and a missing project the usual not-found error.

Codes are stable and namespaced; SPL-55 folds them into the global error catalogue, so they are not renamed. Where the
problem is the same as one the plan reports, the `plan.*` code is reused (the [plan's catalogue](edit-plan.md#errors)
describes them); field-level problems use the `ops.field.*` family.

| Code | Meaning |
| --- | --- |
| `ops.document.not_object` | The document is not a JSON object. |
| `ops.document.not_json` | The document holds something that is not plain JSON data. |
| `ops.schema_version.missing` / `ops.schema_version.invalid` | No `schema_version` / not an integer. |
| `ops.schema_version.unsupported` | Newer than the server supports, or older than the oldest migration. Nothing else is judged. |
| `ops.schema_version.migration_failed` | A migration raised. |
| `ops.field.unknown` | Unknown field; the hint lists the allowed ones. |
| `ops.field.conflict` | `id` and `chapter` / `marker` / `redaction` both given in a `set_`/`remove_` op with different values (see the alias note under the op table). |
| `ops.field.required` | A required field is missing. |
| `ops.field.type` | Wrong JSON type (also `NaN` / infinity; a boolean is not a number). |
| `ops.field.value` | A field that must have one fixed value does not. |
| `ops.field.enum` | Not one of the allowed values (`kind`, `transition`). |
| `ops.field.range` | A number outside its range (`gain`, `x`, `index` below 0, `duration` below 0.1 for a title, ...). |
| `ops.field.pattern` | `color` is not `#rrggbb`. |
| `ops.field.length` | `text` or an id is too long. |
| `ops.op.unknown` | `op` is not one of the operations; the hint lists them. |
| `ops.op.no_changes` | A `trim_clip`, `set_clip_properties` or `set_text_properties` that gives nothing to change. |
| `ops.ops.empty` / `ops.ops.too_many` | No ops / more than 1000. |
| `ops.project.name_invalid` | Not a usable project name. |
| `ops.project.mismatch` | HTTP only: the body's `project` differs from the URL. |
| `ops.base_revision.conflict` | The request's revision and the document's differ. |
| `ops.continue_on_error.needs_dry_run` | `continue_on_error` without a dry run. |
| `ops.id.invalid` / `ops.id.duplicate` | A malformed `id`; one repeated in the batch or already used in the project. |
| `ops.clip.not_found` / `ops.track.not_found` | No clip / track has that id (yet: an id from a creating op only exists after it ran). |
| `ops.skipped_dependency` | `continue_on_error`: the op uses an id from a failed op, so it was not tried. |
| `ops.index.out_of_range` | `index` / `to_index` is outside the current list. |
| `ops.clip.index_on_free_track` | `index` on a track that places clips with `start`. |
| `ops.clip.move_on_free_track` | `move_clip` on a free track (use `place_clip`). |
| `ops.clip.start_negative` | A start before 0. |
| `ops.clip.not_text` | `set_text_properties` on a media clip. |
| `ops.clip.source_missing` | `trim_clip` on a clip whose asset is not in the asset table (its duration is unknown). |
| `ops.clip.track_kind_mismatch` / `ops.clip.dest_is_magnetic` | `place_clip` to a track of another kind / to the magnetic main track. |
| `ops.cut_words.no_spans` / `ops.cut_words.span_invalid` | `cut_words` with nothing to cut; a span that mixes times and word indexes, lacks one end, or ends before it starts. |
| `ops.cut_words.outside_transcript` / `ops.cut_words.no_words` | A span wholly outside the transcript (or word indexes past its end); a time span that contains the middle of no word. |
| `ops.cut_words.no_transcript` / `ops.cut_words.asset_required` / `ops.cut_words.asset_not_on_track` | The asset has no stored transcript; `asset` omitted while the track uses several; no clip of the track plays that asset. |
| `ops.cut_words.track_not_magnetic` / `ops.cut_words.pad_invalid` / `ops.cut_words.not_on_timeline` | `track` is a free track; `pad` outside 0..0.25; none of the words is in the part of the source the track plays. |
| `ops.cut_silences.no_scan` / `ops.cut_silences.setting_invalid` / `ops.cut_silences.no_media` | `cut_silences` where no asset has a stored silence scan; `min_silence` or `keep` out of range; the track has no media. A free track is `ops.cut_words.track_not_magnetic`. |
| `ops.marker.name` / `ops.marker.anchor` / `ops.marker.not_found` | `add_marker` / `set_marker`: a blank or over-long `name`; `at` or `source_at` missing, both given, or `at` where no main-track clip plays; an unknown marker id. |
| `ops.delete.ripple_required` / `ops.delete.range_invalid` / `ops.delete.range_empty` | `ripple: false` on the main track (it can't hold a gap); `delete_range` without `0 <= start < end`; no clip of the track plays in the span. |
| `ops.keyframes.invalid` / `ops.keyframes.not_applicable` | `set_keyframes`: more than 32 points, a point without numeric `at` and `value`, `at` below 0 or not increasing, a value outside the property's range; a picture property on an audio-track clip, `volume` on a title, `scale` on a title. |
| `ops.detach.not_video` / `ops.detach.not_media` / `ops.detach.no_audio` / `ops.detach.already_detached` | `detach_audio` of a clip on an audio track; of a title; of a clip whose recording has no audio stream; of a clip already linked to a sound clip. |
| `ops.link.count` / `ops.link.not_media` / `ops.link.not_linked` | `link_clips` with fewer than 2 or more than 16 different clips / with a title; `unlink_clips` where none of the clips is linked. |
| `ops.link.range` / `ops.link.cut_offset` | An edit that carried over to a linked clip would leave it outside its source or shorter than 0.1 s; `cut_words` / `cut_silences` over a clip whose linked sound was trimmed or offset against it (unlink first). |
| `ops.track.last_video` | `remove_track` of the only video track. |
| `ops.track.locked` | An edit of a clip on a locked track (or adding to / removing it); `set_track_flags` with `locked: false` first. |
| `ops.chapter.title` / `ops.chapter.anchor` / `ops.chapter.not_found` | `add_chapter` / `set_chapter`: a blank or over-long `title`; `at` or `source_at` missing, both given, or an `at` with no main-track clip under it (and no single recording for `source_at`); a `chapter` id the project does not have. |
| `ops.redaction.span` / `ops.redaction.region` / `ops.redaction.kind` / `ops.redaction.not_found` | `add_redaction` / `remove_redaction`: not `0 <= start < end`; a `blur` or `box` with no `region` or one off the frame (or a `region` on a `mute` or `bleep`); an unknown `kind`; a `redaction` id the project does not have. |
| `ops.track.main_hidden` / `ops.track.hidden_audio` | `hidden` on the main video track / on an audio track (mute those instead). |
| `ops.rule.violated` | A rule of the editor this table does not name yet (the message says which). Not expected. |
| `plan.asset.invalid_id` / `plan.asset.unknown` | `asset` is not an asset id / not in the asset table. |
| `plan.source.unknown` / `plan.source.outside_root` / `plan.clip.media_source_missing` | `source` is not a known asset (never registered by a batch) / escapes the workspace / neither `asset` nor `source`. |
| `plan.clip.audio_only_on_video_track` / `plan.clip.no_audio_for_audio_track` | The asset's streams do not fit the track. |
| `plan.clip.in_after_out` / `plan.clip.out_of_range` / `plan.clip.too_short` / `plan.clip.in_negative` | The source range (or a title's `duration`) is not legal. |
| `plan.clip.crop_invalid` | `set_clip_properties` with a `crop` outside the frame or smaller than 0.02. |
| `plan.clip.field_not_applicable` | `crop` on a text clip or an audio-track clip; `denoise`, `audio_tracks` or `duck` on a title. |
| `ops.clip.audio_tracks_invalid` / `ops.clip.audio_track_unknown` | `audio_tracks` is not 1 to 16 distinct whole numbers from 1 / names a stream the asset does not have. |
| `plan.clip.start_on_magnetic_track` | `start` on a back-to-back track. |
| `plan.clip.overlap` | The clip would overlap another on a free track. |
| `plan.clip.crossfade_first` / `plan.clip.crossfade_on_free_track` | A crossfade on a first clip / on a free track. |
| `plan.clip.transition_duration` / `plan.clip.transition_too_long` | Crossfade with no duration / longer than the room the neighbours leave. |
| `plan.clip.text_required` / `plan.clip.text_on_main_track` / `plan.clip.text_on_audio_track` | Blank text; titles belong on a non-magnetic video track. |

Warnings (never block): `plan.clip.transition_duration_ignored` (a `duration` on a `cut`). `cut_words` warns with `ops.cut_words.partly_outside` (a span reaches past the transcript), `ops.cut_words.long_pause` (the cut contains a pause over 2 s), `ops.cut_words.partly_on_timeline`, `ops.cut_words.sliver_dropped` and `ops.cut_words.other_tracks`. `cut_silences` warns with `ops.cut_silences.no_scan` (an asset skipped), `ops.cut_silences.words_in_silence`, `ops.cut_words.sliver_dropped` and `ops.cut_words.other_tracks`.
Warnings (never block): `plan.clip.transition_duration_ignored` (a `duration` on a `cut`). `cut_words` warns with `ops.cut_words.partly_outside` (a span reaches past the transcript), `ops.cut_words.long_pause` (the cut contains a pause over 2 s), `ops.cut_words.partly_on_timeline`, `ops.cut_words.sliver_dropped` and `ops.cut_words.other_tracks`.

## Examples

**Try, then commit.** Ask what a batch would do, read `timeline`, then send the same document without `dry_run`:

```sh
split-video apply-ops edit.json --root /data --dry-run --json | jq '.timeline.tracks[0].clips | length'
split-video apply-ops edit.json --root /data --base-revision 7
```

**Find every mistake at once** (dry run with `continue_on_error`; the second op depends on the failed first one):

```json
{
  "schema_version": 1, "project": "best-of", "continue_on_error": true,
  "ops": [
    {"op": "add_clip", "id": "c9", "asset": "a_0000000000000000"},
    {"op": "trim_clip", "clip": "c9", "out": 5},
    {"op": "remove_clip", "clip": "nope"}
  ]
}
```

answers `plan.asset.unknown` at `/ops/0/asset`, `ops.skipped_dependency` at `/ops/1` and `ops.clip.not_found` at
`/ops/2/clip`.

**A title over the best moment**, a new overlay track and a picture-in-picture, referring to what the batch creates:

```json
{
  "schema_version": 1, "project": "short-001", "base_revision": 4,
  "ops": [
    {"op": "add_track", "id": "ov", "kind": "video"},
    {"op": "add_clip", "id": "cam", "asset": "a_89abcdef01234567", "track": "ov", "in": 3600, "out": 3630, "start": 0},
    {"op": "set_clip_properties", "clip": "cam", "scale": 0.3, "x": 0.8, "y": 0.18, "muted": true},
    {"op": "add_text_clip", "id": "cap", "track": "ov", "text": "Wait for it", "duration": 3, "start": 1}
  ]
}
```

**An L cut** (the speaker is still heard over the next shot): cut the picture, give each half its sound, then let the
first sound run on and start the second one later. Here `c1` starts at 0 on the timeline and at 0 in its recording, so the
cut at 20 s is second 20 of the recording:

```json
{
  "schema_version": 1, "project": "interview", "base_revision": 9,
  "ops": [
    {"op": "split_clip", "clip": "c1", "at": 20.0, "id": "c2"},
    {"op": "detach_audio", "id": "voice1", "clip": "c1"},
    {"op": "detach_audio", "id": "voice2", "clip": "c2"},
    {"op": "trim_clip", "clip": "voice2", "in": 22.5, "linked": false},
    {"op": "trim_clip", "clip": "voice1", "out": 22.5, "linked": false}
  ]
}
```

The pictures cut at 20 s; the first sound plays to 22.5 s and the second starts there (a free track keeps content in place
when its start edge moves, so nothing shifts). The second sound is trimmed first because a lane refuses overlaps. A J cut is the mirror image. Later `linked` edits of either pair keep the
2.5 s between sound and picture. Trimming `voice1` without `linked: false` would also trim `c1`.

## Versioning

The policy is the plan's: `schema_version` is an integer and the schema file is named after it
(`edit-ops.v1.schema.json`).

- **Additive, optional fields keep the version** (and a new op is additive). A document that was valid stays valid.
- **Any breaking change bumps the version**: removing or renaming an op or field, changing a default or a meaning,
  making an optional field required, tightening a range.
- **The server rejects a `schema_version` newer than it supports** (`ops.schema_version.unsupported`, and nothing else is
  judged).
- **Older versions are accepted through `edit_ops.migrate_ops(doc)`**, which runs `MIGRATIONS[n]` (version n to n+1) until
  the document is current, before validation and hashing. There is nothing older than version 1 yet; a test drives the
  seam with a made-up version 0.
- Unknown ops and fields stay errors within a version.
- Error codes are never renamed or reused for something else within a version.

## Limits

1000 ops per document. A clip is at least 0.1 s; text at most 1000 characters. Every op is cheap (an in-memory edit): a
200-op batch dry-runs and applies in about 45 ms on either store.

## Chapters

`add_chapter`, `set_chapter` and `remove_chapter` keep the project's chapter list (the timeline view shows it as
`chapters`: `id`, `title`, `asset`, `at`, `start`, `status`). A chapter is anchored to `at` seconds into an `asset`,
not to a time in the finished video; `start` is worked out from the main-track clips each time it is read, so
cutting, trimming or moving clips re-times the chapters with no further edit. A chapter whose moment no clip shows
any more has `status: "removed"` and `start: null`: it stays in the file (undoing the cut brings it back) and is left
out of what is published. Pick chapters from the transcript by `source_at`, before or after deciding what to keep.
When a cut (`cut_words`, `cut_silences` and so `apply_cleanup`, `delete_range`, `remove_clip`) takes out the exact
second a chapter points at, the chapter moves to the next kept moment of the same recording instead of being
dropped: its `source_at` becomes the next second a main-track clip of that asset starts at. A chapter with nothing
after the cut keeps `status: "removed"`. `cut_words` and `cut_silences` list the moved chapters as `chapters_moved`
(`id`, `title`, `asset`, `from`, `to`, seconds of the recording) in their `detail`, and every such cut adds a
`ops.cut_words.chapters_moved`, `ops.cut_silences.chapters_moved` or `ops.chapters_moved` warning, so a dry run shows
it before anything is written.
Replacing a project with a plan (`"mode": "replace"`) keeps its chapters. Clip speed is not in the model yet; when it
lands the chapter times follow it.

### Markers

`add_marker`, `set_marker` and `remove_marker` keep the project's markers (the timeline view shows them as `markers`:
`id`, `name`, `asset`, `at`, `start`, `status`, in order of time). They are stored and re-timed exactly like chapters:
anchored to `at` seconds into an `asset`, so cutting, trimming or moving clips moves them with their content, and a
marker whose moment was cut is `removed` until the cut is undone. Markers are flags for the editor and never reach the
export. Replacing a project with a plan keeps its markers. They are saved in the project file (format version 10; a
version 9 file loads unchanged, a build that only knows version 9 drops the markers when it saves). Snapping the
playhead to markers is the editor's job: the ruler reads `markers[].start`.

### Keyframes

`set_keyframes` makes one property of one clip change over time: `x`, `y` (the clip's centre as a fraction of the frame),
`scale`, `opacity` or `volume` (a multiplier like `gain`). Between two keyframes the render interpolates linearly; before the
first and after the last the value is held. While a property has keyframes its static value (`x`, `gain`, ...) is ignored
(a muted clip stays silent). Times are seconds into the source, the same unit as `in` and `out`, so trimming or splitting
a clip never moves a keyframe against its picture; a keyframe outside the part the clip plays still shapes the curve
(the clip starts part-way along it). On the main track a clip with picture keyframes is drawn on the black frame like a
placed clip. The timeline view lists them per clip as `keyframes: {property: [{at, value}]}`. `opacity` is applied per
pixel by ffmpeg's `geq`, which is slower than a fixed opacity; keep opacity animation to short overlays. Easing curves are
not supported. Clips carry them in the project file (format version 11; a build that only knows version 10 drops them).

### The YouTube chapter list

`split-video compose chapters <project> [--intro-title TEXT] [--json]`, the MCP tool `export_chapters(name, intro_title)` and
`GET /api/v1/compose/projects/{name}/chapters/export?intro_title=` return the same document:
`{ok, text, duration, chapters: [{id, start, timestamp, title, duration}], problems: [{code, message, chapter}], dropped}`.
`text` is one `m:ss title` line per chapter (`h:mm:ss` throughout for a video of an hour or more), ready to paste into
a description; it is filled in even when `ok` is false. `ok` is false while YouTube would ignore the list:

| Problem | Rule |
|---|---|
| `chapters.first_not_zero` | the first chapter must start at 0:00 (`intro_title` adds one there) |
| `chapters.too_few` | at least 3 chapters |
| `chapters.too_short` | every chapter at least 10 s, the last counted to the end of the video; the problem names the chapter |
| `chapters.same_second` | two chapters cannot start in the same second |

Chapters whose moment was cut are left out and their ids are in `dropped`. The CLI prints the text, the problems go to
stderr and the exit code is 1 when `ok` is false (HTTP and MCP return 200 with `ok: false`). Nothing is uploaded.
