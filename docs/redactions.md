# Redactions

Hide a part of a recording in the finished video: blur or cover a region of the picture, mute or bleep the sound. They are
for secrets that a screen recording shows or says (see [secret scan](secret-scan.md)), but they hide anything.

**It lowers the risk of publishing something you meant to hide. It does not remove it.** Look at the preview and listen to
the render before you publish: a region that is a little too small, a span that starts a second late, or a copy of the
content somewhere else in the picture is not hidden.

## The four kinds

| `kind` | what it does | `region` |
| --- | --- | --- |
| `blur` | the region of the picture is pixelated into blocks of at least 10 px and smoothed until it cannot be read | required |
| `box` | the region is covered by a solid black box | required |
| `mute` | the finished video's sound is silent over the span | none |
| `bleep` | the finished video's sound is a 1 kHz tone over the span | none |

`region` is `{x, y, w, h}`: fractions of the **source frame** with the origin at its top-left, like a clip's crop (x, y in 0..1,
w and h at least 0.01, x+w and y+h at most 1). It is applied to the clip's own picture before the clip is cropped, fitted,
scaled or moved, so the same numbers cover the same pixels whatever the export does with the clip.

## Anchored to the recording

A redaction is `{id, asset, start, end, kind, region?}`: `start` and `end` are seconds **into the recording** (`asset`), not
into the finished video. Like a chapter, it follows its content: cut, trim, reorder or reuse the recording and every clip of
it that shows any part of the span is redacted. A span no clip shows has no effect.

- A blur or box is drawn on each clip's picture for the part of the span the clip shows. Overlay clips are covered too.
- A mute or bleep acts on the **finished mix**: everything heard over the span, from every track, is silenced (a bleep adds the
  tone), so nothing leaks through a second source. The edges are hard cuts.
- Words spoken over a mute or bleep are **not captioned**.
- The preview frame and the preview range use the same filter graph as the export, so what you see is what you get. The
  preview reads the 640 px proxy when there is one; the region is a fraction, so it covers the same part of the picture.
- Single-clip exports (each segment as its own file, shorts from `clips` mode) carry the project's redactions.

## Ops

```json
{"op": "add_redaction", "id": "r1", "asset": "a_0123456789abcdef", "start": 120.5, "end": 126.0,
 "kind": "blur", "region": {"x": 0.1, "y": 0.4, "w": 0.6, "h": 0.1}}
{"op": "add_redaction", "asset": "a_0123456789abcdef", "start": 301.0, "end": 304.5, "kind": "mute"}
{"op": "remove_redaction", "redaction": "r1"}
```

They are ordinary [edit ops](edit-ops.md) (`apply_ops`, `compose apply-ops`, `POST .../ops`), so they are revisioned, atomic,
undoable and dry-runnable, and the timeline view lists them as `redactions` (`id`, `asset`, `start`, `end`, `kind`,
`region`). A project holds at most 500. Replacing a project with a plan keeps its redactions.

## From confirmed secret findings

`redactions.from_findings(document, pad=1.0, region=None, screen_kind="blur", spoken="mute")` turns the **confirmed**
findings of the secret scan into `add_redaction` ops (flagged and dismissed ones are skipped, so a person's decision comes
first). A screen finding becomes a `blur` (or `box`) from the frame before the one that saw it to the end of its span, a
spoken one a `mute` (or `bleep`); both are widened by `pad` seconds. The text scan knows when a secret was on screen but not
where, so `region` defaults to the whole frame: pass the box of the terminal pane to hide less. Apply the ops with
`apply_ops`; confirming a finding does not redact anything by itself.

One call does both: `POST /api/v1/compose/projects/{name}/redact-secrets` (body `{asset, pad?, region?, screen_kind?,
spoken?}`, `If-Match`, `?dry_run=true`), CLI `split-video redact-secrets PROJECT --asset ASSET [--region x,y,w,h]
[--pad S] [--screen-kind blur|box] [--spoken mute|bleep] [--base-revision N] [--dry-run] [--json]` and MCP
`redact_secrets_in_project`. They apply the confirmed findings as ONE edit (one revision, one undo step) and return the
`apply_ops` result plus `redacted` `{asset, count, by_kind, pad, finding_revision}`. With nothing confirmed it is a 422
(`secret_scan` error) rather than an empty edit.

## File format

The project file's version is 7. `redactions` is written only when there are some. A build that only knows version 6
ignores the list and drops it on its next save, which un-hides the content, so do not open a project with redactions in an
older build.
