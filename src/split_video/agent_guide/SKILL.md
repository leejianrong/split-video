---
name: split-video
description: Turn a long recording (stream, gig, lecture) into a highlights reel and vertical shorts with the split-video MCP tools. Use when asked to find the best moments of a long video, cut a highlight reel, make shorts, or split a recording into songs. Gives the order of tool calls that works, the size and cost limits, and how to recover from errors.
---

# split-video for agents

Goal: from one long recording to rendered files, without reading the recording. Work from small, stored summaries
(the media report, search hits, ranked candidates), look at frames only to confirm, and write the whole edit as ONE
plan. Tool names below are the MCP tools of `split-video mcp --root DIR`; every tool is written with `()` after its
name, and every `call` block uses real argument names. Times are seconds. Media is referred to by asset id
(`a_` + 16 hex digits).

## The order that works

1. **Import.** `scan_library()` registers every media file under the root as an asset (incremental: unchanged files are
   not probed again). `list_assets()` shows ids, paths, duration, `has_video`. Optional: `prepare_asset()` makes the
   small proxy and thumbnail strip for visual work (minutes per hour of video; the original is never changed).
2. **Describe.** `media_report()` is one bounded document of every stored signal. With `prepare` true it first makes
   the cheap missing ones (loudness, silence, audio classes). `signals.missing` lists what is absent and how to make it.
3. **Analyse what the goal needs.**
   - Speech content: `transcribe_asset()` (optional extra, slow, see Costs).
   - Music / applause / speech regions: `analyze_audio()` (takes the `video` PATH, e.g. "stream.mp4", not an asset id; about 30 s for 2.5 h; cached, so a repeat is instant).
   - Slide or screen changes: `analyze_scenes()`; text on screen: `ocr_asset()` (needs Tesseract).
