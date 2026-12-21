"""Self-contained clips (SPL-158) on a punctuated 10 minute talk with known sentences (tests/fake_clips.py), on both
media stores. Everything here reads documents only."""

import itertools

import fake_clips as fc
import pytest
from fake_signals import make_store

from split_video import assets, clips


@pytest.fixture(params=["memory", "local"])
def planted(request, tmp_path):
    media = make_store(request.param, tmp_path, duration=fc.DURATION, path="talk.mp4")
    asset, spoken = fc.talk(media)
    return media, asset, spoken


def _words():
    return [w for *_, ws in fc.sentences() for w in ws]


def test_edges_are_sentence_boundaries_and_never_inside_a_word(planted):
    media, asset, spoken = planted
    found = clips.find_clips(media, asset.id)
    assert found["clips"], found["notes"]
    words = _words()
    for c in found["clips"]:
        opening = [a for a, _, _ in spoken if 0 <= a - c["start"] <= clips.LEAD_PAD + 1e-6]
        closing = [b for _, b, _ in spoken if 0 <= c["end"] - b <= clips.TAIL_PAD + 1e-6]
        assert opening, c  # starts at most 0.15 s before a sentence's first word
        assert closing, c  # ends at most 0.3 s after a sentence's last word
        for s, e, _ in words:
            assert not (s < c["start"] < e) and not (s < c["end"] < e), (c, s, e)


def test_duration_is_within_the_limit_and_clips_do_not_overlap(planted):
    media, asset, _ = planted
    found = clips.find_clips(media, asset.id, count=20, min_seconds=20, max_seconds=45)
    spans = sorted((c["start"], c["end"]) for c in found["clips"])
    assert len(spans) > 5
    assert all(20 <= b - a <= 45 for a, b in spans)
    assert all(a2 >= b1 for (_, b1), (a2, _) in itertools.pairwise(spans))
    assert [c["rank"] for c in found["clips"]] == list(range(1, len(spans) + 1))
    scores = [c["score"] for c in found["clips"]]
    assert scores == sorted(scores, reverse=True)


def test_each_clip_has_hook_ending_excerpt_reason_and_title(planted):
    media, asset, _ = planted
    for c in clips.find_clips(media, asset.id)["clips"]:
        assert set(c) == {
            "rank", "start", "end", "duration", "score", "score_parts", "title", "hook", "ending", "excerpt",
            "reason", "sentences", "words",
        }  # fmt: skip
        assert 0 < len(c["excerpt"]) <= clips.EXCERPT_CHARS + 1 and c["reason"] and c["title"]
        assert c["hook"]["kind"] in ("question", "phrase", "short", "statement", "dependent")
        assert c["ending"]["kind"] in ("sentence", "question")
        assert c["duration"] == pytest.approx(c["end"] - c["start"], abs=1e-3)
        assert abs(sum(c["score_parts"].values()) - c["score"]) < 0.01


def test_a_clip_never_opens_with_a_connective_when_it_can_open_elsewhere(planted):
    media, asset, _ = planted
    found = clips.find_clips(media, asset.id, count=20)
    assert all(c["hook"]["kind"] != "dependent" for c in found["clips"])
    assert not any(c["hook"]["text"].startswith("And ") for c in found["clips"])


def test_a_question_or_a_hook_phrase_opens_the_best_clips(planted):
    media, asset, _ = planted
    top = clips.find_clips(media, asset.id)["clips"][:3]
    assert {c["hook"]["kind"] for c in top} <= {"question", "phrase"}


def test_the_same_signals_give_the_same_answer(planted):
    media, asset, _ = planted
    assert clips.find_clips(media, asset.id) == clips.find_clips(media, asset.id)


def test_start_and_end_limit_the_span(planted):
    media, asset, _ = planted
    found = clips.find_clips(media, asset.id, start=100, end=250)
    assert found["clips"] and all(100 <= c["start"] and c["end"] <= 250 for c in found["clips"])


