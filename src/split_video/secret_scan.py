"""Finding secrets in a recording: on-screen text and spoken words (SPL-173, SPL-174), and the review of the hits
(SPL-177).

A coding stream shows terminals and `.env` files and talks while it does. This module reads the stored on-screen text
(`ocr.py`) and the stored transcript (`transcribe.py`), flags what looks like a credential, and keeps the hits as a
revisioned sidecar beside the video for a person to confirm or dismiss. It lowers the risk of publishing a secret; it
does not remove it. OCR misreads characters, a key can be on screen for less than the sampling interval, and speech
recognition spells keys badly. Review the recording before it goes out.

The secret itself is never kept
-------------------------------
A finding holds the time span, the kind, a MASKED `preview` (a few leading characters at most, then asterisks, with the
variable name for an assignment such as `API_KEY=ab********`), the `length` and a `fingerprint` (the first 12 hex digits
of the SHA-256 of the normalised value, so the same secret seen twice is recognised). The full value exists only while
`scan` runs; it is not stored, logged, returned or put into an error message. The fingerprint of a short or guessable
value (a weak password) can be brute-forced from the sidecar, which is why it is cut to 48 bits and why the sidecar stays
next to the video like every other derived document.

What is flagged
---------------
On-screen (`source: "screen"`), line by line of each stored text state: AWS access key ids (`aws_access_key_id`), GitHub
tokens (`github_token`), Slack tokens, Stripe keys, Google API keys, `sk-` style API keys, JSON web tokens, private key
headers (`private_key_header`), `Bearer` tokens (`bearer_token`), and assignments of a key-like name
(`api_key`, `secret`, `token`, `password`, `access_key`, ... also inside `.env` names such as `STRIPE_SECRET_KEY`) to a
value that is long enough and not a placeholder: `password_assignment` for password names, else `key_assignment`
(a generic high-entropy value next to a key-like word, entropy at least `MIN_ENTROPY` bits per character). A value
inside a better-known shape is reported once, as that shape. A secret that stays on screen over several text states is
one finding spanning all of them.

Spoken (`source: "speech"`): `spoken_character_run` (a run of at least `MIN_SPOKEN_CHARS` spelled-out letters, digits
or number words with short gaps: "a k i a one two ..."), `spoken_secret_after_cue` (a key-like phrase such as "api
key", "password" or "token" followed within a few words by a run of at least `MIN_CUED_CHARS` such characters or one
long mixed word), and the screen shapes inside the transcript text (a transcript that wrote a token out whole).

The finding
-----------
    {"id": "f_...", "source": "screen"|"speech", "kind": "github_token", "label": "GitHub token",
     "start": 12.0, "end": 42.0, "earliest_start": 0.0, "frame_time": 12.0, "line": 3,
     "preview": "GITHUB_TOKEN=gh********", "length": 40, "fingerprint": "9f2c1a7b3d04", "status": "flagged"}

For the screen `start` is the time of the first sampled frame that showed it, `earliest_start` the sampled frame
before it (the secret appeared somewhere after that; a redaction should start there), `end` when the text on screen was
replaced, `frame_time` the frame to show a reviewer (`GET /assets/{id}/frame?time=`) and `line` the 0-based line in the
frame's text. For speech `start`/`end` are the first and last word, `earliest_start` is `start`, `frame_time` and `line`
are null. `id` is stable for the same kind, fingerprint and start, so a re-scan keeps its review decisions.
`status` is `flagged` (new), `confirmed` (a person says it is a secret: redact it) or `dismissed` (a false alarm).

The document (version 1)
------------------------
Stored through `MediaStore.save_cache(<asset media id>, "secret-findings", ...)`: a sidecar next to the video, so it
survives the `make dev` container and a changed file starts afresh. Revisioned like a project (0 when nothing was
saved, each write adds 1, writes take `base_revision`, a stale one is a `RevisionConflictError` with nothing written):

    {"version": 1, "revision": 2, "asset": "a_...", "sources": {"screen": "scanned", "speech": "no_transcript"},
     "findings": [...]}

`sources` is what the last scan did per source: `scanned`, `no_ocr` (run `ocr` first; its `--interval` is the sampling
rate of the screen scan) or `no_transcript` (run `transcribe`). A re-scan replaces the findings of the sources it
scanned: a still-detected finding keeps its status, a confirmed one that is no longer detected is kept (a person
decided, and OCR is noisy), flagged and dismissed ones that are gone are dropped. Findings of sources not scanned are
untouched.
"""