4. **Pick moments.** Start with `suggest_highlights()` (ranked, non-overlapping candidates with reasons and
   `title_hint`; it only reads what is stored). To skim the whole spoken content, page `transcript_digest()` (one entry
   per minute: words, silence, activity, first words, key terms; two pages for 2 hours). Look up specific things with
   `transcript_search()` or `search_asset()`.
   Check a candidate with `what_is_happening()` (everything known around one time), `transcript_range()` (the words of
   one span) or `get_contact_sheet()` / `get_frame()` (pictures). The tool proposes, you decide.
   To tighten a long recording, `find_dead_stretches()` returns the waits (little speech and a quiet screen for at
   least `min_seconds`) as `[{start, end, reason, signals}]`, ready for a condensed plan; it changes nothing, and
   `preset` "stream" or "lecture" tunes the thresholds. Check the `signals` (and `notes`) before you cut one.
   For a 15 to 20 minute cut of a long recording call `find_sections()` first (highlights are 20 to 30 s moments for
   Shorts): minutes-long `{start, end, title_hint, opening, signals, score, rank}` sections, with the dead stretches as
   their own "(quiet stretch)" sections to drop. Read the `opening` and a `transcript_range()` of the ones you consider,
   then keep the ones you choose; `target_seconds` makes them coarser or finer.
   For a Short or Reel that stands alone, `find_clips()` returns clips cut on sentence boundaries (never mid-sentence)
   with a `hook`, an `ending`, an `excerpt` and a `reason`; read them, keep the ones you approve and pass them as
   `clips` to `export_project(mode="clips", video=...)` to render all of them as vertical shorts named after their titles. For a screen recording with a webcam tile the shorts are stacked (screen above, camera below): the tile is detected, or pass `camera={x,y,w,h}` or a hint `{corner, width}`, or `camera="none"` for a centre crop without detection; without a camera the result has `warnings` (export.camera_not_found) because a centre crop of a screen can be unreadable, so look at a frame and pass `camera`.
   To hit a target length (a 15 minute cut of a long recording) choose the spans yourself, then call
   `condensed_plan()` with `keep` `[{start, end}]`, `target_seconds` and a `project` name. It merges and clips the
   spans, cuts the dead stretches out of them and, without `apply`, only reports: `target.difference` and `status`
   (over or under is a warning, not an error), `totals` (`sped_up` is always 0: the plan does not speed spans up), every kept
   span with source and output times, and the `plan`. Adjust the spans and repeat, then `apply` true creates the timeline. Pass `video` (a path) instead of `project` to make the plan against the recording's own timeline, the one the user sees in the editor: `apply` replaces its clips in one undoable edit with `base_revision` from `show_timeline(video=...)`; `apply_plan()` takes `video` too.
   If the cut will have its silences trimmed afterwards (`apply_cleanup` `silences`), pass the same `silences`
   (`{min_silence, keep}`, `{}` for the defaults) to `condensed_plan()`: `target` and `totals.output` are then the length after trimming, so one
   dry run sizes the spans (needs the stored silence scan from `media_report(prepare)`).
   Joins are hard cuts by default; `transition` "crossfade" (with `transition_duration`) softens every one and `joins`
   `[{at, transition}]` changes single joins by the span index of the dry run (a crossfade makes the output shorter by its
   length, and each span of the report says how it joins). `set_timeline_clip()` `fade_in` / `fade_out` fades one clip, `speed` (0.25..4) plays it faster or slower with the pitch kept (it then lasts (out - in) / speed and the clips after it move), `denoise` (0..1) cleans its sound of steady noise,
   `audio_tracks` picks which audio streams of a multi-track recording it plays (the numbers are in `list_assets`' `audio_tracks`; the default mixes all),
   and `duck` (dB) lowers music under the main track's speech. `apply_ops` `set_loudness` normalises the export to a LUFS target (the render reports `loudness`).
5. **Plan.** Write one edit plan and call `apply_plan()` with `dry_run` true, read `warnings` and the returned
   `timeline`, then call it again with `dry_run` false. The schema is `get_edit_plan_schema()`; unknown fields are errors.
6. **Vertical.** For a short, make a timeline with the one clip, then `set_clip_crop()` with `aspect` "9:16" (it does the
   arithmetic; `center_x` follows the subject). Render it at a vertical preset.
7. **Captions.** Burned in at render time from the transcript, so `transcribe_asset()` must have run:
   `captions` on `render_timeline()` / `queue_renders()`; styles are in `list_caption_styles()`.
8. **Render.** `queue_renders()` for several outputs (returns at once), then `render_queue_status()` and, if needed,
   `cancel_renders()`. `list_export_presets()` lists the presets (`youtube-1080p`, `vertical-1080`, `shorts`, `reels`, ...); `shorts` and `reels` keep captions inside the platform's safe area and a render over their length limit carries a warning with code preset.over_length. For a screen recording with a baked-in webcam, `find_overlay_region()` proposes the webcam box (check it with `get_frame()`; a tile with a margin is found by its motion, and when nothing is found, look at a frame and retry with `hint_corner` and `hint_width`, the tile's width as a share of the frame), and the `stack_layout` op turns a highlight's clip into a 9:16 short with the screen above and the webcam below.
   `render_timeline()` is the blocking single render.
   To prepare publishing, draft a title, description and tags from the transcript and store them with
   `set_publish_metadata()` (read back with `get_publish_metadata()`; `base_revision` guards a write). Nothing is sent
   to any platform.
   Before publishing a screen recording, run `ocr` (and `transcribe`), then `scan_secrets()`: it flags key and token
   shapes, `.env` style assignments and spoken character runs. Look at each finding with `get_frame(time=frame_time)`
   and record the decision with `review_secrets(ids, status)` (`confirmed` or `dismissed`). It lowers the risk of
   leaking a secret and does not remove it; findings carry a masked preview, never the secret.

## Worked example: a highlights reel plus 3 vertical shorts

Assume one 2.5 hour stream, `stream.mp4`, in the root.

```call scan_library
{"folder": ""}
```

Take the asset id from `added` (or `list_assets()`). Then the cheap signals and the overview:

```call media_report
{"asset": "a_0123456789abcdef", "prepare": true}
```

