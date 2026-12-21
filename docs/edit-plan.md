# Edit plans: build a whole timeline from one JSON document

An agent that wants a highlights reel should not make fifty single edits. It writes one **plan** (sources, in/out,
order, transitions, titles, tracks) and `apply_plan` creates or replaces the timeline project with it. The plan is the
central contract between an agent and the editor, so it is versioned, strict and published as a JSON Schema.

- **Atomic.** The whole project is built in memory and saved with one `ProjectStore.save_timeline`. A plan with any
  problem creates and changes nothing, and a failed save leaves the previous project as it was.
- **Every error at once.** An invalid plan is answered with *all* its problems (`path`, stable `code`, `message`,
  `hint`), not the first one, so an agent fixes the document in one round trip.
- **Strict.** Unknown fields are errors that name the field and list the allowed ones.
- **Same JSON everywhere.** HTTP, CLI and MCP return identical documents.

| Surface | Call |
| --- | --- |
| HTTP | `PUT /api/v1/compose/projects/{name}/plan[?dry_run=true]`, body = the plan, optional `If-Match: "<revision>"`. `GET /api/v1/schemas/edit-plan` serves the schema. |
| CLI | `split-video apply-plan <plan.json or -> [--root DIR] [--base-revision N] [--dry-run] [--json]` (`-` reads stdin; inline JSON starting with `[` or `{` works too, as for every CLI option that takes JSON: `--selection`, `--keep-file`, `--dead-file`, `--clips`, `apply-ops`, `compose render-many`). `split-video plan-schema` prints the schema. |
| MCP | `apply_plan(plan, dry_run, base_revision)`, `get_edit_plan_schema()` |
| Python | `edit_plan.validate_plan(media, plan, store=None) -> PlanReport`, `edit_plan.build_timeline(media, plan) -> Project`, `edit_plan.apply_plan(media, store, plan, dry_run=False, base_revision=None) -> dict`, `edit_plan.migrate_plan(doc)`, `edit_plan.highlights_to_plan(result, project=...)` |

The engine is `src/split_video/edit_plan.py`. The schema is generated from the same field tables the validator reads and
committed as [`docs/schemas/edit-plan.v1.schema.json`](schemas/edit-plan.v1.schema.json) (JSON Schema draft 2020-12;
`make schemas` regenerates it, CI and a test check that it is current).

In the HTTP route the URL names the project: `project` may be left out of the body, and a different one is a
`plan.project.mismatch` error. The revision may be sent as `If-Match` (HTTP), `--base-revision` (CLI), `base_revision`
(MCP) or inside the plan; if two of them are given they must agree (`plan.base_revision.conflict`).

## The format (`schema_version` 1)

```json
{
  "schema_version": 1,
  "project": "best-of",
  "mode": "create",
  "tracks": [
    {"kind": "video", "clips": [{"asset": "a_0123456789abcdef", "in": 12.5, "out": 41}]}
  ]
}
```

### Plan