from __future__ import annotations

import hashlib
import math
import re
import threading
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from split_video import assets, ocr, transcribe
from split_video import store as store_module
from split_video.media_store import MediaStore
from split_video.timeline import TimelineError

VERSION = 1
CACHE_NAME = "secret-findings"
SOURCES = ("screen", "speech")
STATUSES = ("flagged", "confirmed", "dismissed")
MIN_ENTROPY = 3.0
MIN_VALUE_CHARS = 8
MIN_SPOKEN_CHARS = 8
MIN_CUED_CHARS = 4
MAX_WORD_GAP = 1.5  # seconds between spoken characters of one run
CUE_REACH = 3  # words between a cue and the value it announces
MERGE_GAP = 1.0  # screen findings of one secret closer than this are one finding
FINGERPRINT_CHARS = 12
MAX_IDS = 500

_LOCK = threading.Lock()


class SecretScanError(TimelineError):
    """The scan or review request is refused (unknown source, status or finding)."""


@dataclass(frozen=True)
class _Shape:
    kind: str
    label: str
    pattern: re.Pattern[str]
    group: int = 0  # the group that is the secret value
    reveal: bool = False  # the match is a public marker (a header), not a secret


def _shape(kind: str, label: str, pattern: str, **kw: Any) -> _Shape:
    return _Shape(kind, label, re.compile(pattern), **kw)