If the goal is speech-driven (a stream, a lecture), transcribe once (about 10 minutes per hour with the default `small.en`; the call blocks). Pass `vocabulary` with the names the speaker uses (project, product and people names, read from the README or the recording title) or they come out as near-misses:

```call transcribe_asset
{"asset": "a_0123456789abcdef", "vocabulary": ["Kokoro", "OpenRouter"]}
```

Rank candidates. Ask for more than you need and drop the weak ones:

```call suggest_highlights
{"asset": "a_0123456789abcdef", "preset": "stream", "count": 8, "min_seconds": 20, "max_seconds": 60, "keywords": ["finally", "wow"]}
```

Confirm the top ones cheaply, never by reading the whole transcript:

```call transcript_range
{"asset": "a_0123456789abcdef", "start": 2000, "end": 2040}
```

```call get_contact_sheet
{"asset": "a_0123456789abcdef", "start": 2000, "end": 2040, "count": 8}
```

Build the reel from the best 5 candidates (their `start` / `end` go straight into `in` / `out`):

```call apply_plan
{"dry_run": true, "plan": {"schema_version": 1, "project": "reel", "mode": "create", "tracks": [{"kind": "video", "clips": [
  {"asset": "a_0123456789abcdef", "in": 2000, "out": 2040},
  {"asset": "a_0123456789abcdef", "in": 1000, "out": 1030, "transition": "crossfade", "transition_duration": 1}]}]}}
```

Read the answer (`duration`, `warnings`; the dry run also returns the whole `timeline`, which can be long); when it is right, send the same call with `dry_run` false. Make
one timeline per short the same way (a single clip each, project `short1`, `short2`, `short3`), then crop each to 9:16:

```call set_clip_crop
{"name": "short1", "clip": 1, "aspect": "9:16", "center_x": 0.5}
```

Queue everything at once. Each render needs its own `output`:

```call queue_renders
{"renders": [
  {"project": "reel", "preset": "youtube-1080p", "output": "reel.mp4"},
  {"project": "short1", "preset": "vertical-1080", "captions": "shorts", "output": "short1.mp4"},
  {"project": "short2", "preset": "vertical-1080", "captions": "shorts", "output": "short2.mp4"},
  {"project": "short3", "preset": "vertical-1080", "captions": "shorts", "output": "short3.mp4"}]}
```

Check progress now and then (see "Do not" below), and read each job's `state`, `error` and `result`:

```call render_queue_status
{"batch_id": "BATCH-ID-FROM-QUEUE_RENDERS"}
```

To stop: `cancel_renders()` with the same `batch_id` (or one `job_id`).

## Worked example: a long-form cut (about 15 minutes) and shorts from a stream

The same `stream.mp4` and asset id, as a chain where each step reads what the one before stored. Nothing here changes
the recording; the cut is a timeline project named `longform`.

**1. Prepare and transcribe.** `scan_library()` and `media_report()` with `prepare` true as above, then the transcript
with a `vocabulary` (the names the speaker uses) so the later steps read real words. Without a transcript every later
step runs on the screen alone.

**2. Skim it.** One entry per minute; read the first words and `key_terms`, not the whole transcript:

```call transcript_digest
{"asset": "a_0123456789abcdef", "chunk_seconds": 60, "limit": 60}
```

**3. Find the waits and the sections.** Dead stretches are the waits (a build, idle typing); sections are the topics,
with the dead stretches as their own "(quiet stretch)" sections:

```call find_dead_stretches
{"asset": "a_0123456789abcdef", "preset": "stream", "min_seconds": 30}
```

```call find_sections
{"asset": "a_0123456789abcdef", "target_seconds": 300, "min_seconds": 120, "dead_preset": "stream"}
```

Read the `opening` of each section you consider, then its words and a frame, before you keep it:

```call transcript_range
{"asset": "a_0123456789abcdef", "start": 840, "end": 900}
```

```call get_frame
{"asset": "a_0123456789abcdef", "time": 870, "width": 640}
```

