"""Not-the-speaker spans (SPL-152): the sidecar document, and that filler detection and highlight speech-rate scoring
skip the tagged ranges."""

import fake_highlights as fh
import pytest
from fake_signals import make_store
from fake_transcript import document_from_words

from split_video import highlights, not_speaker, speech_cleanup, transcribe
from split_video.errors import RevisionConflictError
from split_video.time_index import TimeIndex


@pytest.fixture
def world():
    media = make_store("memory", None, duration=3600.0, path="mixed.mp4")
    asset = fh.mixed(media, "mixed.mp4", duration=3600.0)
    return media, asset


def test_empty_until_set_then_revisioned_and_sorted_and_merged(world):
    media, asset = world
    empty = not_speaker.load(media, asset.id)
    assert empty == {"version": 1, "revision": 0, "asset": asset.id, "spans": []}
    doc = not_speaker.set_spans(
        media,
        asset.id,
        [{"start": 50, "end": 60}, {"start": 10, "end": 20, "label": "AI voice"}, {"start": 15, "end": 30}],
    )
    assert doc["revision"] == 1
    assert doc["spans"] == [
        {"start": 10.0, "end": 30.0, "label": "AI voice"},
        {"start": 50.0, "end": 60.0, "label": ""},
    ]
    assert not_speaker.load(media, asset.id) == doc  # persisted through the store's sidecar
    assert not_speaker.spans(media, asset.id) == [(10.0, 30.0), (50.0, 60.0)]
    assert not_speaker.set_spans(media, asset.id, [], base_revision=1)["spans"] == []  # a replace, [] clears


def test_a_stale_revision_is_refused_and_nothing_is_written(world):
    media, asset = world
    not_speaker.set_spans(media, asset.id, [{"start": 1, "end": 2}])
    with pytest.raises(RevisionConflictError):
        not_speaker.set_spans(media, asset.id, [{"start": 5, "end": 6}], base_revision=0)
    assert not_speaker.spans(media, asset.id) == [(1.0, 2.0)]


@pytest.mark.parametrize(
    "bad",
    [
        "x",
        [{"start": 5, "end": 5}],
        [{"start": -1, "end": 5}],
        [{"start": 1, "end": 99999}],
        [{"start": "a", "end": 3}],
        [{"start": 1}],
        [{"start": 1, "end": 2, "who": "me"}],
        [{"start": 1, "end": 2, "label": "x" * 101}],
        [{"start": 1, "end": 2}] * 501,
    ],
)
def test_bad_spans_are_refused(world, bad):
    media, asset = world
    with pytest.raises(not_speaker.NotSpeakerError):
        not_speaker.set_spans(media, asset.id, bad)
    assert not_speaker.load(media, asset.id)["revision"] == 0


def test_cleanup_candidates_skip_tagged_ranges(world):
    media, asset = world
    words = [
        (5.0, 5.4, "yes"),
        (5.5, 5.9, "um"),
        (6.0, 6.4, "fine"),
        (20.0, 20.4, "well"),
        (20.5, 20.9, "um"),
        (21.0, 21.4, "ok"),
    ]
    transcribe.save(media, asset, document_from_words(asset.id, words))
    before = speech_cleanup.find_candidates(media, asset.id)
    assert [c["start"] for c in before["candidates"] if c["text"] == "um"] == [5.5, 20.5]
    not_speaker.set_spans(media, asset.id, [{"start": 19, "end": 25, "label": "playback"}])
    after = speech_cleanup.find_candidates(media, asset.id)
    assert [c["start"] for c in after["candidates"] if c["text"] == "um"] == [5.5]
    assert any("not-speaker" in n for n in after["notes"])
    assert not any("not-speaker" in n for n in before["notes"])


def test_highlight_speech_signal_skips_tagged_ranges(world):
    media, asset = world
    plain = highlights.suggest_from_index(TimeIndex.load(media, asset.id), preset="stream", count=3)
    burst = next(c for c in plain["candidates"] if c["start"] <= 2020 <= c["end"])
    assert burst["score_parts"]["speech"] > 0
    not_speaker.set_spans(media, asset.id, [{"start": 1990, "end": 2050, "label": "AI voice"}])
    index = TimeIndex.load(media, asset.id)
    assert index.not_speaker_spans == [(1990.0, 2050.0)]
    assert all(not 1990 <= (w[0] + w[1]) / 2 <= 2050 for w in index.speaker_words) and len(index.speaker_words) < len(
        index.timed_words
    )
    tagged = highlights.suggest_from_index(index, preset="stream", count=3)
    assert any("not-speaker" in n for n in tagged["notes"])
    same = [c for c in tagged["candidates"] if c["start"] <= 2020 <= c["end"]]
    assert not same or same[0]["score_parts"].get("speech", 0) < burst["score_parts"]["speech"]
