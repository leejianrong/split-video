# Cleaning up speech: fillers, false starts and silences

A talking recording is full of "um", repeated words, restarts and dead air. Three pieces take them out, in the order you
would do it by hand: **find** the candidates, **review** them, **apply** the ones you kept as one edit.

| Step | API | CLI | MCP |
| --- | --- | --- | --- |
| Find | `GET /api/v1/assets/{id}/transcript/cleanup-candidates` | `split-video cleanup-candidates TARGET` | `find_cleanup_candidates` |
| Silences inside a clip | the `cut_silences` [edit op](edit-ops.md#cutting-silences) | `apply-ops` | `apply_ops` |
| Apply the reviewed cleanup | `POST /api/v1/compose/projects/{name}/cleanup` | `split-video apply-cleanup PROJECT` | `apply_cleanup` |

All three surfaces return the same JSON. The engine is `speech_cleanup.py` (candidates, the one-call apply) and
`silence_cut.py` (the op); the cuts themselves are [`cut_words`](edit-ops.md#cutting-by-transcript) and `cut_silences`.

## Finding candidates

It reads the asset's stored [transcript](analysis.md) (transcribe first) and changes nothing.

```
$ split-video cleanup-candidates a_0123456789abcdef --json
{"asset": "a_0123456789abcdef", "count": 2, "counts": {"filler": 1, "repeat": 1, "false_start": 0},
 "candidates": [
   {"kind": "filler", "text": "um", "first_word": 1, "last_word": 1, "start": 1.0, "end": 1.5,
    "confidence": 0.9, "reason": "hesitation 'um'", "context_before": "hello", "context_after": "the the here",
    "pause_before": 0.5, "pause_after": 0.5},
   {"kind": "repeat", "text": "the", "first_word": 2, "last_word": 2, "start": 2.0, "end": 2.5, ...}],
 "settings": {...}, "notes": []}
```

`start` / `end` are source seconds; `first_word` / `last_word` index the transcript's word list, which is what
`cut_words` takes. `context_before` / `context_after` are the three words around the span and `pause_before` /
`pause_after` the gaps to them, so a reviewer can judge without opening the transcript.

| Kind | What it is | Confidence |
| --- | --- | --- |
| `filler` | A hesitation: `um`, `uh`, `er`, `ah`, `hmm` (and `umm`, `uhh`, `uhm`, `erm`, `hm`, `mm`, `mmm`). Always flagged. | 0.9 |
| `filler` | `you know` or `like`, only when **clearly** a filler: punctuation sets it off (`like,`) or there is a pause of at least `pause` seconds on both sides. "I like it" and "you know what" are left alone. | 0.7 / 0.6 |
| `repeat` | A word or phrase of up to 3 words said twice in a row ("the the", "I went to I went to"). The first copy is the candidate. Emphasis ("very very", "no no", "bye bye") and copies split by a sentence end are skipped. | 0.6 to 0.85 |
| `false_start` | A word cut off ("wh-"), or a fragment that stops, pauses at least `restart_pause` and starts again with the same words ("I was going to ... I was thinking"). The abandoned fragment is the candidate. | 0.6 to 0.85 |

Parameters (query string / `--option` / tool argument):

- `fillers`: replaces the hesitation list. `contextual`: replaces the contextual list (`you know`, `like`); `[]` turns it
  off. Entries may be phrases. Words you name in `fillers` are flagged every time, so keep that list to real fillers.
- `kinds`: only these kinds. `start`, `end`: only candidates in that source range.
- `min_probability` (default 0.35): a word below it is never flagged. Whisper invents low-probability words over silence;
  these are not speech. A word under 0.6 inside a stored silence is dropped the same way.
- `min_confidence` (default 0.5), `pause` (0.25 s), `restart_pause` (0.4 s).

**Whisper often leaves fillers out.** It is trained to produce clean text, so the "um" you hear may never reach the
transcript, and nothing can be found in text that does not hold it. When no filler is found, `notes` says so. A vocabulary
hint to the transcription step would help keep them; transcription is not changed by this feature, so today the
repeats, false starts and silences are the reliable part. This is English only.

Time ranges tagged as not the speaker (an AI voice, played-back audio; see [not-speaker.md](not-speaker.md)) are skipped.

## Cutting silences

The `cut_silences` op removes silences from the clips of the main track and keeps a breathing gap, see
[edit-ops](edit-ops.md#cutting-silences). It uses the stored silence scan; run `split-video report --prepare` (the
`media_report` tool with `prepare`) first.

## Applying a reviewed cleanup

Drop the candidates you want to keep, then send the rest:

```
split-video cleanup-candidates a_0123... --json > found.json     # edit found.json, delete what stays
split-video apply-cleanup talk --selection found.json --silences --min-silence 1.0 --keep 0.25 --dry-run --json
split-video apply-cleanup talk --selection '[{"first_word": 1, "last_word": 2}]' --dry-run   # inline JSON works too
split-video apply-cleanup talk --selection found.json --silences --base-revision 7
```

```json
POST /api/v1/compose/projects/talk/cleanup?dry_run=true      (If-Match: 7)
{"selection": [{"first_word": 1, "last_word": 2}], "silences": {"min_silence": 1.0, "keep": 0.25}}
```

- `selection`: the candidates you kept, as returned (their `first_word` / `last_word` are used), or plain
  `{start, end}` source-second spans. `silences`: omit for no silence cut; `{}` takes the defaults (1.0 s, keep 0.25 s).
  `asset` says whose transcript the selection is in (default: the one asset of the main track); `pad` is the
  `cut_words` pad.
- It runs one `apply_ops` batch (`cut_words`, then `cut_silences`): **all or none, one revision, one undo step**. A stale
  `If-Match` / `--base-revision` / `base_revision` is a 409 (`revision_conflict`) and nothing is written; a refusal of
  either cut is the usual 422 `ops_invalid` report.
- The answer is the `/ops` result plus `cleanup`: `words` and `silences` (each the op's `detail`: every cut with its
  source range, and totals), `source_seconds`, `output_seconds_saved`, `duration_before`, `duration_after`, `warnings`.
  With `dry_run` nothing is written and `cleanup` says what would go.
- It edits a named project. To clean a recording's own timeline use `apply_ops` with `video` and the two ops
  directly.
- Overlay and audio tracks are not cut (warning `ops.cut_words.other_tracks`).