**4. Condense to the target.** Choose the spans (a whole section, or its best part) and ask for a dry run against the
length you want. Read `target.difference` and `status`, `totals` and every span, adjust the spans and repeat; `apply`
true creates the timeline `longform` only when it is right. The dead stretches inside your spans are cut for you:

```call condensed_plan
{"asset": "a_0123456789abcdef", "keep": [{"start": 300, "end": 460}, {"start": 840, "end": 1000}, {"start": 1200, "end": 1330}], "target_seconds": 900, "project": "longform", "dead_preset": "stream"}
```

```call condensed_plan
{"asset": "a_0123456789abcdef", "keep": [{"start": 300, "end": 460}, {"start": 840, "end": 1000}, {"start": 1200, "end": 1330}], "target_seconds": 900, "project": "longform", "dead_preset": "stream", "apply": true}
```

**5. Clean up.** `find_cleanup_candidates()` covers the whole recording: pass the `start` / `end` of a span you kept
(or filter the list), drop the ones you want to keep, and apply the rest as ONE edit. `dry_run` first, it reports
`output_seconds_saved`:

```call find_cleanup_candidates
{"asset": "a_0123456789abcdef", "start": 300, "end": 460}
```

```call apply_cleanup
{"project": "longform", "selection": [{"first_word": 2410, "last_word": 2410}], "silences": {"min_silence": 1.0, "keep": 0.25}, "dry_run": true}
```

For one stray remark use `cut_words` through `apply_ops()` (`{"op": "cut_words", "spans": [{"start": 512.4, "end": 515.0}]}`;
`dry_run` shows the words, `snap` and the seconds saved).

**6. Chapters.** Pick them last, after the cuts, as moments of the recording (`source_at`), and write the titles
yourself from what is said (see the pitfalls). Then read the paste-ready list, fix what `problems` names and set the
title and description:

```call apply_ops
{"ops": {"schema_version": 1, "project": "longform", "ops": [
  {"op": "add_chapter", "id": "ch1", "title": "Setting up the database", "source_at": 305},
  {"op": "add_chapter", "id": "ch2", "title": "Shipping the release", "source_at": 845},
  {"op": "add_chapter", "id": "ch3", "title": "Recording a podcast", "source_at": 1205}]}}
```

```call export_chapters
{"name": "longform", "intro_title": "Intro"}
```

```call set_publish_metadata
{"asset": "a_0123456789abcdef", "title": "Building and shipping in one stream", "description": "What we built, with chapters.", "tags": ["devlog", "livestream"], "chapters": {"timeline": "longform"}}
```

**7. Render the long-form video** (`render_timeline()` or `queue_renders()`, as above) and check the file: its
`duration` is the timeline's `duration` and should be within a few percent of the target.

**8. Shorts.** `find_clips()` returns clips that start and end on sentence boundaries, with a `hook`, an `ending` and an
`excerpt`; read them, keep the ones you approve and pass them as returned (they carry `start`, `end` and `title`) to the
batch export. It returns at once with a `batch_id`; poll `render_queue_status()` as above. The files are in
`<video name>_shorts/`, named after the titles. Where `analyze_audio`, the loudness curve (`media_report` with `prepare`)
and sections exist, clips with laughter, applause, loud or fast delivery or a fresh topic rank higher and `reason` says
so; `notes` names any analysis that was missing:

```call find_clips
{"asset": "a_0123456789abcdef", "count": 6, "min_seconds": 20, "max_seconds": 45}
```

```call export_project
{"mode": "clips", "video": "stream.mp4", "clips": [{"start": 412.3, "end": 440.9, "title": "Why the migration failed"}]}
```

**Steps 4 to 8 in one call.** Once YOU have read the sections and chosen the topics, `highlights_video()` runs the rest
from the same inputs: `condensed_plan`, `apply_cleanup`, the chapters, the long-form render and the shorts. It is a dry
run until you say `dry_run` false, so read its `duration` (the length after trimming and cleanup against the target),
the `chapters` with their `problems` and the `shorts` layout first. It stops, writing and rendering nothing, when the
chapters break YouTube's rules (`stopped`). Then repeat the call with `dry_run` false and poll the two batch ids it
returns (`render` and `shorts_batch`) with `render_queue_status()`:

