# Secret scan

Finds credentials that a recording shows or says: an API key in a terminal, a `.env` file on screen, a token read aloud.
It reads the text the editor already has (the on-screen text from `ocr`, the transcript from `transcribe`) and keeps
what it flags as a list of findings for a person to confirm or dismiss.

**It lowers the risk of publishing a secret. It does not remove it.** OCR misreads characters, a key can be on screen for
less time than the OCR sampling interval, and speech recognition spells keys badly. Review the recording before it goes
out.

## The secret is never kept

A finding holds a time span, the kind, a **masked preview** (at most two leading characters of a value of ten or more,
then asterisks, after the variable name for an assignment: `API_KEY=q8********`), the length and a `fingerprint`: the
first 12 hex digits of the SHA-256 of the value, so the same secret seen twice is recognised. The full value exists only
while a scan runs; no output, log, error message or sidecar holds it. The fingerprint of a weak or guessable value can be
brute-forced from the sidecar, so it stays next to the video like the other derived documents.

## What is flagged

On screen, line by line of each text state (`source: "screen"`):

| kind | what |
| --- | --- |
| `aws_access_key_id`, `github_token`, `slack_token`, `stripe_key`, `google_api_key`, `json_web_token`, `api_key` (`sk-` style) | well-known token shapes |
| `private_key_header` | `-----BEGIN ... PRIVATE KEY-----` |
| `bearer_token` | `Bearer <token>` |
| `password_assignment`, `key_assignment` | a name containing `password`, `secret`, `token`, `api_key`, `access_key`, ... (so `STRIPE_SECRET_KEY=` in a `.env` file too) assigned a value of 8+ characters with entropy of at least 3 bits per character that is not a placeholder (`your-key-here`, `${VAR}`, `os.environ[...]`, `*****`) |

A value inside a better-known shape is reported once, as that shape. A secret that stays on screen over several text
states is one finding spanning all of them.

Spoken (`source: "speech"`): `spoken_character_run` (eight or more spelled letters, digits or number words close together:
"a k i a one two ..."), `spoken_secret_after_cue` (four or more after a key-like word such as "api key", "password" or
"token", or one long word mixing letters and digits), and the screen shapes when the transcript wrote a token out whole.
Counting aloud will be flagged; that is what the review is for.

## The sampling rate

The screen scan reads the stored OCR document, so its sampling rate is the one `ocr` was run with
(`split-video ocr --interval 5`; the default is one frame every 30 s plus scene changes). A secret on screen between two
sampled frames is missed. Each screen finding has `earliest_start` (the sampled frame before the one that saw it), because
the secret appeared somewhere after that. A source without stored data is reported (`no_ocr`, `no_transcript`) and not
scanned; the scan never starts OCR or transcription behind your back.

## The findings document (version 1)

One JSON document per asset in the sidecar beside the video, **revisioned like a project**: `revision` is 0 when nothing
was scanned, each write adds 1, a write may say which revision it is based on and a stale one is rejected with
`revision_conflict` (nothing written).

```json
{
  "version": 1,
  "revision": 2,
  "asset": "a_0123456789abcdef",
  "sources": {"screen": "scanned", "speech": "no_transcript"},
  "findings": [
    {"id": "f_9f2c1a7b3d04", "source": "screen", "kind": "key_assignment", "label": "Key or token assignment",
     "start": 30.0, "end": 90.0, "earliest_start": 0.0, "frame_time": 30.0, "line": 1,
     "preview": "API_KEY=q8********", "length": 16, "fingerprint": "5d1f0c9a77be", "status": "flagged"}
  ]
}
```

`start`/`end` are the span the text was on screen (screen) or the first and last word (speech). `frame_time` is the
frame to show a reviewer (`GET /assets/{id}/frame?time=`), `line` the 0-based line of that frame's text; both are null for
speech. `id` is stable for the same kind, fingerprint and start, so a re-scan keeps your decisions.

`status` is `flagged` (new), `confirmed` (a real secret: redact it) or `dismissed` (a false alarm). A re-scan replaces the
findings of the sources it scanned: a finding still detected keeps its status, a confirmed one that is no longer detected is
kept, flagged and dismissed ones that are gone are dropped.

## Use it

| | read | scan | review |
| --- | --- | --- | --- |
| API | `GET /assets/{id}/secrets[?status=]` | `POST /assets/{id}/secrets/scan` `{"sources": [...]}` | `POST /assets/{id}/secrets/review` `{"ids": [...], "status": "confirmed"}` |
| CLI | `split-video secrets TARGET` | `split-video secrets-scan TARGET [--source screen]` | `split-video secrets-review TARGET ID... --status confirmed` |
| MCP | `get_secret_findings` | `scan_secrets` | `review_secrets` |

Writes take `If-Match` / `--base-revision` / `base_revision`. All three return the same JSON; `--json` prints it from the
CLI. A review is all or nothing. Hiding a confirmed finding in the render (blur, mute) is a separate step.
