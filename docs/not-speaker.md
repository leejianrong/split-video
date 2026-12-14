# Not-the-speaker ranges

A recording can hold other voices: an AI voice reading a prompt, a clip played back, a guest. The transcript has all of them,
so filler detection and highlight scoring would count somebody else's words as the speaker's. This lets an agent or a person
tag those time ranges. Nothing identifies a speaker automatically: the ranges are given.

What skips a tagged range:

- **Cleanup candidates** (`find_cleanup_candidates`, `split-video cleanup-candidates`, `GET /assets/{id}/transcript/cleanup-candidates`):
  a word whose middle is inside a range is never flagged and never part of a filler, repeat or false start. The result's
  `notes` say how many words were left out.
- **Highlight scoring** (`suggest_highlights`): the words in a range are not counted in the speech-rate signal (nor as a spoken
  keyword), and `notes` say how many ranges were left out.

Not affected: the transcript itself, captions, search, the time index and the cuts you make yourself.

## Storage

One JSON document per asset in the sidecar beside the video (`.split-video-cache/`), so it survives the Docker dev container,
and a changed file starts with none. It is **revisioned like a project**: `revision` is 0 when nothing was saved, each write
adds 1, and a write may say which revision it is based on (`If-Match`, `--base-revision`, MCP `base_revision`); a stale one is
`revision_conflict` and nothing is written.

```json
{
  "version": 1,
  "revision": 2,
  "asset": "a_0123456789abcdef",
  "spans": [{"start": 62.0, "end": 95.5, "label": "AI voice"}]
}
```

`start` and `end` are seconds into the asset with `0 <= start < end <= duration`; `label` is optional text (at most 100
characters); at most 500 spans. A write **replaces** the whole list; overlapping or touching ranges are merged (the first
non-empty label is kept) and the list is stored sorted. `[]` clears it.

## Surfaces

| | Read | Write |
| --- | --- | --- |
| HTTP | `GET /api/v1/assets/{id}/not-speaker-spans` | `PUT /api/v1/assets/{id}/not-speaker-spans` with `{"spans": [...]}`; 404 unknown asset, 422 a bad range, 409 stale `If-Match` |
| CLI | `split-video not-speaker TARGET [--json]` | `--span 1:02-1:35` (repeatable, replaces), `--add START-END` (adds), `--clear`; `--label`, `--base-revision` |
| MCP | `get_not_speaker_spans(asset)` | `set_not_speaker_spans(asset, spans, base_revision?)` |

All three return the document above.