```call highlights_video
{"asset": "a_0123456789abcdef", "project": "longform", "target_seconds": 900,
 "keep": [{"start": 300, "end": 620}, {"start": 840, "end": 1100}, {"start": 1200, "end": 1500}],
 "silences": {}, "cleanup": [{"first_word": 2410, "last_word": 2410}],
 "chapters": [{"source_at": 305, "title": "Setting up the database"}, {"source_at": 845, "title": "Shipping the release"},
              {"source_at": 1205, "title": "Recording a podcast"}],
 "intro_title": "Intro",
 "clips": [{"start": 412.3, "end": 440.9, "title": "Why the migration failed"}], "camera": "none",
 "render": {"output": "longform.mp4", "preset": "youtube-1080p"}, "dry_run": true}
```

### Pitfalls of this workflow

- **Read each section's opening before keeping it.** `score` and `rank` are a sorting aid; a high-scoring section can
  open in the middle of a thought. Read `opening` and a `transcript_range()` of the start and look at a frame
  (`get_frame()`), then move the span's `start` to where the topic is introduced.
- **Titles are weak on a rambling stream.** `title_hint` is a few key terms, and a stream often has no clean topic
  change, so sections can be long and uneven. Write chapter and video titles yourself from the words, not from
  `title_hint`; do not use "(quiet stretch)" sections at all (a short `target_seconds` splits one wait into several of them).
- **One big section can eat the whole budget.** Taking the opening of the best section until the target is full gives a
  cut about one topic. Give each chosen section a share of the target, short ones first, and repeat the dry run.
- **Over or under target is a warning, not an error.** `condensed_plan()` reports it and still plans; adjust the spans
  and ask again. Do not pass the dead stretches twice: they are found and cut by the same call.
- **Clean up only what is on the timeline.** Candidates outside the kept spans are skipped when others are inside, but
  a selection with none on the timeline is `ops.cut_words.not_on_timeline`. Whisper often drops fillers, so none found
  can mean it never wrote them.
- **Chapters survive cuts, unless nothing follows.** A chapter whose second was cut (a filler removed at the exact
  start of the span, a dead stretch) moves to the next kept moment of its recording; the dry run lists it as
  `chapters_moved`. Only a chapter with nothing after the cut is `removed` and listed under `dropped` instead of the
  list. Look at `problems` and `dropped`, then `set_chapter` to a word that is still there. The list needs a chapter at 0:00 (`intro_title`),
  at least 3 chapters and none under 10 s.
- **Clips need sentences.** On a transcript without punctuation `find_clips()` cuts at pauses of 0.7 s or more and may
  find none; read its `notes`, widen `max_seconds`, or search a narrower `start` / `end`.
- **Dry-run, then look.** `dry_run` every `apply_cleanup()`, `apply_ops()` and `apply_plan()`, and confirm one frame per
  kept section and the frame at the start of each clip with `get_frame()` before the batch export.
- **Do the heavy steps one after another.** Transcribing while a render batch runs can run a small machine out of memory.

## Sizes, paging and cursors

- **One MCP result stays under 64 KB.** Tools that can return per-item data page it: `analyze_audio()` (`regions`, limit
  200, max 500), `get_transcript()` (`segments`, about 28 KB a page), `transcript_range()`, `transcript_search()`,
  `transcript_digest()`, `search_asset()`, `get_ocr()`. `media_report()` and `timeline_index()` shrink themselves and say how in `notices`.
- A paged result has `next_cursor`, `truncated` and `notices`. While `next_cursor` is not null, call again with the
  SAME arguments plus `cursor`. Each item appears exactly once. A cursor is refused (`request.invalid`) after the
  data was re-made: start over without it.
- Whole-recording totals (`total_segments`, `seconds_by_bucket`, ...) are on every page, so you rarely need to page.
- Narrow first: pass `start` / `end` rather than paging through hours.

