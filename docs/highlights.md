# Highlight suggestions: a deterministic first pass

`suggest_highlights(asset)` slides a window over a whole recording, scores each window from the signals the other
tools already stored, and returns ranked, non-overlapping candidates with the reasons each one was chosen. It never
decodes media and never runs a model (it reads the same stored documents as [`what_is_happening`](time-index.md) and
the [media report](media-report.md)), so it is repeatable and cheap: the agent's own judgement starts from a short
list instead of three hours. It proposes; it does not decide what is good. The same JSON comes from every surface:

| Surface | Call |
| --- | --- |
| HTTP | `GET /api/v1/assets/{id}/highlights?preset=&count=&min_seconds=&max_seconds=&target_seconds=&start=&end=&keywords=&weights=&min_gap_seconds=&snap=` |
| CLI | `split-video highlights <target> [--preset P] [--count N] [--min-seconds S] [--max-seconds S] [--target-seconds S] [--start T] [--end T] [--keywords a,b] [--weight signal=value ...] [--min-gap-seconds S] [--no-snap] [--json]` (a table by default; `--json` is the document as compact JSON) |
| MCP | `suggest_highlights(asset, preset, count, min_seconds, max_seconds, target_seconds, start, end, keywords, weights, min_gap_seconds, snap)` |
| Python | `highlights.suggest_highlights(media, asset_id, preset=, count=, ..., weights=, keywords=)`; with a loaded `TimeIndex`, `highlights.suggest_from_index(index, ...)` |

The engine is `src/split_video/highlights.py`; its module docstring is the reference for the method. `start` and `end`
of each candidate are plain seconds on the asset's timeline, so they can go straight into an edit plan.

## Method

1. Each stored signal becomes one value per second, with running sums (the window maximum comes from a sparse table), so
   a window is a few lookups. Nothing loops over the recording in Python per window.
2. Windows of `target_seconds` (default 30, clamped to `[min_seconds, max_seconds]`) every 5 s.
3. Each window gets a feature in 0..1 per signal, **against the recording's own distribution**:
   `(value - median) / (high - median)` clipped to 0..1, `high` being the 98th percentile (at least `median +` a minimum
   spread, so a flat recording does not turn noise into full marks). Quiet and loud recordings both work, and steady
   background (constant chatter, a constant tone) scores 0: only what stands out scores. Class shares and keyword
   coverage are fractions of the window and use 1.0 as the high end.
4. Score = `sum(weight * feature) / sum(weight)` over the signals that exist, minus the silence penalty, clipped to
   0..1. A signal that was never computed is left out and the other weights renormalise: `signals.used` says which
   were used and `signals.missing` how to make the rest.
5. Greedy non-maximum suppression: the best window, then the next best one at least `min_gap_seconds` (default 10) from
   every pick, until `count`. Windows scoring below 0.05 are not candidates (`notes` says when fewer come back).
6. With `snap` (default) a peak longer than the window is taken whole (it grows 5 s at a time while the next 5 s alone
   score at least half of the window), the start moves to the nearest boundary at or before it and the end to the
   nearest one at or after it, within 10 s: a silence gap (a stored silence of 0.5 s or more; else a quiet
   `silence_other` stretch) first, else a sentence boundary (a gap above 0.4 s between transcribed words), else a scene
   change. The duration stays within `min_seconds` and `max_seconds`, and a candidate never comes within
   `min_gap_seconds` of another. Each candidate is scored again on its final edges and ranked by that score;
   `snapped` says what moved (`from` is the scored window).

Words inside ranges tagged as not the speaker ([not-speaker.md](not-speaker.md)) do not count in the speech signal.

## Signals and presets

| Signal | Feature (0..1) | Comes from |
| --- | --- | --- |
| `speech` | words per second | transcript |
| `loudness` | half the window's peak dB, half its mean dB | stored loudness curve |
| `applause` | share of the window that is `applause_crowd` or `laughter` | audio classes |
| `music` | share that is `music` or `singing` | audio classes |
| `noise` | share that is `other_sound` (loud sound YAMNet filed as silence; see [time-index.md](time-index.md)) | audio classes + loudness |
| `scene` | scene cuts and text-only screen changes per window | `scenes` |
| `activity` | 0.7 mean + 0.3 max of the screen activity | `scenes` |
| `ocr` | times the on-screen text changed | `ocr` |
| `keywords` | `keywords` on screen (coverage of the window) or spoken (up to half) | `ocr`, transcript |
| `silence` | **penalty**: how much more of the window is silent than in the median window | silence scan |

