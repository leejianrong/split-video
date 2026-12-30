# Analysis tools: transcription, scenes, frames, OCR, search, report, highlights

Everything an agent (or you) can read about a long recording. Each tool exists on the CLI, over HTTP and as an MCP tool. Run the examples as `docker run ... ghcr.io/leejianrong/split-video ...`, or without the `docker run` prefix on a local install; the optional features need the image built with a build arg, shown below.

## Transcription (optional)

Speech to text with a word-level timestamp for every word, run locally (CPU,
[faster-whisper](https://github.com/SYSTRAN/faster-whisper), MIT). It is not in
the default image because it adds about 340 MB. Build the image with it:

```bash
docker build --build-arg WITH_TRANSCRIPTION=1 -t split-video:transcribe .
# optional: also bake the 139 MB base.en model in, so the first run needs no internet
docker build --build-arg WITH_TRANSCRIPTION=1 --build-arg TRANSCRIPTION_MODEL=base.en -t split-video:transcribe .

docker run --rm -v "$PWD":/data split-video:transcribe transcribe liveshow.mp4
docker run --rm -v "$PWD":/data split-video:transcribe transcript liveshow.mp4 --start 60 --end 90
```

Outside Docker: `uv sync --extra transcribe` in a checkout, or `pip install
'split-video[transcribe]'`. Without it, `transcribe` (and the API and MCP
equivalents) say how to install it: the CLI exits with code 4, `POST
/api/v1/assets/{id}/transcribe` answers 501 with that text as its `detail`, and
the MCP tool returns a tool error.

`transcribe` takes a file under `--root` or an asset id, and `--model` (default
`small.en`, about 6x real time on a 16-core CPU, so an hour takes about ten
minutes; `base.en` is about 30x real time but misses more technical words;
`base` or `small` handle other languages) and `--language`. Name the words the
speaker uses with `--vocab Kokoro --vocab OpenRouter` (or `--vocab-from
README.md` to take suggestions from a text file): the model is told about them in
every window and the list is stored in the transcript. Asking for a different
list redoes the transcript. With no `--model`, a transcript that already exists
is reused whichever model made it, so changing the default does not redo old ones. The model downloads on first use into
`.split-video-models/` in the folder you mounted, not into the image or
`~/.cache`, so it is fetched once per folder, and with the model there it works
offline. The transcript is stored next to the video (`.split-video-cache/`) and
goes stale if the file changes: segments of words, each with `start`, `end`,
`word` and `probability`, in seconds from the start of the audio (format in
`src/split_video/transcribe.py`). A multi-hour file is read in 5-minute windows,
so memory stays flat. Over HTTP it is a `transcription` job
(`POST /api/v1/assets/{id}/transcribe`, with progress and cancel), read back with
`GET /api/v1/assets/{id}/transcript` (optionally `?start=&end=`); MCP has
`transcribe_asset` and `get_transcript`, and `list_assets` shows `transcript`.

Reading a long transcript without loading it whole: `split-video transcript
<target> --start 600 --end 900 --limit 50` prints one page of segments (`--words`
for words, `--max-chars` for a text budget) and the `--cursor` for the next;
`split-video transcript-search <target> "magic word" --context 8` lists where a
phrase is said, with the time and the words around it (case and punctuation
ignored, whole words, across segment boundaries; no regex or semantic search).
Over HTTP the same pages come from `GET /api/v1/assets/{id}/transcript?limit=&cursor=&granularity=`
(without those parameters it still returns the whole document) and
`GET /api/v1/assets/{id}/transcript/search?q=&start=&end=&limit=&cursor=&context=`;
MCP has `transcript_range` and `transcript_search`. All three return the same JSON.
A page holds at most 500 items (searches 200); a segment overlapping the start of
the range is included whole. Searching three hours of speech takes milliseconds.
Filler words, repeats and false starts in a transcript can be listed and cut: see [cleanup](cleanup.md).
### Skim a whole transcript (`transcript-digest`)

An hour of speech is about 10 000 words, too much to read to find where to look. `transcript-digest` cuts the recording
into fixed windows (`--chunk-seconds`, default 60, 10 to 3600) and returns one small entry per window, so a 2 hour
recording is two pages (a 120 s window makes it one). It reads only stored signals, and it does not summarise or pick
highlights: you decide, then read the chunk you care about.

```bash
split-video transcript-digest <target> [--start 0 --end 3600] [--chunk-seconds 60] [--limit 60] [--text-chars 160] [--cursor ...] [--json]
split-video transcript <target> --start 1380 --end 1440      # read the chunk you picked
```

Over HTTP: `GET /api/v1/assets/{id}/transcript/digest?start=&end=&chunk_seconds=&limit=&cursor=&text_chars=`; MCP has
`transcript_digest`. All three return the same JSON:

```json
{"asset": "a_...", "duration": 7200.0, "chunk_seconds": 60.0, "range": {"start": 0.0, "end": null},
 "total_chunks": 120, "total_words": 18000, "signals": {"silence": true, "activity": false},
 "count": 60, "next_cursor": "...", "notices": ["activity is null: ..."],
 "chunks": [{"index": 23, "start": 1380.0, "end": 1440.0, "words": 171, "words_per_minute": 171,
             "silence_share": 0.03, "activity": null, "text": "so the build fails when...",
             "key_terms": ["build", "cache", "docker"]}]}
```

Chunks lie on a fixed grid (chunk `k` covers `[k * chunk_seconds, (k + 1) * chunk_seconds)`) and a word belongs to the
chunk it starts in, so the `words` add up to `total_words`. `silence_share` is the fraction of the chunk inside a stored
silence of 0.5 s or more and `activity` the mean screen activity (0 to 1); each is `null` when its signal was never
computed (`signals` and `notices` say how to make it), and the digest still works. `text` is the first `--text-chars`
characters (default 160, at most 500) and `key_terms` the most frequent words of 3 letters or more that are not
stopwords. A page holds at most `limit` chunks (default 60, at most 200) and about 28 KB, always at least one chunk;
pass `next_cursor` back with the same arguments until it is null. A cursor is tied to the chunk size, so changing
`chunk_seconds` mid-way is `request.invalid`. Without a transcript it is a 404 / tool error naming how to make one.

Speaker labels and translation are not included. The numbers behind the
defaults are in [`docs/decisions/transcription.md`](decisions/transcription.md).

## Scene changes and screen activity (`scenes`)

For a coding stream or a lecture the interesting moments are on screen, not in the audio. One cheap ffmpeg
pass over the proxy (the original if there is none; 5 frames per second, 160 px wide, nothing re-encoded)
finds the cuts and measures how much the picture changes:

```bash
docker run --rm -v "$PWD":/data ghcr.io/leejianrong/split-video scenes stream.mp4 --root /data [--threshold 0.15] [--screen-threshold 0.02] [--min-gap 1] [--json]
```

You get each scene change's `time`, `kind`, `score` and `changed`, and one 0..1 `activity` value per second (still
screen 0, typing low, a switch near 1). Two rules run in the same pass. `kind: "cut"` is ffmpeg's `scdet` (default
`--threshold 0.15`): a camera cut or a switch between windows with different backgrounds (a light slide to a dark
editor scores 0.8, a hard cut between two very different test pictures 0.2). `kind: "screen"` finds a text-only change on a screen with
the same background (one dark text pane swapped for another scores only 0.01 with scdet, which a threshold cannot
separate from noise): the fraction `changed` of the picture that changed in one isolated frame must reach
`--screen-threshold` (default 0.02; 0 turns it off; a pane swap measured 0.045, typing under 0.003, a blinking cursor
0.0008, scrolling code a continuous 0.26 that never fires). Scene changes under `--min-gap` seconds apart count as
one (a `cut` beats a `screen` change). OCR (`ocr`) reads a frame after every scene change of either kind. Results are stored next to the
video, record whether the proxy or the original was read, and go stale if the file changes (format in
`src/split_video/scenes.py`). Slow fades are not cuts. Over HTTP it is a `scene_analysis` job
(`POST /api/v1/assets/{id}/scenes`, with progress and cancel), read with `GET /api/v1/assets/{id}/scenes`
(optionally `?start=&end=`); MCP has `analyze_scenes` and `get_scenes`, and `list_assets` shows `scenes`.