## Costs, measured on this project's CPU (16 cores, no GPU)

| Step | 2.5 h recording | Note |
| --- | --- | --- |
| `transcribe_asset()` | about 10 min per hour | Blocks. Needs the optional extra (`uv sync --extra transcribe`, or the Docker image built with `WITH_TRANSCRIPTION=1`); without it, making a transcript fails with `extra.transcription_missing` and nothing else breaks. Run it once; a current transcript is returned as is (`made` false), even without the extra. |
| `analyze_audio()` | about 30 s | Cached next to the video. |
| `media_report()` with `prepare` | seconds to minutes | Loudness and silence are quick, audio classes take minutes. |
| `prepare_asset()` | minutes per hour | Only for visual work. |
| each render | about 0.8 GB of RAM | `queue_renders()` runs 2 at once (`--render-concurrency`, max 8). Do not raise it without the RAM. |
| `suggest_highlights()`, `find_dead_stretches()`, searches | well under a second | They only read stored data. |

Long calls block until done. If your client has a tool timeout shorter than the cost above, raise it, or use the HTTP
API where the same work is a job with progress.

## Revisions and conflicts

Every project and timeline has a `revision` in each result. Editing tools take `base_revision`: pass the one you last
read, and a stale write fails with `revision.conflict` and writes nothing. Recover: call `show_timeline()` (or read the
error's `details.current_revision`), re-apply your change on top of what is there, retry with the new `base_revision`.
Replacing a timeline with `apply_plan()` (`"mode": "replace"`) needs `base_revision` (from `show_timeline()`) or
`"replace_unconditionally": true`. `mode` "create" on a name that exists is `plan.invalid` whose `errors` entry is
`plan.project.exists`: pick another name, or replace with `base_revision`.

## Errors

A failed tool has `isError` and a JSON payload `{code, message, fix, details}`. Branch on `code`, do what `fix` says.

| code | React by |
| --- | --- |
| `revision.conflict` | Reload with `show_timeline()`, re-apply, retry with the `current_revision`. |
| `plan.invalid`, `ops.invalid` | Nothing was written. Fix EVERY entry of `errors` (each has `path`, `code`, `hint`), resend. |
| `asset.not_found` | `list_assets()`; a new file needs `scan_library()` first. |
| `extra.transcription_missing`, `extra.ocr_missing`, `model.missing` | Optional piece not installed. Say so to the user with the `fix`; carry on with the other signals. |
| `transcript.missing`, `analysis.missing` | Run the step named in `fix` (`transcribe_asset()`, `analyze_scenes()`, ...), then ask again. |
| `render.output_exists` | Choose another `output`, or `overwrite` true if replacing is intended. |
| `job.unknown` | Batch ids do not survive a server restart: `render_queue_status()` without an id lists what exists. |
| `ffmpeg.failed` | Do not retry blindly: the same input fails the same way. Read the message. |
| `error.internal` | Retry once, then report it with the request. |

The full list is in `docs/errors.md`.

## Do not

- Do not read a whole transcript (`get_transcript()` on hours is dozens of pages). Skim it with `transcript_digest()`, search, or read a range.
- Do not poll tightly. A render takes minutes: wait 10 to 30 seconds or more between `render_queue_status()` calls.
- Do not apply a plan blind: always `dry_run` first. It writes nothing and returns the whole resulting timeline.
- Do not do dozens of single edits for a reel: one `apply_plan()`.
- Do not start two heavy jobs by hand while a render batch runs (a transcription next to two renders can run a small
  machine out of memory).
- Do not compute crop rectangles yourself: `set_clip_crop()` with `aspect`.
- Do not treat `suggest_highlights()` as truth: confirm the top candidates with text or a frame.
- Do not forget `captions` needs a transcript of each clip's asset.

## Also available

`propose_splits()` (silence-based song splitting for `list_videos()` paths; apply true REPLACES saved splits),
`apply_ops()` (a batch of edits to a timeline, `dry_run` too), including `cut_words` to delete spoken words by transcript span (source seconds or word indexes; needs `transcribe_asset()`; `dry_run` reports the words, seconds removed and seconds saved), `cut_silences` to remove stored silences inside the clips (keeps a gap each side), `find_cleanup_candidates()` (fillers, repeats, false starts in the transcript, for you to review) and `apply_cleanup()` (the kept candidates plus silences as ONE edit, one undo, `dry_run` reports seconds saved), `timeline_index()`, `visual_search()`, `ocr_search()`.
CLI: `split-video agent-guide` prints this guide; the MCP server serves it as the resource `guide://agent` and as
prompts `highlights_workflow`, `vertical_short`, `recover_from_error`.


## Picture and sound as separate clips

To fade, trim, offset or delete the sound of a clip on its own (an L cut, a voice-over that starts early, the picture
without the speaker), `apply_ops` with `detach_audio`: `{"op": "detach_audio", "id": "voice", "clip": "<clip id>"}` adds
a clip of the same recording on an audio track and silences the picture. The two are linked (`link` in `show_timeline`):
`trim_clip`, `split_clip`, `move_clip`, `remove_clip` and `delete_range` on one are carried over to the other, so they stay
in sync through every cut. Add `"linked": false` to one of those ops to change a single clip and keep the link, e.g.
`{"op": "trim_clip", "clip": "voice", "out": 22.5, "linked": false}` for a sound that runs on past the cut (trim the next sound's start first: a lane refuses overlaps), or
`{"op": "place_clip", "clip": "voice", "start": 0.5}` to offset it. docs/edit-ops.md has a worked L cut. `link_clips` and `unlink_clips` (`{"clips": [...]}`)
join and separate clips by hand; unlink before `cut_words` or `cut_silences` when the sound has been offset against its
picture (those refuse it with an `ops.link.cut_offset` issue, never silently). A recording without sound cannot be
detached (`ops.detach.no_audio`).

## Chapters

To hide the secrets you confirmed with `review_secrets`, call `redact_secrets_in_project(project, asset, region=...)` (pass the terminal pane as `region` to blur less than the whole frame; `dry_run=true` first). To hide one span by hand, `apply_ops` with `add_redaction`: `{"op": "add_redaction", "asset": "a_...", "start": 120.5, "end": 126, "kind": "blur", "region": {"x": 0.1, "y": 0.4, "w": 0.6, "h": 0.1}}` (a `blur` or `box` over part of the picture, fractions of the source frame) or `"kind": "mute"` / `"bleep"` (no region; the sound is silenced or replaced by a tone and those words are not captioned). Times are seconds into the recording, so a redaction follows its content through every cut. `get_frame()` or `preview` shows the blur before you render. Turn the findings you confirmed with `review_secrets` into redactions with a pad of a second or so each side, and look at the preview: the scan lowers the risk of leaking a secret and does not remove it.

If the camera was recorded to its own file, link it instead of overlaying it by hand: `estimate_camera_offset(video, camera)` measures how many seconds the camera started after the recording from the sound of both (`confidence` under about 0.3 means do not trust it; give the offset yourself), then `link_camera(video, camera, estimate=true)` (or `offset=...`) adds a camera track whose clips mirror the recording's clips. Cut the main clip with `apply_ops` as usual and the camera clip is cut with it; the camera clip starts as a small muted corner picture, so move or resize it with `set_clip_properties`. `get_camera_links(video)` lists the links, `set_camera_offset` re-syncs, `unlink_camera` removes the track.

Pick chapters from the transcript with `apply_ops`: `{"op": "add_chapter", "title": "...", "source_at": 1234.5}` (a second of the recording, so they survive every cut) and call `export_chapters(name, intro_title="Intro")` for the paste-ready YouTube list. `ok: false` lists what YouTube would ignore it for (first chapter not at 0:00, fewer than 3, one under 10 s); fix those with `set_chapter` / `remove_chapter` (name the chapter in `chapter` or `id`) and ask again. A chapter whose span you cut appears under `dropped`, not in the list.