Weights per preset (the `silence` column is the penalty strength, not renormalised):

| preset | speech | loudness | applause | music | noise | scene | activity | ocr | keywords | silence | default keywords |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `default` | 1.0 | 1.0 | 1.0 | 0.5 | 0.3 | 0.7 | 0.5 | 0.5 | 1.5 | 0.4 | none |
| `gig` | 0.2 | 1.5 | 2.0 | 1.5 | 0.3 | 0.2 | 0.1 | 0.0 | 1.0 | 0.5 | none |
| `stream` | 1.5 | 0.5 | 0.3 | 0.1 | 0.2 | 1.0 | 0.8 | 1.0 | 2.0 | 0.4 | FAILED, error, traceback, exception |
| `lecture` | 1.5 | 0.2 | 0.3 | 0.0 | 0.0 | 1.5 | 0.3 | 1.2 | 1.5 | 0.3 | none |

`gig` is music, applause and loudness (speech low); `stream` is speech density, screen changes, on-screen text and
keywords with a little applause; `lecture` is speech, slide changes and on-screen text with loudness low.

**Overriding.** `weights` replaces single entries of the preset: `speech:2,applause:0.5` (HTTP), `--weight speech=2
--weight applause=0.5` (CLI), `{"speech": 2}` (MCP; HTTP also takes a JSON object). 0 switches a signal off. An unknown
signal or a negative or non-numeric weight is an error that lists the valid signals. `keywords` (comma separated, or a
list) replaces the preset's keywords, `[]` / an empty value means none; matching is case-insensitive.
The effective weights and keywords are echoed in `params`.

## The result (`"version": 1`)

Keys are never removed or renamed within a version. Times are seconds, rounded to 3 decimals.

| Key | Meaning |
| --- | --- |
| `asset`, `preset` | what was asked |
| `params` | `count`, `min_seconds`, `max_seconds`, `target_seconds`, `start`, `end`, `min_gap_seconds`, `snap`, `hop_seconds`, `snap_tolerance_seconds`, `keywords`, `weights` (every signal, effective) |
| `signals` | `available` (as in time-index: audio, loudness, silence, speech, scenes, ocr), `missing` (`[{signal, how}]`), `used` (the weight signals that scored) |
| `candidates[]` | `rank`, `start`, `end`, `duration`, `score` (0..1), `reasons [{signal, weight, value, note}]` (weight is the share of the total, value the 0..1 feature, note says what was found), `score_parts {signal: contribution}` (they add up to `score` before rounding; `silence` is negative), `snapped {start, end, from}` (`silence`, `sentence`, `scene` or null), and when there is something to say `title_hint`, `transcript_excerpt`, `ocr_excerpt` (at most 240 characters) |
| `notes` | plain sentences: where default keywords came from, signals with a weight but no data, fewer candidates than asked |

Errors: unknown asset (HTTP 404, MCP tool error, CLI exit 1); bad parameters, an unknown preset or weight signal, a
negative weight, a bad span (422, tool error, exit 1); nothing stored that can score a window (HTTP 409, tool error,
exit 1), with a message naming what to run: `split-video report <target> --prepare`, `transcribe`, `scenes`, `ocr`.

## Example

A 1 hour recording with an applause peak at 1000-1030 and a speech burst with a failing test on screen at 2000-2040
(`GET /api/v1/assets/{id}/highlights?preset=stream&count=2`, shortened):

