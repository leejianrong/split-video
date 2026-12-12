"""The bounded transcript digest (SPL-148): chunks with words, silence share and activity, paged and size-bounded."""

import itertools
import json

import pytest
from fake_signals import make_store, plant

from split_video import transcript_digest
from split_video.transcript_search import TranscriptNotFoundError, TranscriptQueryError

TWO_HOURS = 7200.0


@pytest.fixture(params=["memory", "local"])
def planted(request, tmp_path):
    store = make_store(request.param, tmp_path)
    return store, plant(store)  # 300 s: speech 98-102.5 s, silences 96-97.5 and 199-200, activity spikes at 20, 150


@pytest.fixture(scope="module")
def two_hours():
    store = make_store("memory", None, duration=TWO_HOURS)
    return store, plant(store, duration=TWO_HOURS, dense=True)


def test_each_chunk_carries_start_end_words_silence_and_activity(planted):
    media, asset = planted
    page = transcript_digest.transcript_digest(media, asset.id)
    assert page["chunk_seconds"] == 60.0 and page["total_chunks"] == page["count"] == 5
    assert page["next_cursor"] is None and page["notices"] == []
    assert page["signals"] == {"silence": True, "activity": True} and page["total_words"] == 10
    first, second = page["chunks"][0], page["chunks"][1]
    assert set(first) == {
        "index",
        "start",
        "end",
        "words",
        "words_per_minute",
        "silence_share",
        "activity",
        "text",
        "key_terms",
    }
    assert (first["start"], first["end"], first["words"], first["text"]) == (0.0, 60.0, 0, "")
    assert first["activity"] == 0.11 and first["silence_share"] == 0.0  # 0.9 once and 0.1 for the other 59 s
    assert (second["start"], second["end"], second["words"]) == (60.0, 120.0, 10)
    assert second["words_per_minute"] == 10 and second["silence_share"] == 0.03  # 1.5 s of 60 s
    assert second["text"].startswith("welcome everybody to the live stream")
    assert second["key_terms"] == ["everybody", "live", "start", "stream", "tonight"]  # stopwords left out
    assert page["chunks"][3]["silence_share"] == 0.02  # 199-200; the 0.3 s silence is too short to count
    assert sum(c["words"] for c in page["chunks"]) == page["total_words"]


def test_missing_signals_are_null_with_a_notice(tmp_path):
    media = make_store("memory", tmp_path)
    asset = plant(media, skip=("silence", "scenes"))
    page = transcript_digest.transcript_digest(media, asset.id)
    assert page["signals"] == {"silence": False, "activity": False}
    assert {c["silence_share"] for c in page["chunks"]} == {None} and {c["activity"] for c in page["chunks"]} == {None}
    assert len(page["notices"]) == 2 and "silence" in page["notices"][0] and "activity" in page["notices"][1]


def test_a_two_hour_recording_is_a_handful_of_bounded_pages_covering_every_word(two_hours):
    media, asset = two_hours
    pages, cursor = [], None
    while True:
        page = transcript_digest.transcript_digest(media, asset.id, cursor=cursor)
        assert len(json.dumps(page, indent=2).encode()) < 40_000
        pages.append(page)
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert 1 < len(pages) <= 4 and pages[0]["total_chunks"] == 120
    chunks = [c for p in pages for c in p["chunks"]]
    assert [c["index"] for c in chunks] == list(range(120))  # every chunk once, in order
    assert sum(c["words"] for c in chunks) == pages[0]["total_words"]
    assert chunks[-1]["end"] == TWO_HOURS and all(a["end"] == b["start"] for a, b in itertools.pairwise(chunks))
    assert any(c["silence_share"] for c in chunks) and any(c["activity"] for c in chunks)
    coarse = transcript_digest.transcript_digest(media, asset.id, chunk_seconds=120)
    assert coarse["next_cursor"] is None and coarse["count"] == 60


def test_the_byte_budget_cuts_a_page_before_the_limit(two_hours):
    media, asset = two_hours
    page = transcript_digest.transcript_digest(media, asset.id, limit=200, text_chars=500, chunk_seconds=30)
    assert 1 <= page["count"] < 200 and page["next_cursor"] and "cursor=next_cursor" in page["notices"][-1]
    assert len(json.dumps(page, separators=(",", ":")).encode()) < transcript_digest.PAGE_BYTES + 2_000
    rest = transcript_digest.transcript_digest(
        media, asset.id, limit=200, text_chars=500, chunk_seconds=30, cursor=page["next_cursor"]
    )
    assert rest["chunks"][0]["index"] == page["chunks"][-1]["index"] + 1


def test_range_and_text_chars(planted):
    media, asset = planted
    page = transcript_digest.transcript_digest(media, asset.id, 100, 120, text_chars=12)
    assert page["range"] == {"start": 100, "end": 120} and page["total_chunks"] == 1
    chunk = page["chunks"][0]
    assert chunk["index"] == 1 and chunk["text"] == "welcome"  # "welcome everybody" is 17 characters
    assert transcript_digest.transcript_digest(media, asset.id, 100, 120, text_chars=0)["chunks"][0]["text"] == ""
    far = transcript_digest.transcript_digest(media, asset.id, 5000, 6000)
    assert far["chunks"] == [] and far["total_chunks"] == 0 and far["next_cursor"] is None


def test_errors(planted):
    media, asset = planted
    for kwargs in (
        {"chunk_seconds": 5},
        {"chunk_seconds": 7200},
        {"chunk_seconds": float("nan")},
        {"limit": 0},
        {"limit": 201},
        {"text_chars": 501},
        {"text_chars": -1},
        {"cursor": "bogus"},
        {"start": 9, "end": 3},
        {"start": -1},
    ):
        with pytest.raises(TranscriptQueryError):
            transcript_digest.transcript_digest(media, asset.id, **kwargs)
    page = transcript_digest.transcript_digest(media, asset.id, limit=2)
    with pytest.raises(TranscriptQueryError, match="different kind"):  # a cursor belongs to its chunk size
        transcript_digest.transcript_digest(media, asset.id, chunk_seconds=30, cursor=page["next_cursor"])


def test_no_transcript_is_a_not_found_error(tmp_path):
    media = make_store("memory", tmp_path)
    asset = plant(media, skip=("speech",))
    with pytest.raises(TranscriptNotFoundError, match="transcribe"):
        transcript_digest.transcript_digest(media, asset.id)
