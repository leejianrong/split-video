# Publish metadata

The title, description and tags a recording is published with. An agent can draft them from the transcript
(`transcript_digest`, `transcript_range`); this gives them a place to live until somebody uploads. Nothing calls a
platform API.

It is one JSON document per asset in the sidecar beside the video (`.split-video-cache/`, the same place as the highlight
reviews), so it survives the Docker dev container. It is **revisioned like a project**: `revision` is 0 when nothing was
saved, each write adds 1, and a write may say which revision it is based on. A stale one is rejected with
`revision_conflict` and nothing is written.

## Shape (version 1)

```json
{
  "version": 1,
  "revision": 3,
  "asset": "a_0123456789abcdef",
  "metadata": {
    "title": "How the cache works",
    "description": "A walk through the cache layer.\n\n0:00 Intro\n...",
    "tags": ["cache", "python"],
    "chapters": {"timeline": "launch-cut"}
  }
}
```

| Field | Rule |
| --- | --- |
| `title` | at most 100 characters |
| `description` | at most 5000 characters |
| `tags` | at most 30, each at most 50 characters, 500 in all; duplicates (ignoring case) are dropped |
| `chapters` | `null`, or `{"timeline": "<name>"}`: the timeline project whose chapters (`compose chapters`) are published with this metadata. A reference only, it is not checked against the projects |

The limits are YouTube's. A write names the fields to change; the others are kept, and `chapters: null` clears the
reference. A value over its limit is refused (422) and nothing is written.

## Surfaces

| Surface | Read | Write |
| --- | --- | --- |
| HTTP | `GET /api/v1/assets/{id}/publish-metadata` | `PUT /api/v1/assets/{id}/publish-metadata` with a JSON body of the fields, `If-Match: <revision>` |
| CLI | `split-video publish-metadata TARGET [--json]` | `... --title T --description D --tags a,b --chapters-timeline NAME` (or `--no-chapters`), `--base-revision N` (a stale one exits 3) |
| MCP | `get_publish_metadata(asset)` | `set_publish_metadata(asset, title?, description?, tags?, chapters?, clear_chapters?, base_revision?)` |

All three return the document above. The editor does not need a new screen: it reads and writes this route.