```json
{
  "version": 1,
  "preset": "stream",
  "signals": {"used": ["speech", "loudness", "applause", "music", "noise", "scene", "activity", "ocr", "keywords"], "missing": []},
  "candidates": [
    {
      "rank": 1, "start": 2000.0, "end": 2040.0, "duration": 40.0, "score": 0.885,
      "reasons": [
        {"signal": "keywords", "weight": 0.27, "value": 1.0, "note": "on-screen text with 'FAILED': FAILED tests/unit/test_render.py::test_overlay_order"},
        {"signal": "speech", "weight": 0.203, "value": 1.0, "note": "speech 4.0 words/s"},
        {"signal": "scene", "weight": 0.135, "value": 1.0, "note": "6 scene/screen changes at 2003, 2009, 2015, 2021, ..."}
      ],
      "score_parts": {"speech": 0.203, "loudness": 0.068, "scene": 0.135, "activity": 0.108, "ocr": 0.101, "keywords": 0.27},
      "snapped": {"start": "silence", "end": "silence", "from": {"start": 2000.0, "end": 2030.0}},
      "title_hint": "FAILED tests/unit/test_render.py::test_overlay_order"
    },
    {
      "rank": 2, "start": 1000.0, "end": 1030.0, "duration": 30.0, "score": 0.108,
      "reasons": [
        {"signal": "loudness", "weight": 0.068, "value": 1.0, "note": "loudness peak -8 dB, mean -9 dB"},
        {"signal": "applause", "weight": 0.041, "value": 0.989, "note": "applause 30s at 1000.32-1030"}
      ]
    }
  ],
  "notes": ["keywords from the stream preset: FAILED, error, traceback, exception", "2 candidates: no more non-overlapping windows scoring 0.05 or more"]
}
```

With `preset=gig` the same recording ranks the applause peak first (0.60) and the burst second (0.35).

## Review and make a short (SPL-64)

`suggest_highlights` proposes; the editor's Highlights tab is the review step ([ux-spec](ux-spec.md#highlights)). The
rules live in `src/split_video/highlight_review.py`, and HTTP, CLI and MCP only adapt them.

**Identity.** A suggestion's `key` is `h_<start ms>_<end ms>` of the window the engine scored, so the same suggestion
has the same key whenever the same parameters are used.

**Review state.** `accepted` or `dismissed` (no entry: not reviewed), with the user's own `adjusted` `start` / `end`
when they trimmed it. It is one JSON document per asset in the video's cache sidecar (`.split-video-cache/` next to the
file, through `MediaStore.save_cache(..., "highlight-reviews", ...)`), so it survives a `make dev` container and a
changed file starts afresh. The document has a `revision` (0 when nothing was saved, +1 per write); writes take it as
`If-Match` / `--base-revision` / `base_revision` and a stale one is a `revision_conflict`. Nothing in a project file
changes, so no format version moves.