| Field | Type | |
| --- | --- | --- |
| `schema_version` | integer, required | `1`. See [versioning](#versioning). |
| `project` | string, required | Name of the timeline project (no `/`, not starting with `.`). |
| `mode` | `"create"` (default) or `"replace"` | `create` fails if the project exists. `replace` rewrites an existing project. |
| `base_revision` | integer or null | Mode `replace`: the revision the plan was written against (from `show_timeline` / `compose show`). If the project has moved on: HTTP 409, CLI exit 3, MCP `revision_conflict`, nothing written. Not allowed in `create`. |
| `replace_unconditionally` | boolean, default false | Mode `replace` only: overwrite whatever revision is stored, losing any edit made since you looked. The explicit, loudly named alternative to `base_revision`. Giving both is `plan.replace.ambiguous`. |
| `tracks` | array, required | 1 to 16 tracks, bottom to top: a later video track draws over an earlier one. At least one must be a video track. |
| `meta` | object | Free-form notes for yourself. Echoed in the response, never stored, never validated, not part of `plan_hash`. |

**Replace rule.** Replacing an existing project must carry `base_revision` (409 on mismatch, like every other write) or
`"replace_unconditionally": true`. Replacing a project that does not exist is `plan.project.not_found`; use `create`. A replace keeps the project's canvas (the output ratio); the plan does not carry one, set it with
`set_canvas`.

### Track

| Field | Type | |
| --- | --- | --- |
| `id` | string | Optional. Generated deterministically from the plan when absent. |
| `kind` | `"video"` or `"audio"`, required | |
| `magnetic` | boolean | A magnetic track keeps its clips back to back in list order (the main track) and supports crossfades. Other tracks place clips with `start` and may not overlap. Default: true for the first video track, false for every other track. |
| `clips` | array | The clips, in list order. An empty or missing list is only a warning. |

### Clip

Field names are the `Clip` model's, with `in` / `out` as the one spelling of the source range (no aliases).

| Field | Type | |
| --- | --- | --- |
| `id` | string | Optional; generated when absent. Unique among clips. Letters, digits, `_`, `-`, `.`, at most 64 characters. |
| `kind` | `"media"` (default) or `"text"` | |
| `asset` | string | Media clips: an asset id (`a_` + 16 hex digits, from `list_assets`). Preferred. |
| `source` | string | Media clips: a path relative to the workspace root that is *already an asset* (`scan_library` registers files). Used only when `asset` is absent; with both and they disagree, the asset wins and there is a `plan.clip.source_mismatch` warning. One of the two is required. |
| `in` | number, default 0 | Seconds into the source where the clip starts. |
| `out` | number | Seconds into the source where it ends. Default for media: the end of the asset. **Required for text clips**, where `out - in` is how long the title shows. |
| `start` | number | Where the clip begins on the timeline. Only on non-magnetic tracks (an error on a magnetic one). Default: right after the previous clip on the track, so a track of clips without `start` is laid end to end. |
| `transition` | `"cut"` (default) or `"crossfade"` | How the clip joins the one before it. Crossfades only on magnetic tracks and never on the first clip. |
| `transition_duration` | number, default 0 | Crossfade seconds; required above 0 with `crossfade`. Must fit in the room the neighbouring clips leave. |
| `fade_in`, `fade_out` | number 0..10, default 0 | Media clips: seconds over which the picture fades up from black (an overlay from transparent) and the sound ramps up from the clip's start, and down to its end. Together at most the clip's length (`plan.clip.fade_too_long`); a title cannot fade (`plan.clip.field_not_applicable`). Not a transition: a fade is on one clip, a crossfade joins two. |
| `speed` | number 0.25..4, default 1 | Media clips: playback speed. The clip plays its `in`..`out` stretch this many times as fast (pitch of the sound kept), so it lasts `(out - in) / speed` on the timeline; every `start`, overlap and crossfade check uses that length. A title cannot change speed (`plan.clip.field_not_applicable`). See [Clip speed](compose.md#clip-speed). |
| `denoise` | number 0..1, default 0 | Media clips: noise reduction strength for the clip's sound (0 = off). See [Noise reduction and audio tracks](compose.md#noise-reduction-and-audio-tracks). |
| `audio_tracks` | array of whole numbers from 1, or `null` | Media clips: which audio streams of the source to play, mixed, numbered as in the asset's `audio_tracks`. Absent or `null`: all of them. |
| `duck` | number 0..18, default 0 | Media clips: dB the clip's sound is lowered by, about, while the main track's sound is loud (music under speech); 0 = off, no effect on the main track. See [Loudness and ducking](compose.md#loudness-and-ducking). |
| `gain` | number 0..4, default 1 | Volume multiplier. |
| `muted` | boolean | |
| `x`, `y` | number 0..1, default 0.5 (text: `y` 0.85) | Overlay centre as a fraction of the frame. |
| `scale` | number 0.05..4, default 1 | Overlay width as a fraction of the frame width. |
| `opacity` | number 0..1, default 1 | |
| `brightness` | number -1..1, default 0 | ffmpeg `eq` semantics. |
| `contrast`, `saturation` | number 0..3, default 1 | |
| `crop` | object `{"x","y","w","h"}` | Media clips on video tracks: the part of the source frame to show, as fractions of the frame, origin top-left. Absent = the whole frame. `x`, `y` in 0..1, `w`, `h` from 0.02 to 1, `x + w` and `y + h` at most 1 (an error `plan.clip.crop_invalid` otherwise). Applied before the clip is scaled to fit the output frame, so for a vertical short compute it with the `crop_for_aspect` helper (CLI `compose crop --aspect 9:16`, MCP `set_clip_crop`, `GET /api/v1/assets/{id}/reframe?aspect=9:16`) instead of by hand, and render at the same aspect (`render --size 1080x1920`) so it fills the frame. |
| `text` | string, at most 1000 characters | Text clips only, required, not blank. |
| `font_size` | number 0.01..0.5, default 0.08 | Text clips only: fraction of the frame height. |
| `color` | `#rrggbb`, default `#ffffff` | Text clips only. |

Rules that need the project or the asset table (and so are not in the JSON Schema, only reported with codes): the asset
exists; an audio-only asset cannot go on a video track and a silent one not on an audio track; `in` < `out` <= the
asset's duration and at least 0.1 s long; clips on a non-magnetic track do not overlap; text goes on a video track that
is not magnetic; at most 2000 clips in the whole plan. The numeric limits and the crossfade rule are the editor's own
(`timeline_ops`), the same ones single edits obey.

### Response

```json
{
  "project": "best-of",
  "revision": 1,
  "action": "created",
  "dry_run": false,
  "clips": 5,
  "duration": 7.5,
  "tracks": [
    {"id": "9f2c1b7e", "kind": "video", "clips": 3, "end": 7.5},
    {"id": "4be0a1d3", "kind": "video", "clips": 1, "end": 3.0},
    {"id": "c7a815f2", "kind": "audio", "clips": 1, "end": 5.0}
  ],
  "warnings": [],
  "plan_hash": "5f0c...e1",
  "meta": {"by": "agent"}
}
```

`action` is `created` or `replaced`. `plan_hash` is the sha256 of the canonical plan (after migration, keys sorted, no
spaces, without `meta`): the same plan always gives the same hash and the same generated ids, so applying a plan twice
is detectable. With `dry_run` nothing is written and `revision` is the one the write would produce (a prediction, not a
reservation); the rest of the document is exactly what the real call returns, plus `timeline`: the whole resulting
project (what `show_timeline` returns: tracks, clips with their asset, in/out, start, transition, text and
properties), so an agent can inspect it before committing. A real call omits `timeline` (it can be large).

### Errors

A plan with any problem answers **HTTP 422**, **CLI exit 1** (the report is printed as JSON on stdout, a summary on
stderr) or an **MCP tool error** whose text is the compact report:

```json
{
  "error": "plan_invalid",
  "detail": "the plan has 2 problems; nothing was written",
  "ok": false,
  "errors": [
    {
      "path": "/tracks/0/clips/3/out",
      "code": "plan.clip.out_of_range",
      "message": "out point 400s is past the end of the source (300s)",
      "hint": "the asset is 300s long"
    },
    {
      "path": "/tracks/1/clips/0/asset",
      "code": "plan.asset.unknown",
      "message": "unknown asset 'a_0000000000000000'",
      "hint": "list_assets shows the known assets; scan_library registers new files"
    }
  ],
  "warnings": [],
  "plan_hash": "5f0c...e1"
}
```

`path` is a JSON pointer into the plan you sent (`""` is the whole document). `code` is stable and namespaced; SPL-55
folds these into the global error catalogue, so codes are not renamed. A stale `base_revision` is not a plan error: it
is the usual **409** / exit code **3** / `revision_conflict` tool error with `current_revision`.

| Code | Meaning |
| --- | --- |
| `plan.document.not_object` | The plan is not a JSON object. |
| `plan.document.not_json` | The plan holds something that is not plain JSON data. |
| `plan.schema_version.missing` | No `schema_version`. |
| `plan.schema_version.invalid` | `schema_version` is not an integer. |
| `plan.schema_version.unsupported` | Newer than the server supports, or older than the oldest migration. Nothing else is judged. |
| `plan.schema_version.migration_failed` | A migration raised. |
| `plan.field.unknown` | Unknown field; the hint lists the allowed ones. |
| `plan.field.required` | A required field is missing. |
| `plan.field.type` | Wrong JSON type (also `NaN` / infinity). |
| `plan.field.value` | A field that must have one fixed value does not. |
| `plan.field.enum` | Not one of the allowed values (`mode`, track `kind`, clip `kind`, `transition`). |
| `plan.field.range` | A number outside its range (`gain`, `x`, `in` below 0, ...). |
| `plan.field.pattern` | `color` is not `#rrggbb`. |
| `plan.field.length` | `text` or an id is too long. |
| `plan.project.name_invalid` | Not a usable project name. |
| `plan.project.mismatch` | HTTP only: the body's `project` differs from the URL. |
| `plan.project.exists` | Mode `create` and the project exists. |
| `plan.project.not_found` | Mode `replace` and there is no such project. |
| `plan.mode.field_not_applicable` | `base_revision` or `replace_unconditionally` in mode `create`. |
| `plan.replace.needs_base_revision` | Replace without `base_revision` or `replace_unconditionally`. |
| `plan.replace.ambiguous` | Both `base_revision` and `replace_unconditionally`. |
| `plan.base_revision.conflict` | The request's revision and the plan's differ. |
| `plan.tracks.empty` / `plan.tracks.too_many` / `plan.tracks.no_video` | No tracks, more than 16, or no video track. |
| `plan.clips.too_many` | More than 2000 clips in total (clips are then not examined further). |
| `plan.id.duplicate` / `plan.id.invalid` | A repeated or malformed `id`. |
| `plan.clip.media_source_missing` | A media clip with neither `asset` nor `source`. |
| `plan.clip.field_not_applicable` | A text-only field on a media clip, or `asset` / `source` / `crop` on a text clip, or `crop` on an audio-track clip, or `denoise` / `audio_tracks` / `duck` on a text clip. |
| `plan.clip.crop_invalid` | `crop` outside the frame or smaller than 0.02 (see the `crop` row). |
| `plan.clip.audio_tracks_invalid` / `plan.clip.audio_track_unknown` | `audio_tracks` is not distinct whole numbers from 1 / names a stream the asset does not have. |
| `plan.asset.invalid_id` / `plan.asset.unknown` | Not an asset id / not in the asset table. |
| `plan.source.unknown` / `plan.source.outside_root` | The path is not a known asset (hint: `scan_library`) / escapes the workspace. |
| `plan.clip.audio_only_on_video_track` / `plan.clip.no_audio_for_audio_track` | The asset's streams do not fit the track. |
| `plan.clip.in_after_out` / `plan.clip.out_of_range` / `plan.clip.too_short` / `plan.clip.in_negative` | The source range is not legal for the asset. |
| `plan.clip.start_on_magnetic_track` | `start` on a back-to-back track. |
| `plan.clip.overlap` | Overlaps an earlier clip on a non-magnetic track. |
| `plan.clip.crossfade_first` / `plan.clip.crossfade_on_free_track` | A crossfade on a first clip or on a non-magnetic track. |
| `plan.clip.transition_duration` / `plan.clip.transition_too_long` | Crossfade with no duration / longer than the room the neighbours leave. |
| `plan.clip.fade_too_long` | `fade_in` + `fade_out` longer than the clip. |
| `plan.clip.text_required` / `plan.clip.text_on_main_track` / `plan.clip.text_on_audio_track` | Blank text; titles belong on a non-magnetic video track. |
| `plan.internal` | The checks passed but the layout failed. A bug: report the plan. |

Warnings (never block): `plan.track.empty`, `plan.clip.source_mismatch`, `plan.clip.transition_duration_ignored`
(a duration on a cut), `plan.project.replaces_existing` (what the replace overwrites).

## A condensed plan to a target length

To cut a long recording down to, say, 15 minutes, you choose the spans to keep (highlight candidates, or any
`{start, end}` seconds) and the engine builds the plan and tells you what it did before anything is written.
Picking the spans is not its job.

| Surface | Call |
| --- | --- |
| HTTP | `POST /api/v1/assets/{id}/condensed-plan`, JSON body (below), optional `If-Match` for a replace |
| CLI | `split-video condense TARGET --keep 2:00-5:30 --keep 40:00-44:10 --target-length 15:00 --project reel [--apply] [--json]` (or `--video v.mp4` instead of `--project`, see below; `--keep-file spans.json` takes a `highlights --json` result as it is) |
| MCP | `condensed_plan(asset, keep, target_seconds, project or video, ...)` |
| Python | `condensed_plan.build_condensed_plan(media, store, asset_id, keep, target_seconds, project, ...)` |

Body fields: `project`, `keep` (`[{start, end}]`), `target_seconds`, and optionally `dead_mode` (`cut`, the default,
or `keep`), `dead_stretches` (`[{start, end}]` to use instead of the lookup), `dead_preset`, `order` (`source`,
default, or `given`), `tolerance_seconds` (default 5% of the target), `mode`, `base_revision`,
`replace_unconditionally`, `apply`, and the join style below (`transition`, `transition_duration`, `joins`). CLI flags
are `--dead cut|keep`, `--dead-file`, `--dead-preset`, `--order`, `--tolerance`, `--mode`, `--base-revision`,
`--replace-unconditionally`, `--apply`, `--transition`, `--transition-duration`, `--join`.

### Into the recording's own timeline, and the review in the editor

`video` (HTTP body, CLI `--video`, MCP argument; a path in the library) replaces `project`: the plan is made against
that recording's own timeline, the one the editor shows (`list_timelines` does not list it). The dry run reports the
result as usual; `apply` replaces the timeline's clips in ONE undoable edit and keeps its canvas, chapters, markers,
redactions, links and loudness. `base_revision` (or `If-Match`, `--base-revision`) is then the timeline's revision from
`show_timeline with video` / `compose show --video`; a stale one is a `revision_conflict` on the dry run and on apply, and
nothing is written. `mode` and `replace_unconditionally` do not apply. `apply_plan` takes the same `video` (CLI
`apply-plan --video`, MCP `apply_plan(video=...)`) for a plan you wrote yourself: its `project` and `mode` are ignored.

The editor uses this for **Review as a plan** in the Highlights tab: the sections still in play are listed with a
toggle and editable edges, every change asks the dry run again so the totals are the engine's, and Apply sends the
same request with `apply` and the page's revision. A plan an agent wants a human to look at is therefore passed as
spans (`keep`) rather than held in a file: nothing is stored between the dry run and the apply.

**It is a dry run unless `apply` is true.** The dry run writes nothing but checks the plan the way `apply_plan` does
(so `mode: create` on a project that exists is `plan.invalid` already here). With `apply` the same plan is applied
atomically and `applied` holds `apply_plan`'s result; the timeline renders like any other.

How the spans become clips, in order:

1. Each span is clipped to the asset; one wholly outside is dropped (`outside_asset`).
2. `order: source` sorts the spans and merges overlapping or touching ones. `order: given` keeps your order and
   merges nothing (an overlap is a warning, since that part would play twice).
3. Dead stretches are looked up with [`find_dead_stretches`](analysis.md) (or taken from `dead_stretches`) and, in
   `cut` mode, removed from inside the kept spans, which splits a span in two when the stretch is in its middle.
   Without a transcript or scene data the lookup is skipped with a `condensed.dead_unavailable` warning. In `keep`
   mode they stay in and are only reported (`left_in_seconds`).
4. A piece shorter than 0.1 s (the shortest clip) is dropped as `too_short` and listed in `dropped`.
5. Nothing left is the error `plan.empty` (HTTP 422, CLI exit 1).
6. Every join between two spans (a jump cut, including the two sides of a cut dead stretch) is a plain cut unless
   you choose otherwise: see "Transitions at the joins" below.
7. Silences (optional): `silences` (`{"min_silence": 1.0, "keep": 0.25}`, `{}` for those defaults; CLI
   `--trim-silences [--min-silence S] [--silence-keep S]`) also trims the recording's stored silences out of the kept
   pieces, with the rules of `cut_silences`. `target`, `totals.output` and `spans` are then the length after trimming, so
   a plan can be sized to hit the target without a second pass; the report's `silences` says how much went
   (`{min_silence, keep, cuts, cut_seconds, output_before, output_after}`, otherwise `null`) and `totals.cut_silence`
   adds it up. Applying gives the same clips as a plan without `silences` followed by `apply_cleanup` /
   `cut_silences`; a span the trim splits joins as plain cuts, and `joins[].at` counts the trimmed spans. It needs a
   stored silence scan (`report --prepare`), otherwise it is a 422 / exit 1 / tool error.

```json
{
  "version": 1, "asset": "a_...", "project": "reel", "dry_run": true, "order": "source",
  "target": {"seconds": 900, "tolerance": 45, "status": "over_target", "difference": 63.5},
  "totals": {"asset": 3600, "kept": 963.5, "cut": 2636.5, "cut_dead": 40, "cut_silence": 0, "sped_up": 0,
             "output": 963.5},
  "silences": null,
  "spans": [{"index": 0, "source_start": 120, "source_end": 300, "duration": 180,
             "output_start": 0, "output_end": 180, "from": [2, 0],
             "transition": "cut", "transition_duration": 0}],
  "dropped": [{"from": [3], "start": 10, "end": 10.05, "duration": 0.05, "reason": "too_short"}],
  "dead_stretches": {"mode": "cut", "source": "found", "spans": [], "cut_seconds": 40, "left_in_seconds": 0},
  "warnings": [{"code": "condensed.over_target", "message": "...", "hint": "..."}],
  "plan": {"schema_version": 1, "project": "reel", "mode": "create", "tracks": []},
  "plan_check": {"clips": 5, "duration": 963.5, "revision": 1, "action": "created", "plan_hash": "...", "warnings": []},
  "applied": null
}
```

`target.difference` is output minus target and `status` is `on_target` within the tolerance, else `over_target` or
`under_target`; **over or under is a warning, never an error**. `totals.cut` is everything of the recording that is
not in the output; `cut_dead` is the part of that removed from inside kept spans as dead stretches. `from` lists the
indexes into `keep` each span came from. `sped_up` is always 0: a condensed plan cuts or keeps dead stretches and does not
speed spans up (a clip's `speed` is set separately, see [Clip speed](compose.md#clip-speed)); the field is there so the
shape does not change if it ever does. Warning codes: `condensed.over_target`, `condensed.under_target`, `condensed.span_clipped`,
`condensed.span_dropped`, `condensed.overlap`, `condensed.dead_unavailable`, `condensed.transition_shortened`, plus the
plan's own.

### Transitions at the joins

A condensed edit has many joins, and a hard cut, a crossfade and a fade feel different. `transition` sets the style of
every join (`cut`, the default, or `crossfade`), `transition_duration` the crossfade's seconds (default 0.5, above 0 and
at most 10), and `joins` overrides single joins:

```json
{"transition": "crossfade", "transition_duration": 0.75, "joins": [{"at": 3, "transition": "cut"}, {"at": 5, "transition": "crossfade", "duration": 1.5}]}
```

`at` is the `index` of the span the join leads into, as the dry run reports it (from 1: the first span has nothing
before it), so read the dry run, then name the joins you want different. CLI: `--transition crossfade
--transition-duration 0.75 --join 3:cut --join 5:crossfade:1.5`. Every span in the report says how it joins the one before
(`transition`, `transition_duration`), and the plan has `transition` / `transition_duration` on the clips that crossfade,
so what you see in the dry run is what renders.

A crossfade overlaps the end of the span before with the start of this one, so each makes the output its length
shorter: `totals.kept` is the source time kept and `totals.output` the length of the video, and the target is compared
with the output. A crossfade that would not fit is shortened to half of the shorter neighbouring span
(warning `condensed.transition_shortened`). Only the existing styles exist (`cut` and `crossfade`); a join made later by
`cut_words` or `apply_cleanup` is a cut with a 20 ms audio fade, and `set_transition` changes any single join afterwards.
A clip can also fade in from and out to black on its own (`fade_in`, `fade_out`, see the clip table above).

## Rendering is not part of the plan

A plan says *what to cut*: which clips, in which order, with which crop. *How to export it* (the size, frame rate and
encoder of an export preset such as `vertical-1080`, and whether a picture of another aspect is letterboxed or
cropped to fill the frame) is chosen when you render: `split-video compose render <project> --preset vertical-1080
[--fit crop] [--size WxH]`, the `preset`, `fit`, `width` and `height` fields of the render request, or the same
arguments of the MCP tool `render_timeline`. Precedence for the frame size: explicit size, then preset, then the first
clip's size. `split-video presets` / `GET /api/v1/presets` / `list_export_presets` list the presets. The same plan can
be rendered to several destinations without changing it.

Burned-in captions are a render option in the same way: `--captions <style>` (with `--caption-range`, ...), the
`captions` and `caption_*` fields of the render request and the `captions` argument of `render_timeline`. They are
derived at render time from the assets' transcripts, so they are not in the plan or the project file, and the same plan
can be rendered with or without them. `split-video caption-styles` / `GET /api/v1/caption-styles` / `list_caption_styles`
list the styles.

## Examples

**Minimal.** One clip, one track:

```json
{
  "schema_version": 1,
  "project": "one",
  "tracks": [{"kind": "video", "clips": [{"asset": "a_0123456789abcdef"}]}]
}
```

**Highlights reel**, from `suggest_highlights` candidates (whose `start` / `end` are asset seconds, so they are `in` /
`out`), with crossfades, a title and a music bed. Asset ids are made up here; use yours from `list_assets`:

```json
{
  "schema_version": 1,
  "project": "stream-highlights",
  "tracks": [
    {
      "kind": "video",
      "clips": [
        {"asset": "a_0123456789abcdef", "in": 2000.0, "out": 2040.0},
        {"asset": "a_0123456789abcdef", "in": 5230.5, "out": 5262.0, "transition": "crossfade", "transition_duration": 1.0},
        {"asset": "a_0123456789abcdef", "in": 9100.0, "out": 9130.0, "transition": "crossfade", "transition_duration": 1.0}
      ]
    },
    {
      "kind": "video",
      "magnetic": false,
      "clips": [
        {"kind": "text", "text": "The deploy that failed", "start": 0, "out": 3, "font_size": 0.07},
        {"kind": "text", "text": "Fixed it live", "start": 38, "out": 41, "color": "#ffcc00"}
      ]
    },
    {
      "kind": "audio",
      "magnetic": false,
      "clips": [{"asset": "a_fedcba9876543210", "in": 0, "out": 100, "gain": 0.3}]
    }
  ],
  "meta": {"note": "three best moments, 1 s crossfades"}
}
```

In Python the first track comes from `edit_plan.highlights_to_plan(suggest_highlights(...), project="stream-highlights",
crossfade=1.0)`. From a shell, `jq` does the same job:

```sh
split-video highlights stream.mp4 --json --root /data \
  | jq '{schema_version: 1, project: "best-of",
         tracks: [{kind: "video",
                   clips: [.asset as $a | .candidates | sort_by(.start)[] | {asset: $a, in: .start, out: .end}]}]}' \
  | split-video apply-plan - --root /data
```

**Vertical short skeleton.** A main clip cropped to the centre 9:16 of a 1920x1080 recording (compute `crop`
with `crop_for_aspect`; here `w` = 9/16 * 1080 / 1920), a picture-in-picture reaction cam and a caption. Render it
with `split-video compose render short-001 --size 1080x1920`:

```json
{
  "schema_version": 1,
  "project": "short-001",
  "mode": "replace",
  "base_revision": 4,
  "tracks": [
    {"kind": "video", "clips": [{"asset": "a_0123456789abcdef", "in": 3600, "out": 3630, "crop": {"x": 0.342188, "y": 0, "w": 0.316406, "h": 1}}]},
    {
      "kind": "video",
      "magnetic": false,
      "clips": [
        {"asset": "a_89abcdef01234567", "in": 3600, "out": 3630, "start": 0, "scale": 0.3, "x": 0.8, "y": 0.18, "muted": true},
        {"kind": "text", "text": "Wait for it", "start": 1, "out": 4, "y": 0.8, "color": "#ffffff"}
      ]
    }
  ]
}
```

## Versioning

`schema_version` is an integer, and the schema file is named after it (`edit-plan.v1.schema.json`).

- **Additive, optional fields keep the version.** A plan that was valid stays valid; new fields (`crop` was added this way)
  appear in the schema and the field table with their defaults.
- **Any breaking change bumps the version**: removing or renaming a field, changing a default or a meaning, making an
  optional field required, tightening a range.
- **The server rejects a `schema_version` newer than it supports** (`plan.schema_version.unsupported`, and no other
  problem is reported: it cannot judge a format it does not know).
- **Older versions are accepted through `edit_plan.migrate_plan(doc)`**, which runs `MIGRATIONS[n]` (version n to n+1)
  until the document is current, before validation and hashing. There is nothing older than version 1 yet; the table is
  the seam version 2 will use, and a test drives it with a made-up version 0.
- Unknown fields stay errors within a version: the contract is the schema, not "whatever the server happens to ignore".
- Error codes are never renamed or reused for something else within a version.

## Limits

2000 clips in total and 16 tracks per plan; a clip is at least 0.1 s; text at most 1000 characters. A 300 clip plan
validates and applies in about 20 ms.
