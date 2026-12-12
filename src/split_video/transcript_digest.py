"""A bounded digest of a transcript: read a whole 1-2 hour recording in a few calls (SPL-148).

`transcript_digest` cuts the recording into fixed windows (`chunk_seconds`, default 60) and returns, for each, what an
agent needs to decide where to look: when it is, how many words and how fast, how much of it is silence, how busy the
screen is, and the first words said plus a few key terms. It does not summarise or judge: to read a chunk, call
`transcript_range(start, end)` with its `start` and `end`. It answers from stored signals (the transcript, the silence
scan, the scene analysis), reads no media, and never fails for a missing optional signal: that column is null and
`signals` / `notices` say how to make it.

A page holds at most `limit` chunks (default `DEFAULT_LIMIT` = 60, at most `MAX_LIMIT` = 200) and about `PAGE_BYTES`
of compact JSON (always at least one chunk), so a 2 hour recording at 60 s is two pages; a `chunk_seconds` of 120
makes it one. `next_cursor` is null on the last page; otherwise pass it back with the same arguments. Chunks lie on
a fixed grid (chunk k covers `[k * chunk_seconds, (k + 1) * chunk_seconds)`, the last one cut at the duration) and
are numbered from 0 in the whole recording; `start` / `end` keep the chunks that overlap that span. A word belongs to
the chunk its start falls in, so the `words` of all chunks add up to `total_words`. A cursor is tied to the chunk
size and to the transcript (`TranscriptQueryError` if either changed).

Per chunk: `index`, `start`, `end`, `words`, `words_per_minute`, `silence_share` (0..1 of the chunk inside a scanned
silence, null without a silence scan), `activity` (mean screen activity 0..1, null without scene analysis), `text`
(the first `text_chars` characters of the words, default 160, 0 to `MAX_TEXT_CHARS`, cut at a word) and `key_terms`
(up to `KEY_TERMS` words of `KEY_TERM_MIN_LENGTH` letters or more that are not stopwords, most frequent first).

The same JSON comes from the HTTP route, the CLI and the MCP tool.
"""

from __future__ import annotations

import json
import math
from bisect import bisect_left, bisect_right
from collections import Counter
from typing import Any

from split_video import assets
from split_video.media_report import KEYWORD_MIN_LENGTH, STOPWORDS
from split_video.media_store import MediaStore
from split_video.time_index import TimeIndex
from split_video.transcript_search import (
    TranscriptQueryError,
    _bounded,
    _decode,
    _encode,
    _finite,
    _index,
    _span,
    _stop,
    _tokens,
)

DEFAULT_CHUNK_SECONDS = 60.0
MIN_CHUNK_SECONDS = 10.0
MAX_CHUNK_SECONDS = 3600.0
DEFAULT_LIMIT = 60
MAX_LIMIT = 200
PAGE_BYTES = 28_000  # compact JSON bytes of one page's chunks (docs/tool-response-caps.md)
DEFAULT_TEXT_CHARS = 160
MAX_TEXT_CHARS = 500
KEY_TERMS = 5
KEY_TERM_MIN_LENGTH = KEYWORD_MIN_LENGTH
_EPS = 1e-9


def _weight(chunk: dict[str, Any]) -> int:
    """Bytes of the chunk as compact JSON (what the page budget counts)."""
    return len(json.dumps(chunk, separators=(",", ":")).encode())


def _chunk_seconds(value: float | None) -> float:
    if value is None:
        return DEFAULT_CHUNK_SECONDS
    _finite("chunk_seconds", value)
    if isinstance(value, bool) or not MIN_CHUNK_SECONDS <= value <= MAX_CHUNK_SECONDS:
        raise TranscriptQueryError(f"chunk_seconds must be from {MIN_CHUNK_SECONDS:g} to {MAX_CHUNK_SECONDS:g}")
    return float(value)