# Well-known shapes, most specific first. None of these is a secret; they describe one.
SHAPES: tuple[_Shape, ...] = (
    _shape("private_key_header", "Private key", r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY(?: BLOCK)?-----", reveal=True),
    _shape("aws_access_key_id", "AWS access key id", r"\b(?:AKIA|ASIA|ABIA|ACCA)[A-Z2-7]{16}\b"),
    _shape("github_token", "GitHub token", r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{22,})"),
    _shape("slack_token", "Slack token", r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    _shape("stripe_key", "Stripe key", r"\b[sr]k_(?:live|test)_[A-Za-z0-9]{16,}"),
    _shape("google_api_key", "Google API key", r"\bAIza[0-9A-Za-z_-]{35}\b"),
    _shape("json_web_token", "JSON web token", r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    _shape("api_key", "API key (sk- style)", r"\bsk-[A-Za-z0-9][A-Za-z0-9_-]{19,}"),
    _shape("bearer_token", "Bearer token", r"(?i)\bbearer\s+([A-Za-z0-9._~+/=-]{20,})", group=1),
)

_NAME = (
    r"[\w.-]*(?:api[_-]?key|secret|token|passw(?:or)?d|passwd|pwd|passphrase|credential|private[_-]?key|"
    r"access[_-]?key|auth[_-]?key)[\w.-]*"
)
_ASSIGNMENT = re.compile(rf"(?i)\b({_NAME})[\"']?\s*(?::|=|=>|:=)\s*[\"']?([^\s\"',;]{{{MIN_VALUE_CHARS},}})")
_PASSWORD_NAME = re.compile(r"(?i)passw|pwd|passphrase")
_PLACEHOLDER = re.compile(
    r"(?i)^(?:\$|\{\{|<|%|\*+$|x+$|\.+$|-+$|_+$|your[-_ ]|my[-_ ]|example|changeme|change[-_]me|placeholder|"
    r"redacted|null$|none$|true$|false$|os\.environ|process\.env|getenv|env\[|config\.|settings\.|self\.|args\.|"
    r"input\(|prompt\(|secrets?\.|\(|\[)"
)

_CUE = re.compile(
    r"(?i)^(?:api|secret|token|tokens|password|passwords|passcode|passphrase|credentials?|key|keys|pat|bearer)$"
)

_DIGIT_WORDS = {
    "zero": "0",
    "oh": "0",
    "one": "1",
    "two": "2",
    "three": "3",
    "four": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8",
    "nine": "9",
}
_NATO = {
    w: w[0]
    for w in [
        "alpha",
        "alfa",
        "bravo",
        "charlie",
        "delta",
        "echo",
        "foxtrot",
        "golf",
        "hotel",
        "india",
        "juliet",
        "kilo",
        "lima",
        "mike",
        "november",
        "oscar",
        "papa",
        "quebec",
        "romeo",
        "sierra",
        "tango",
        "uniform",
        "victor",
        "whiskey",
        "xray",
        "x-ray",
        "yankee",
        "zulu",
    ]
}
_LABELS = {s.kind: s.label for s in SHAPES} | {
    "password_assignment": "Password assignment",
    "key_assignment": "Key or token assignment",
    "spoken_character_run": "Spoken characters",
    "spoken_secret_after_cue": "Spoken secret after a key word",
}


# --- masking and identity -----------------------------------------------------------------------


def entropy(value: str) -> float:
    """Shannon entropy of `value` in bits per character."""
    counts = Counter(value)
    n = len(value)
    return -sum(c / n * math.log2(c / n) for c in counts.values()) if n else 0.0


def fingerprint(value: str) -> str:
    """The first `FINGERPRINT_CHARS` hex digits of the SHA-256 of the value (whitespace and case-insensitive spoken
    runs are normalised before this by the caller)."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:FINGERPRINT_CHARS]


def mask(value: str, *, name: str | None = None, reveal: bool = False) -> str:
    """The preview kept in place of `value`: at most two leading characters of a value of 10 or more, then asterisks,
    after the variable `name` for an assignment. A public marker (`reveal`) is shown as it is."""
    shown = value if reveal else value[: 2 if len(value) >= 10 else 0] + "*" * 8
    return f"{name[:40]}={shown}" if name else shown


# --- detection ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Hit:
    kind: str
    preview: str
    length: int
    fingerprint: str
    start: int = 0  # character span in the scanned text, to drop overlaps
    end: int = 0


def _hit(kind: str, value: str, start: int, end: int, *, name: str | None = None, reveal: bool = False) -> _Hit:
    return _Hit(kind, mask(value, name=name, reveal=reveal), len(value), fingerprint(value), start, end)


def detect_text(text: str) -> list[_Hit]:
    """The secret-shaped things in one line of text. A value inside a better-known shape is reported only as that."""
    hits: list[_Hit] = []
    for shape in SHAPES:
        for m in shape.pattern.finditer(text):
            value = m.group(shape.group)
            hits.append(_hit(shape.kind, value, m.start(shape.group), m.end(shape.group), reveal=shape.reveal))
    for m in _ASSIGNMENT.finditer(text):
        name, value = m.group(1), m.group(2).rstrip(".")
        if (
            len(value) < MIN_VALUE_CHARS
            or _PLACEHOLDER.match(value)
            or entropy(value) < MIN_ENTROPY
            or not (any(c.isdigit() for c in value) or (value.lower() != value and value.upper() != value))
        ):
            continue
        start, end = m.start(2), m.start(2) + len(value)
        if any(h.start < end and start < h.end for h in hits):
            continue
        kind = "password_assignment" if _PASSWORD_NAME.search(name) else "key_assignment"
        hits.append(_hit(kind, value, start, end, name=name))
    hits.sort(key=lambda h: h.start)
    return hits


def _spoken_chars(word: str) -> str | None:
    """The characters one transcribed word stands for when it is a spelled-out one (`a`, `7`, `seven`, `bravo`, a short
    digit group), else None."""
    token = re.sub(r"[^\w-]", "", word.strip().lower())
    if not token:
        return None
    if token in _DIGIT_WORDS:
        return _DIGIT_WORDS[token]
    if token in _NATO:
        return _NATO[token]
    if len(token) == 1 and token.isalnum():
        return token
    if token.isdigit():
        return token
    return None


def _flatten(transcript: dict[str, Any]) -> list[tuple[float, float, str]]:
    flat = [(w["start"], w["end"], w["word"].strip()) for s in transcript["segments"] for w in s["words"]]
    flat.sort(key=lambda w: (w[0], w[1]))
    return flat


def detect_speech(words: list[tuple[float, float, str]]) -> list[tuple[float, float, _Hit]]:
    """`(start, end, hit)` for the spoken secrets in time-ordered `(start, end, word)` words."""
    out: list[tuple[float, float, _Hit]] = []
    # whole tokens written out by the recogniser
    text = " ".join(w for _, _, w in words)
    offsets, pos = [], 0
    for _, _, w in words:
        offsets.append(pos)
        pos += len(w) + 1
    for hit in detect_text(text):
        first = max(i for i, o in enumerate(offsets) if o <= hit.start)
        last = max(i for i, o in enumerate(offsets) if o < hit.end)
        out.append((words[first][0], words[last][1], hit))
    # spelled-out runs
    i = 0
    while i < len(words):
        chars = _spoken_chars(words[i][2])
        if chars is None:
            i += 1
            continue
        j, value = i, chars
        while (
            j + 1 < len(words)
            and (nxt := _spoken_chars(words[j + 1][2])) is not None
            and words[j + 1][0] - words[j][1] <= MAX_WORD_GAP
        ):
            j += 1
            value += nxt
        cue = _cue_before(words, i)
        threshold = MIN_CUED_CHARS if cue else MIN_SPOKEN_CHARS
        if len(value) >= threshold:
            kind = "spoken_secret_after_cue" if cue else "spoken_character_run"
            out.append((words[i][0], words[j][1], _hit(kind, value.upper(), 0, 0)))
        i = j + 1
    # one long mixed word right after a cue ("my password is hunter2abc")
    for k, (_, _, w) in enumerate(words):
        token = re.sub(r"[^\w]", "", w)
        if (
            _cue_before(words, k) is not None
            and len(token) >= 8
            and any(c.isdigit() for c in token)
            and any(c.isalpha() for c in token)
            and not any(a <= words[k][0] < b for a, b, _ in out)
        ):
            out.append((words[k][0], words[k][1], _hit("spoken_secret_after_cue", token, 0, 0)))
    out.sort(key=lambda t: (t[0], t[1]))
    return out


def _cue_before(words: list[tuple[float, float, str]], index: int) -> str | None:
    """The key-like word (`password`, `api key`) within `CUE_REACH` words before `index`, if any."""
    for k in range(index - 1, max(-1, index - 1 - CUE_REACH), -1):
        token = re.sub(r"[^\w]", "", words[k][2])
        if _CUE.match(token):
            return token.lower()
    return None


# --- findings -----------------------------------------------------------------------------------


def _finding_id(source: str, kind: str, fp: str, start: float) -> str:
    return "f_" + hashlib.sha256(f"{source}|{kind}|{fp}|{start:.3f}".encode()).hexdigest()[:12]


def _finding(source: str, hit: _Hit, start: float, end: float, **extra: Any) -> dict[str, Any]:
    return {
        "id": _finding_id(source, hit.kind, hit.fingerprint, start),
        "source": source,
        "kind": hit.kind,
        "label": _LABELS[hit.kind],
        "start": round(start, 3),
        "end": round(end, 3),
        "earliest_start": round(extra.get("earliest_start", start), 3),
        "frame_time": extra.get("frame_time"),
        "line": extra.get("line"),
        "preview": hit.preview,
        "length": hit.length,
        "fingerprint": hit.fingerprint,
        "status": "flagged",
    }


def scan_screen(document: dict[str, Any]) -> list[dict[str, Any]]:
    """Findings (status `flagged`) in a stored on-screen text document."""
    times = sorted(f["time"] for f in document["frames"])
    found: list[dict[str, Any]] = []
    for state in ocr.states(document):
        before = [t for t in times if t < state["time"]]
        earliest = before[-1] if before else 0.0
        for line_no, line in enumerate(state["lines"]):
            for hit in detect_text(line):
                found.append(
                    _finding(
                        "screen",
                        hit,
                        state["time"],
                        state["until"],
                        earliest_start=earliest,
                        frame_time=state["time"],
                        line=line_no,
                    )
                )
    return _merge_screen(found)


def _merge_screen(found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One finding per secret that stays on screen across consecutive states (the first state's id, frame and line)."""
    merged: list[dict[str, Any]] = []
    open_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for f in sorted(found, key=lambda f: f["start"]):
        key = (f["kind"], f["fingerprint"])
        current = open_by_key.get(key)
        if current is not None and f["start"] <= current["end"] + MERGE_GAP:
            current["end"] = max(current["end"], f["end"])
            continue
        open_by_key[key] = f
        merged.append(f)
    return merged


def scan_speech(transcript: dict[str, Any]) -> list[dict[str, Any]]:
    """Findings (status `flagged`) in a stored transcript."""
    return [_finding("speech", hit, a, b) for a, b, hit in detect_speech(_flatten(transcript))]


# --- the document -------------------------------------------------------------------------------


def _doc(asset_id: str, revision: int, sources: dict[str, str], findings: list[dict[str, Any]]) -> dict[str, Any]:
    return {"version": VERSION, "revision": revision, "asset": asset_id, "sources": sources, "findings": findings}


def load(media: MediaStore, asset_id: str, *, status: str | None = None) -> dict[str, Any]:
    """The asset's findings document (no findings, revision 0 when nothing was saved), with only the findings of
    `status` when given. `AssetNotFoundError` for an unknown id, `SecretScanError` for an unknown status."""
    if status is not None and status not in STATUSES:
        raise SecretScanError(f"unknown status {status!r}; valid: {', '.join(STATUSES)}")
    asset = assets.get_asset(media, asset_id)
    stored = media.load_cache(asset.path, CACHE_NAME)
    if not isinstance(stored, dict) or stored.get("version") != VERSION or not isinstance(stored.get("findings"), list):
        doc = _doc(asset.id, 0, {}, [])
    else:
        doc = _doc(asset.id, int(stored.get("revision", 0)), dict(stored.get("sources") or {}), stored["findings"])
    if status is not None:
        doc["findings"] = [f for f in doc["findings"] if f["status"] == status]
    return doc


def scan(
    media: MediaStore, asset_id: str, sources: Iterable[str] | None = None, *, base_revision: int | None = None
) -> dict[str, Any]:
    """Scan the stored on-screen text and/or transcript of the asset (both by default), merge the hits into the stored
    findings as the module docstring says, and return the new document (revision + 1). A source without stored data is
    reported in `sources` (`no_ocr`, `no_transcript`) and left alone. `SecretScanError` for an unknown source,
    `RevisionConflictError` for a stale `base_revision` (nothing written), `AssetNotFoundError` for an unknown asset."""
    chosen = list(dict.fromkeys(SOURCES if sources is None else sources))
    unknown = [s for s in chosen if s not in SOURCES]
    if unknown or not chosen:
        raise SecretScanError(
            f"unknown source(s): {', '.join(map(str, unknown)) or '(none given)'}; valid: screen, speech"
        )
    asset = assets.get_asset(media, asset_id)
    fresh: dict[str, list[dict[str, Any]]] = {}
    outcome: dict[str, str] = {}
    if "screen" in chosen:
        document = ocr.load(media, asset.id)
        outcome["screen"] = "no_ocr" if document is None else "scanned"
        if document is not None:
            fresh["screen"] = scan_screen(document)
    if "speech" in chosen:
        transcript = transcribe.load(media, asset.id)
        outcome["speech"] = "no_transcript" if transcript is None else "scanned"
        if transcript is not None:
            fresh["speech"] = scan_speech(transcript)
    with _LOCK:
        current = load(media, asset.id)
        store_module.check_base_revision("secret findings", asset.id, current["revision"], base_revision)
        old = {f["id"]: f for f in current["findings"]}
        kept = [f for f in current["findings"] if f["source"] not in fresh]
        for source, found in fresh.items():
            ids = {f["id"] for f in found}
            for f in found:
                if f["id"] in old:
                    f["status"] = old[f["id"]]["status"]
            kept += found
            kept += [
                f
                for f in current["findings"]
                if f["source"] == source and f["status"] == "confirmed" and f["id"] not in ids
            ]
        kept.sort(key=lambda f: (f["start"], f["source"], f["id"]))
        doc = _doc(asset.id, current["revision"] + 1, {**current["sources"], **outcome}, kept)
        media.save_cache(asset.path, CACHE_NAME, doc)
    return doc


def review(
    media: MediaStore, asset_id: str, ids: Iterable[str], status: str, *, base_revision: int | None = None
) -> dict[str, Any]:
    """Set the status of the findings `ids` to `flagged`, `confirmed` or `dismissed` and return the new document
    (revision + 1). All or nothing: `SecretScanError` for an unknown status or an id that is not a finding (the message
    names the ids, which are not secrets), `RevisionConflictError` for a stale `base_revision`."""
    wanted = list(dict.fromkeys(ids))
    if status not in STATUSES:
        raise SecretScanError(f"unknown status {status!r}; valid: {', '.join(STATUSES)}")
    if not wanted or len(wanted) > MAX_IDS:
        raise SecretScanError(f"give between 1 and {MAX_IDS} finding ids")
    asset = assets.get_asset(media, asset_id)
    with _LOCK:
        current = load(media, asset.id)
        store_module.check_base_revision("secret findings", asset.id, current["revision"], base_revision)
        known = {f["id"] for f in current["findings"]}
        missing = [i for i in wanted if i not in known]
        if missing:
            raise SecretScanError(f"no such finding(s): {', '.join(missing[:10])}")
        findings = [{**f, "status": status} if f["id"] in wanted else f for f in current["findings"]]
        doc = _doc(asset.id, current["revision"] + 1, current["sources"], findings)
        media.save_cache(asset.path, CACHE_NAME, doc)
    return doc