## A picture at a time (`frame`)

Agents cannot judge an edit they cannot see. This returns one JPEG or PNG of a video at a time, optionally scaled:

```bash
docker run --rm -v "$PWD":/data -w /data ghcr.io/leejianrong/split-video frame stream.mp4 1:02:03 --root /data [--out shot.jpg] [--width 640] [--format png] [--source original]
```

Without `--out` the file is `<name>-<time>s.jpg` in the current directory (never in the workspace's cache). By
default the frame comes from the proxy when there is one (at most 640 px wide and 15 fps, so within 1/15 s of the
time you asked for); `--source original` reads the file itself for full detail. A time past the end is an error that
says how long the video is; a request at the end returns the last frame; pictures are never scaled up. Over HTTP it is
`GET /api/v1/assets/{id}/frame?time=&width=&height=&format=&source=` (the image bytes, with `X-Frame-*` headers); MCP
has `get_frame`, which returns an image block plus a short text block with the time, size and source.

To find a webcam baked into a recording, `split-video overlay-region` (`GET /api/v1/assets/{id}/overlay-region`, MCP
`find_overlay_region`) proposes its box and the rest of the frame as crops; see compose.md.

## Skim a stretch in one picture (`contact-sheet`)

One image of 12 frames lets an agent (or you) skim ten minutes of a stream cheaply. Each tile has its time burned
into the top-left corner:

```bash
docker run --rm -v "$PWD":/data -w /data ghcr.io/leejianrong/split-video contact-sheet stream.mp4 --root /data --start 1:00:00 --end 1:10:00 [--count 12] [--columns 4] [--tile-width 320] [--out sheet.jpg] [--json]
```

The range is cut into `--count` equal slices (1 to 64, default 12) and each tile is the frame at the centre of its
slice, laid out left to right, top to bottom (12 tiles make 4x3; the image is at most 2560 px wide). It costs one
seek per tile, so it takes about as long on a 3 hour file as on a 3 minute one. `--json` (and the MCP text block)
gives the time and pixel position of every tile. Over HTTP it is
`GET /api/v1/assets/{id}/contact-sheet?start=&end=&count=&columns=&tile_width=&format=&source=` (the image, with
`X-Sheet-*` headers and the tile times in `X-Sheet-Times`) and `.../contact-sheet/info` (the same map as JSON, nothing
rendered); MCP has `get_contact_sheet`, an image block plus the tile times. Timestamps need a TrueType font (the
Docker image has one; elsewhere set `SPLIT_VIDEO_FONT`).

## Candidate thumbnails (`thumbnails`)

Scrubbing a long video for a thumbnail frame is slow. `thumbnails` looks at a few dozen frames and proposes a few times, each with its still:

```bash
docker run --rm -v "$PWD":/data -w /data ghcr.io/leejianrong/split-video thumbnails stream.mp4 --root /data [--count 5] [--start 0:10:00 --end 1:00:00] [--width 640] [--out stills/]
docker run --rm -v "$PWD":/data -w /data ghcr.io/leejianrong/split-video thumbnails --project show --root /data   # the final cut of a timeline project
```

`--video FILE` takes that recording's own timeline instead. It samples the range evenly, drops blurry frames
(low variance of the Laplacian), flat ones (a black card, a fade) and frames within 0.4 s of a cut, a cross-fade or a
fade (on a timeline the cuts are exact; on an asset they are the scene cuts if `analyze_scenes` has run), then ranks the rest by
sharpness (70 %) and how much the picture changed since the previous sample (30 %), and takes the best ones at least
`range / (2 * count)` seconds apart. There is no face detection. Fewer than `--count` (1 to 12, default 5) come back
when the video has fewer good frames, and none is a normal answer; `rejected` says how many frames were dropped and why.
The CLI writes `candidate-<rank>-<time>s.jpg` into `--out` and prints JSON (`candidates` with `rank`, `time`, `score`,
`sharpness`, `change`, `width`, `height`, `path`; plus `samples`, `rejected`, `source`, `duration`).
Over HTTP it is `GET /api/v1/assets/{id}/thumbnail-candidates`, `GET /api/v1/compose/projects/{name}/thumbnail-candidates`
or `GET /api/v1/project/thumbnail-candidates?path=` (same query, plus `preset` and `fit` for a timeline): JSON in the same
shape, each candidate with a `frame_url`, the existing `frame` or `preview-frame` route at that time, for its still.
MCP has `suggest_thumbnails` (`asset`, `name` or `video`), which returns one image per candidate, best first, plus the JSON.

See also [frame descriptions](describe.md) (`describe`, optional): a local vision-language model captions sampled frames.

## On-screen text (`ocr`, optional)

A coding stream is about what is on the screen: file names, error messages, terminal output. This reads the screen
with Tesseract at each scene change and every 30 seconds, stores the text with its time, and lets you search it. It
needs the `tesseract` program, which is not in the default image (+65 MB, no model download). Build the image with it:

```bash
docker build --build-arg WITH_OCR=1 -t split-video:ocr .

docker run --rm -v "$PWD":/data split-video:ocr scenes stream.mp4 --root /data     # optional: also reads each scene change
docker run --rm -v "$PWD":/data split-video:ocr ocr stream.mp4 --root /data [--interval 30] [--max-frames 2000] [--force] [--json]
docker run --rm -v "$PWD":/data split-video:ocr ocr-search stream.mp4 "test_cut_burst" --root /data [--start 600 --end 900] [--limit 20] [--json]
docker run --rm -v "$PWD":/data split-video:ocr ocr-text stream.mp4 --root /data --start 600 --end 900
```

Frames come from the original file at 1280 px wide (the 640 px proxy cannot read code), are prepared with ffmpeg
(grayscale, inverted when the picture is dark, upscaled 2x) and read four at a time; a frame that looks like the last
one read is skipped. Run `scenes` first if you want a frame at every scene change, otherwise only the regular
frames are read (the output says so). Search is fuzzy and by word, because OCR is imperfect (`test_cut_burst`
also finds `test cut burst`, and a glued or slightly misread word still matches, with a lower score): you get the
time the text first appeared, when it was replaced, the best-matching line and the lines around it. Results are
stored next to the video (format in `src/split_video/ocr.py`) and go stale if the file changes. Over HTTP it is an
`ocr` job (`POST /api/v1/assets/{id}/ocr`, with progress by frame and cancel), read with `GET /api/v1/assets/{id}/ocr`
and `GET /api/v1/assets/{id}/ocr/search?q=` (paged); MCP has `ocr_asset`, `get_ocr` and `ocr_search`, and
`list_assets` shows `ocr`. Outside Docker: `sudo apt install tesseract-ocr tesseract-ocr-eng` (or `brew install
tesseract`). Without it the CLI exits with code 4, `POST .../ocr` answers 501 and the MCP tool returns a tool error,
all with the install hint. The choice of engine and the numbers behind it are in
[`docs/decisions/vision-and-ocr.md`](decisions/vision-and-ocr.md).

### Find a moment by what was said or shown (`search`, `visual-search`)

"The part where the build fails" is usually said in one place and shown in another. `search` looks in the transcript
and the on-screen text together and returns ranked moments: someone saying "the build failed" while the terminal
prints `FAILED` is one result with both as evidence, and ranks above either alone. It needs a transcript, an `ocr`
run, or both (with one it searches that one and says which was missing):

```bash
docker run --rm -v "$PWD":/data split-video:ocr search stream.mp4 "build failed" --root /data [--sources transcript,ocr] [--start 600 --end 900] [--limit 20] [--json]
docker run --rm -v "$PWD":/data split-video:ocr visual-search stream.mp4 "test_cut_burst" --root /data   # what the screen showed only
```

Scores are in 0..1 and comparable across sources (an exact phrase or frame is about 1, one word of a two-word query
about half), things within 15 seconds are merged, and matching is by word with no stemming (`fails` does not find
`failed`). The rules are in `src/split_video/search.py`; picture descriptions will plug into the same list of sources
when they exist. Over HTTP: `GET /api/v1/assets/{id}/search?q=&sources=` and `GET /api/v1/assets/{id}/search/visual?q=`
(both paged); MCP has `search_asset` and `visual_search`.

### What is happening at a time (`at`, `timeline-index`)

One call returns every stored signal around a timestamp: the audio class, loudness, silences, the words spoken, the
nearest scene cut and screen activity, and the on-screen text. It only reads what `analyze`, `propose`, `transcribe`,
`scenes` and `ocr` already stored (no decoding, no model); a signal that was never made is `null` and `missing` says
which command makes it.

```bash
docker run --rm -v "$PWD":/data split-video:ocr at stream.mp4 1:23:45 --root /data [--window 10] [--json]
docker run --rm -v "$PWD":/data split-video:ocr timeline-index stream.mp4 --root /data [--start 0 --end 3600 --step 60] [--json]
```

Over HTTP: `GET /api/v1/assets/{id}/at?time=&window=` and `GET /api/v1/assets/{id}/timeline?start=&end=&step=`; MCP has
`what_is_happening` and `timeline_index`. All three return the same JSON; its shape (version 1) is in
[docs/time-index.md](time-index.md).

## Everything about a recording in one call (`report`)

`report` returns duration, silence gaps, loudness, music / speech / applause regions, scene changes, screen activity, a
transcript summary and on-screen text for a whole recording as time-bucketed JSON that stays under 40 KB however long
the recording is (about 24 KB for 3 hours with every signal). It only reads what other commands stored; `--prepare`
first makes the cheap missing ones (loudness curve, silence scan, audio classes), never a transcript, scenes or text.

```bash
docker run --rm -v "$PWD":/data split-video:ocr report stream.mp4 --root /data --prepare          # a table
docker run --rm -v "$PWD":/data split-video:ocr report stream.mp4 --root /data --json [--bucket-seconds 60]
```

Over HTTP: `GET /api/v1/assets/{id}/report` and `POST /api/v1/assets/{id}/report/prepare` (a job); MCP has
`media_report`. All three return the same JSON, documented in [docs/media-report.md](media-report.md).

## Suggest highlights (`highlights`)

`highlights` is a deterministic first pass at "what should I cut?": it scores windows of a long recording from the
signals other commands stored (speech density, loudness, applause and music, scene changes, screen activity, on-screen
text, keywords, minus silence) and lists ranked, non-overlapping candidates with the reasons for each. Presets tune
the weights for a `gig`, a coding `stream` or a `lecture`; `--weight signal=value` overrides one. It only reads what was
stored (no decoding, no model) and proposes, it does not decide.

```bash
docker run --rm -v "$PWD":/data split-video:ocr highlights stream.mp4 --root /data --preset stream --count 10   # a table
docker run --rm -v "$PWD":/data split-video:ocr highlights gig.mp4 --root /data --preset gig --weight applause=3 --json
```

Over HTTP: `GET /api/v1/assets/{id}/highlights?preset=&count=&keywords=&weights=speech:2`; MCP has `suggest_highlights`. Reviewing the suggestions (accept, dismiss, adjust) and making them into clips on the timeline is
`highlight-reviews`, `review-highlight` and `make-short` (CLI), `get_highlight_reviews`, `review_highlight` and `make_short` (MCP) and
the `highlight-reviews` and `/project/highlights` routes: see [docs/highlights.md](highlights.md#review-and-make-a-short-spl-64).
All three return the same JSON; the method, the preset weight table and a worked example are in
[docs/highlights.md](highlights.md).

## Find dead stretches (`dead-stretches`)

`dead-stretches` lists the spans of a recording where speech is sparse AND screen activity is low for longer than a
threshold: a long build, an install bar, idle typing, a speaker who walked away. Each span comes with the signals it was
judged on, so you (or an agent) can accept, trim or reject it. It only reads what other commands stored (a transcript
from `transcribe`, activity from `scenes`, optionally the silence scan from `propose` or `report --prepare`), decodes
nothing and **does not cut or speed anything up**: the spans are the input for a condensed plan.

```bash
docker run --rm -v "$PWD":/data split-video:ocr dead-stretches stream.mp4 --root /data                      # a list
docker run --rm -v "$PWD":/data split-video:ocr dead-stretches stream.mp4 --root /data --preset stream --json
```

Over HTTP: `GET /api/v1/assets/{id}/dead-stretches?preset=&min_seconds=&max_words_per_minute=&max_activity=&start=&end=`;
MCP has `find_dead_stretches`. All three return the same JSON:

```json
{"version": 1, "asset": "a_...", "preset": "default",
 "params": {"min_seconds": 30.0, "max_words_per_minute": 20.0, "max_activity": 0.15, "start": 0.0, "end": 600.0,
            "smooth_seconds": 10.0},
 "signals": {"available": {"speech": true, "scenes": true, "...": false}, "missing": [], "used": ["speech", "scenes"]},
 "spans": [{"start": 260.0, "end": 330.0, "duration": 70.0,
            "reason": "sparse speech (1.7 words/min) and little on screen (activity 0.1) for 70 s",
            "signals": {"words_per_minute": 1.7, "word_count": 2, "activity_mean": 0.1, "activity_max": 0.1,
                        "silence_share": 1.0}}],
 "total_seconds": 70.0, "notes": []}
```

`spans` is a list of `{start, end, reason, signals}` in seconds on the asset's timeline, so it can be mapped straight
into a condensed plan (speed these up or cut them). A signal that was not judged is `null`.

| Parameter (CLI flag) | Default | Meaning |
| --- | --- | --- |
| `preset` (`--preset`) | `default` | `default`, `stream` or `lecture`: the defaults of the three thresholds below |
| `min_seconds` (`--min-seconds`) | 30 | A span must be at least this long (`stream` 20, `lecture` 45) |
| `max_words_per_minute` (`--max-wpm`) | 20 | Most words started per minute inside a span (`stream` 15, `lecture` 30) |
| `max_activity` (`--max-activity`) | 0.15 | Highest mean screen activity, 0 to 1 (`stream` 0.20, `lecture` 0.10) |
| `start`, `end` (`--start`, `--end`) | whole recording | Only look in this range |

Activity is the 0 to 1 curve of `scenes`: about 0 for a still picture, 0.05 to 0.2 for typing in an otherwise still
editor, 0.2 to 0.5 for something moving. An explicit threshold beats the preset's.

How it decides: each second is quiet when the 10 s around it has at most `max_words_per_minute` words per minute and a
mean activity of at most `max_activity`; a second whose own activity is a spike (above 3 times `max_activity` and at
least 0.4: a cut, a window switch, a scroll) is never quiet, so one event ends a wait. Runs of quiet seconds are trimmed
to the last word or busy second on each side and kept when they last `min_seconds`. Edges are accurate to about a
second; the signals are measured on the final span. `silence_share` (0 to 1, from the stored silence scan) is
information only: it never decides a span.

Missing signals degrade, they do not fail: without a transcript only the screen is judged and `notes` says a span may
contain talking; without `scenes` only speech is judged and a span may have things moving on screen; `signals.missing`
says which command makes each. Only when neither is stored the call fails (409 over HTTP, exit 1 on the CLI) and the
message names `transcribe` and `scenes`. The spans do not overlap and are at least `min_seconds` long, so a recording
has at most `duration / min_seconds` of them.

## Find sections for a long-form cut (`sections`)

Highlights are 20 to 30 second moments, made for Shorts. To cut a one or two hour recording down to 15 or 20 minutes you
need minutes-long pieces to keep or drop, and `sections` proposes them: contiguous spans (about `--target-seconds`
each, default 300, never under `--min-seconds` 120 or over `--max-seconds` 600) cut where the topic changes. It reads
only stored signals (transcript, on-screen text from `ocr`, scene data from `scenes`, and dead stretches), decodes
nothing and cuts nothing.

```bash
split-video sections stream.mp4 --root . --dead-preset stream          # a table
split-video sections stream.mp4 --root . --json                         # the same JSON as the API and the MCP tool
curl 'http://localhost:8000/api/v1/assets/a_.../sections?target_seconds=240'
```

- A candidate boundary every 30 s is scored from what is stored: how different the words said in the 2 minutes after
  it are from the 2 minutes before (the topic), how different the text on screen is, and how many scene cuts are near.
  Dead stretches are hard boundaries and always their own section (`title_hint` `(quiet stretch)`).
- On real speech neighbouring windows nearly always differ, so a strength threshold alone gives dozens of tiny sections.
  The number of boundaries is capped instead: about `duration / target_seconds - 1`, strongest first, at least
  `--min-seconds` apart. `--target-seconds 150` gives finer sections, `600` coarser.
- Each section has `title_hint`, `key_terms` (words said here more than in the other sections), `screen_terms` (the same
  for text on screen; a term must show in two readings, so a misread frame is not a title), `opening` (the first words), what started it
  (`starts_because`), the `signals` it was judged on (speech rate, screen activity, silence share, dead share, scene
  cuts) and a `score` with `rank` and `score_parts`. The score (speech, screen activity, the novelty of the boundary,
  minus dead time) is for ordering. It does not know what is interesting: read the `opening` and the transcript range of
  the ones you are considering.
- Every section is `{start, end, ...}`, so the ones you pick are the `keep` spans of `condense`.
- Without a transcript, on-screen text or scene data that signal is not judged (`notes` says so); with none of them it is
  an error naming the commands to run.

Tested on a synthetic talk with four marked topic changes (boundaries within 30 s) and tried by hand on a 97 minute
coding stream, where it gave 34 sections, 13 of them quiet stretches. Topic words on a stream where the speaker
mostly watches agents work are weak, so expect to read the opening of a section before keeping it.