**Making clips.** `make_clips` adds each range to the end of the recording's own timeline (the one the editor shows) as
a labelled main-track clip in ONE atomic edit-ops batch (`add_clip` with `in`, `out` and a `label`, new in the ops
format as an optional field, and for a short a `set_clip_properties` crop from `crop_for_aspect` to the centre 9:16),
based on the project's revision, and then marks those suggestions accepted. Labels are `Short: <title>`
(`Highlight N` without a title) for a short and the title for **Add to timeline**. Captions are not a clip: the
`shorts` captions are burned in at export ([export modes](render-queue.md#export-modes-segments-timeline-highlights-clips)). If
the batch is refused nothing is written and nothing is accepted.

| Surface | Review | Make |
| --- | --- | --- |
| HTTP | `GET /api/v1/assets/{id}/highlight-reviews`, `PUT /api/v1/assets/{id}/highlight-reviews/{key}` (`{state, start, end, adjusted_start, adjusted_end}`, `state: null` clears, `"pending"` keeps only adjusted edges; `If-Match` = the reviews' revision) | `POST /api/v1/project/highlights?path=VIDEO` (`{asset, kind: "short"\|"clip", items: [{start, end, title, scored}]}`, `If-Match` = the project's revision) |
| CLI | `highlight-reviews TARGET [--json]`, `review-highlight TARGET --start S --end E --state accepted\|dismissed\|pending\|clear [--adjusted-start --adjusted-end] [--base-revision N]` | `make-short TARGET --range START-END ... [--clip] [--video PATH] [--base-revision N] [--json]` |
| MCP | `get_highlight_reviews(asset)`, `review_highlight(asset, start, end, state, adjusted_start, adjusted_end, base_revision)` | `make_short(video, asset, ranges, kind, base_revision)` |
| Python | `highlight_review.load`, `set_review` | `highlight_review.make_clips(media, store, video, asset_id, items, kind, base_revision=)` |

The make answer is the ops result (`revision` is the project's new one) plus `made` (`key`, `clip`, `label`, `start`,
`end`) and the new `reviews`. To undo, remove those clips with `apply_ops` (`remove_clip`) and clear the reviews.

## Cost

Reads stored documents only. On a 3 hour synthetic recording (10,800 s, 27,000 words, 22,500 classification frames, 180
screen changes), scoring takes about 0.03 s once the documents are loaded (0.15 to 0.6 s, mostly the classification);
peak memory of the whole run is about 80 MB. The HTTP, CLI and MCP calls load the documents on each call. Unit tests
assert under 1 s for the scoring and 2 s including the load.

## Limits

- The `silence` penalty only subtracts time with no sound. Waits where the screen is also still (a build, idle typing)
  are found by `dead-stretches`, see [docs/analysis.md](analysis.md#find-dead-stretches-dead-stretches); the scorer does
  not read that output yet.

- It cannot see anything that was not stored: a gig with no audio classification is judged by loudness alone, a silent
  screen recording by its screen changes. `signals.missing` says what would sharpen it.
- Keywords match substrings of on-screen text and single spoken words (not phrases across words).
- Windows are scored on a 1 s grid; boundaries are exact times (silence and sentence edges, scene changes).

For a 15 to 20 minute cut of a long recording, which needs minutes-long pieces rather than these 20 to 30 second
moments, use `sections` (docs/analysis.md).

## Self-contained clips (`clips`)

Highlights score fixed windows and snap the edges afterwards. When the goal is a Short or Reel that stands on its own,
use `clips`: it cuts the stored transcript into sentences first, so a clip never opens or closes in the middle of what
somebody is saying, and it prefers a clip that opens with a question or a hook phrase, ends where the speaker
stopped and does not start with "and" or "but". It needs a transcript; silences and screen activity are used when stored.

```bash
split-video clips talk.mp4 --root . --count 8 --min-seconds 20 --max-seconds 45   # a table
split-video clips talk.mp4 --root . --json                                         # the same JSON as the API and MCP
curl 'http://localhost:8000/api/v1/assets/a_.../clips?count=8'
```

MCP: `find_clips(asset, count?, min_seconds?, max_seconds?, target_seconds?, start?, end?)`. Each clip:

```json
{"rank": 1, "start": 361.45, "end": 402.05, "duration": 40.6, "score": 0.9,
 "score_parts": {"hook": 0.31, "ending": 0.26, "self_contained": 0.15, "density": 0.15, "length": 0.1},
 "title": "Why does the cache miss",
 "hook": {"text": "Why does the cache miss?", "kind": "question"},
 "ending": {"text": "...and that is why we flush it.", "kind": "sentence"},
 "excerpt": "up to 240 characters of what is said, cut at a word",
 "reason": "opens with a question; ends on a full stop and a 1.4 s pause; 102 words in 40.6 s",
 "sentences": 9, "words": 102}
```

- Edges: `start` is at most 0.15 s before the first word of a sentence, `end` at most 0.3 s after the last word of one, each
  less than half the pause next to it, so an edge is never inside a word. `duration` is within `min_seconds` (15) and
  `max_seconds` (60); clips do not overlap.
- A sentence ends at `.`, `?`, `!` or an ellipsis. A transcript that has almost no punctuation is cut at pauses of
  0.7 s instead, and `notes` says so (`params.punctuated` is false).
- `score` (0 to 1) is a sorting aid made of the parts in `score_parts`: hook, ending, self-containedness, speech
  density, closeness to `target_seconds` and screen activity. It does not predict how a clip will perform. The hook
  and opener lists are English.
- Engagement parts (only when the analysis is stored; `signals.used` lists them): `pace` (the speaker's words per second
  against the recording's own, not counting not-speaker spans), `energy` (loudness against the recording's median
  speech level), `reaction` (share of the clip classified as laughter or applause, singing counts half) and `topic`
  (the clip opens within 20 s of a new section). A part that raised a clip a lot is named in its `reason` ("raised by
  laughter or applause"). A missing analysis never fails the call: `notes` names it and the command that stores it.
- Approve, then render in one call: pass the clips you keep to `compose export clips`
  ([export modes](render-queue.md#export-modes-segments-timeline-highlights-clips)).

```bash
split-video clips talk.mp4 --root . --json > clips.json
split-video compose export clips --video talk.mp4 --clips clips.json --root .   # writes talk_shorts/<title>.mp4
```