def test_a_transcript_without_punctuation_is_cut_at_pauses():
    media = make_store("memory", None, duration=fc.DURATION, path="talk.mp4")
    asset, _ = fc.talk(media, punctuated=False)
    found = clips.find_clips(media, asset.id)
    assert found["params"]["punctuated"] is False and any("punctuation" in n for n in found["notes"])
    assert found["clips"]
    words = _words()
    for c in found["clips"]:
        assert not any(s < c["start"] < e or s < c["end"] < e for s, e, _ in words)
        assert c["ending"]["kind"] == "pause"


def test_errors_name_the_fix():
    media = make_store("memory", None, duration=fc.DURATION, path="talk.mp4")
    asset = assets.register_path(media, "talk.mp4")
    with pytest.raises(clips.NoSignalsError, match="transcribe"):
        clips.find_clips(media, asset.id)
    asset, _ = fc.talk(media)
    for bad in (
        {"count": 0},
        {"count": True},
        {"min_seconds": 0},
        {"max_seconds": 5},
        {"target_seconds": 5},
        {"start": 500, "end": 100},
        {"end": 9999},
    ):
        with pytest.raises(clips.ClipsError):
            clips.find_clips(media, asset.id, **bad)


def test_a_limit_nothing_fits_says_so(planted):
    media, asset, _ = planted
    found = clips.find_clips(media, asset.id, min_seconds=1, max_seconds=2)
    assert found["clips"] == [] and found["notes"]


# --- engagement signals (SPL-192) ---------------------------------------------------------------


def _store_classes(media, asset, laugh: tuple[float, float]):
    import math

    from split_video.editor import classify
    from split_video.editor.cache import ClassificationCache

    buckets = list(classify.BUCKET_LABELS)
    frames = []
    for i in range(math.ceil(fc.DURATION * classify.SAMPLE_RATE / classify.HOP_SAMPLES)):
        t = i * classify.HOP_SAMPLES / classify.SAMPLE_RATE
        winner = "laughter" if laugh[0] <= t < laugh[1] else "speech"
        frames.append({b: (0.9 if b == winner else 0.05) for b in buckets})
    regions = classify.rethreshold(frames, dict(classify.DEFAULT_THRESHOLDS), fc.DURATION)
    ClassificationCache(media, asset.path).store_result(frames, fc.DURATION, regions)


def _store_loudness(media, asset, loud: tuple[int, int]):
    db = [-12.0 if loud[0] <= k < loud[1] else -30.0 for k in range(int(fc.DURATION))]
    media.save_cache(
        asset.path, "waveform", {"buckets": [[-0.1, 0.1]] * 10, "loudness": {"window_seconds": 1.0, "db": db}}
    )


def test_missing_analyses_are_named_in_notes_and_never_fail(planted):
    media, asset, _ = planted
    found = clips.find_clips(media, asset.id)
    assert found["clips"]
    text = " ".join(found["notes"])
    assert "no loudness curve" in text and "no audio classification" in text and "analyze" in text
    assert found["signals"]["used"] == ["speech"]
    assert not {"energy", "reaction"} & {k for c in found["clips"] for k in c["score_parts"]}


def test_laughter_and_loud_delivery_raise_the_clip_and_the_reason_says_so(planted):
    media, asset, _ = planted
    before = clips.find_clips(media, asset.id, count=50)
    target = before["clips"][len(before["clips"]) // 2]
    mid = (target["start"] + target["end"]) / 2
    _store_classes(media, asset, (mid - 6, mid + 6))
    _store_loudness(media, asset, (int(target["start"]), int(target["end"])))
    after = clips.find_clips(media, asset.id, count=50)
    assert {"audio", "loudness"} <= set(after["signals"]["used"])
    assert not any("no loudness" in n or "no audio classification" in n for n in after["notes"])
    hit = next(c for c in after["clips"] if c["start"] <= mid - 6 and mid + 6 <= c["end"])
    assert hit["score_parts"]["reaction"] > 0 and hit["score_parts"]["energy"] > 0
    assert "laughter or applause" in hit["reason"] and "loud delivery" in hit["reason"]
    other = next(c for c in after["clips"] if c["end"] < target["start"] - 40 or c["start"] > target["end"] + 40)
    assert other["score_parts"]["reaction"] == 0
    assert abs(sum(hit["score_parts"].values()) - hit["score"]) < 0.01
    assert set(hit) == set(before["clips"][0])  # same shape: only score_parts and reason change