def transcript_digest(
    media: MediaStore,
    asset_id: str,
    start: float | None = None,
    end: float | None = None,
    *,
    chunk_seconds: float | None = None,
    limit: int | None = None,
    cursor: str | None = None,
    text_chars: int | None = None,
) -> dict[str, Any]:
    """One page of the asset's transcript digest. See the module docstring.

    Returns `{asset, duration, chunk_seconds, range: {start, end}, total_chunks, total_words, signals: {silence,
    activity}, count, chunks, next_cursor, notices}`; `total_chunks` counts the chunks in the range."""
    size = _chunk_seconds(chunk_seconds)
    lo, hi = _span(start, end)
    page_limit = _bounded("limit", limit, DEFAULT_LIMIT, 1, MAX_LIMIT)
    chars = _bounded("text_chars", text_chars, DEFAULT_TEXT_CHARS, 0, MAX_TEXT_CHARS)
    prepared = _index(media, asset_id)  # TranscriptNotFoundError / AssetNotFoundError
    document = prepared.document
    duration = float(document["duration"])
    count = max(1, math.ceil(duration / size - _EPS))
    first = min(count, int(lo // size))
    last = count if math.isinf(hi) else min(count, max(first, math.ceil(hi / size - _EPS)))
    kind = f"digest:{size:g}"
    at = max(first, _decode(cursor, kind, count)) if cursor else first

    signals = TimeIndex.load(media, assets.get_asset(media, asset_id).id)
    silences = signals.silences
    s_starts = [a for a, _ in silences] if silences is not None else []
    s_ends = [b for _, b in silences] if silences is not None else []
    activity = signals.activity
    word_starts = prepared.word_starts

    chunks: list[dict[str, Any]] = []
    used = 0
    index = at
    while index < last and len(chunks) < page_limit:
        a, b = index * size, min(duration, (index + 1) * size)
        w_from = bisect_left(word_starts, a)
        w_to = len(word_starts) if index == count - 1 else bisect_left(word_starts, b)
        words = prepared.words[w_from:w_to]
        texts = [t for w in words if (t := w["word"].strip())]
        shown: list[str] = []
        length = 0
        for word in texts:
            if length + len(word) + (1 if shown else 0) > chars:
                break
            length += len(word) + (1 if shown else 0)
            shown.append(word)
        counts: Counter[str] = Counter()
        for word in texts:
            for token in _tokens(word, False):
                if len(token) >= KEY_TERM_MIN_LENGTH and token.isalpha() and token not in STOPWORDS:
                    counts[token] += 1
        top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:KEY_TERMS]
        span = max(b - a, _EPS)
        silence_share = None
        if silences is not None:
            i = bisect_right(s_ends, a)
            covered = 0.0
            while i < len(s_starts) and s_starts[i] < b:
                covered += max(0.0, min(s_ends[i], b) - max(s_starts[i], a))
                i += 1
            silence_share = round(min(1.0, covered / span), 2)
        mean = None
        if activity is not None:
            step, values = activity
            window = values[max(0, int(a // step)) : min(len(values), math.ceil(b / step - _EPS))]
            mean = round(sum(window) / len(window), 2) if window else None
        chunk = {
            "index": index,
            "start": round(a, 3),
            "end": round(b, 3),
            "words": len(words),
            "words_per_minute": round(len(words) / span * 60),
            "silence_share": silence_share,
            "activity": mean,
            "text": " ".join(shown),
            "key_terms": [t for t, _ in top],
        }
        weight = _weight(chunk)
        if chunks and used + weight > PAGE_BYTES:
            break
        used += weight
        chunks.append(chunk)
        index += 1

    notices = []
    if silences is None:
        notices.append("silence_share is null: no silence scan is stored (media_report with prepare makes one)")
    if activity is None:
        notices.append("activity is null: no scene analysis is stored (analyze_scenes makes one)")
    more = index < last
    if more:
        notices.append(
            f"chunks {at + 1}-{index} of {count}: call again with cursor=next_cursor to read on, then drill into "
            "a chunk with transcript_range(start, end)"
        )
    return {
        "asset": document["asset"],
        "duration": duration,
        "chunk_seconds": size,
        "range": {"start": lo, "end": _stop(hi)},
        "total_chunks": max(0, last - first),
        "total_words": len(prepared.words),
        "signals": {"silence": silences is not None, "activity": activity is not None},
        "count": len(chunks),
        "chunks": chunks,
        "next_cursor": _encode(kind, index, count) if more else None,
        "notices": notices,
    }
