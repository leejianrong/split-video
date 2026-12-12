"""Dead stretches (SPL-149): spans with sparse speech and low screen activity, on a recording with hand-marked waits
(tests/fake_waits.py). Everything here reads documents only."""

import fake_waits as fw
import pytest
from fake_signals import make_store

from split_video import dead_stretches
from split_video.time_index import TimeIndex


def _build(**kwargs):
    media = make_store("memory", None, duration=fw.DURATION, path="waits.mp4")
    asset = fw.waits(media, **kwargs)
    return media, asset


def _near(span, mark, tol=fw.TOLERANCE):
    return abs(span["start"] - mark[0]) <= tol and abs(span["end"] - mark[1]) <= tol


@pytest.fixture(scope="module")
def full():
    return _build()


def test_spans_match_the_hand_marked_waits(full):
    media, asset = full
    found = dead_stretches.find_dead_stretches(media, asset.id)
    spans = found["spans"]
    assert len(spans) == len(fw.WAITS), spans
    for span, mark in zip(spans, fw.WAITS, strict=True):
        assert _near(span, mark), (span, mark)
    assert found["signals"]["used"] == ["speech", "scenes"] and found["notes"] == []
    assert found["total_seconds"] == pytest.approx(sum(s["duration"] for s in spans))


def test_each_span_carries_the_signals_it_was_judged_on(full):
    media, asset = full
    quiet, typing = dead_stretches.find_dead_stretches(media, asset.id)["spans"]
    assert quiet["signals"]["word_count"] == 0 and quiet["signals"]["words_per_minute"] == 0.0
    assert quiet["signals"]["activity_mean"] == pytest.approx(0.01, abs=0.005)
    assert quiet["signals"]["silence_share"] >= 0.95
    assert "no speech" in quiet["reason"] and "still screen" in quiet["reason"]
    assert typing["signals"]["word_count"] == 2 and 0 < typing["signals"]["words_per_minute"] <= 3.5
    assert typing["signals"]["activity_mean"] == pytest.approx(0.1, abs=0.01)
    assert "sparse speech" in typing["reason"]
    for span in (quiet, typing):
        assert set(span) == {"start", "end", "duration", "reason", "signals"}


def test_decoys_are_not_reported(full):
    media, asset = full
    for span in dead_stretches.find_dead_stretches(media, asset.id)["spans"]:
        assert span["end"] <= 340 and span["start"] >= 95  # nothing from 400 on: pause, scroll, talk over a still


def test_a_shorter_min_seconds_finds_the_short_pause(full):
    media, asset = full
    found = dead_stretches.find_dead_stretches(media, asset.id, min_seconds=15)
    assert any(_near(s, (400.0, 420.0)) for s in found["spans"])
    assert found["params"]["min_seconds"] == 15.0 and len(found["spans"]) == 3


def test_thresholds_matter(full):
    media, asset = full
    strict = dead_stretches.find_dead_stretches(media, asset.id, max_activity=0.05)
    assert [s for s in strict["spans"] if _near(s, fw.WAITS[1])] == []  # typing at 0.1 is activity
    no_words = dead_stretches.find_dead_stretches(media, asset.id, max_words_per_minute=0)
    assert len(no_words["spans"]) == 1 and _near(no_words["spans"][0], fw.WAITS[0])
    assert dead_stretches.find_dead_stretches(media, asset.id, min_seconds=200)["spans"] == []


def test_presets_set_the_defaults_and_arguments_win(full):
    media, asset = full
    for name, row in dead_stretches.PRESETS.items():
        params = dead_stretches.find_dead_stretches(media, asset.id, preset=name)["params"]
        assert {k: params[k] for k in row} == row
    params = dead_stretches.find_dead_stretches(media, asset.id, preset="lecture", min_seconds=10)["params"]
    assert params["min_seconds"] == 10.0 and params["max_activity"] == 0.1


def test_start_and_end_limit_the_search(full):
    media, asset = full
    found = dead_stretches.find_dead_stretches(media, asset.id, start=200, end=600)
    assert len(found["spans"]) == 1 and _near(found["spans"][0], fw.WAITS[1])
    assert found["params"]["start"] == 200.0


def test_without_a_transcript_only_the_screen_is_judged():
    media, asset = _build(skip=("speech",))
    found = dead_stretches.find_dead_stretches(media, asset.id)
    assert found["signals"]["used"] == ["scenes"]
    assert any("no transcript" in n for n in found["notes"])
    assert any(m["signal"] == "speech" for m in found["signals"]["missing"])
    # the talking-over-a-still-screen decoy is now indistinguishable from a wait
    assert any(_near(s, fw.WAITS[0]) for s in found["spans"]) and any(s["start"] >= 495 for s in found["spans"])
    assert all(s["signals"]["words_per_minute"] is None and s["signals"]["word_count"] is None for s in found["spans"])


def test_without_scene_data_only_speech_is_judged():
    media, asset = _build(skip=("scenes",))
    found = dead_stretches.find_dead_stretches(media, asset.id)
    assert found["signals"]["used"] == ["speech"]
    assert any("no scene data" in n for n in found["notes"])
    assert any(_near(s, fw.WAITS[0]) for s in found["spans"])
    assert all(s["signals"]["activity_mean"] is None for s in found["spans"])


def test_without_a_silence_scan_the_share_is_null():
    media, asset = _build(skip=("silence",))
    spans = dead_stretches.find_dead_stretches(media, asset.id)["spans"]
    assert spans and all(s["signals"]["silence_share"] is None for s in spans)


def test_no_signals_is_an_error_that_says_what_to_run():
    media, asset = _build(skip=("speech", "scenes"))
    with pytest.raises(dead_stretches.NoSignalsError, match="transcribe"):
        dead_stretches.find_dead_stretches(media, asset.id)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"preset": "nope"},
        {"min_seconds": 0},
        {"min_seconds": "soon"},
        {"max_words_per_minute": -1},
        {"max_activity": 1.5},
        {"start": -1},
        {"start": 10, "end": 10},
        {"end": 9999},
    ],
)
def test_bad_arguments(full, kwargs):
    media, asset = full
    with pytest.raises(dead_stretches.DeadStretchError):
        dead_stretches.find_dead_stretches(media, asset.id, **kwargs)


def test_find_from_index_equals_find(full):
    media, asset = full
    assert dead_stretches.find_from_index(TimeIndex.load(media, asset.id)) == dead_stretches.find_dead_stretches(
        media, asset.id
    )
