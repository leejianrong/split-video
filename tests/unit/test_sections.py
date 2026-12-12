"""Sections (SPL-178): minutes-long parts of a recording, on a talk with hand-marked topic changes (tests/fake_sections.py).
Everything here reads documents only."""

import itertools

import fake_sections as fs
import pytest
from fake_signals import make_store

from split_video import sections


def _build(**kwargs):
    media = make_store("memory", None, duration=fs.DURATION, path="talk.mp4")
    return media, fs.talk(media, **kwargs)


@pytest.fixture(scope="module")
def full():
    return _build()


def _starts(found):
    return [s["start"] for s in found["sections"]][1:]


def test_boundaries_match_the_hand_marked_topic_changes(full):
    media, asset = full
    found = sections.find_sections(media, asset.id)
    starts = _starts(found)
    assert len(starts) == len(fs.BOUNDARIES), starts
    for got, want in zip(starts, fs.BOUNDARIES, strict=True):
        assert abs(got - want) <= fs.TOLERANCE, (got, want)
    assert found["signals"]["used"] == ["speech", "ocr", "scenes"] and found["notes"] == []


def test_sections_cover_the_recording_without_overlap_and_within_the_limits(full):
    media, asset = full
    found = sections.find_sections(media, asset.id)
    spans = found["sections"]
    assert spans[0]["start"] == 0 and spans[-1]["end"] == pytest.approx(fs.DURATION)
    for a, b in itertools.pairwise(spans):
        assert a["end"] == b["start"]
    assert [s["index"] for s in spans] == list(range(1, len(spans) + 1))
    assert all(120 <= s["duration"] <= 600 for s in spans)
    assert sorted(s["rank"] for s in spans) == list(range(1, len(spans) + 1))


def test_a_dead_stretch_is_a_hard_boundary_and_its_section_says_so(full):
    media, asset = full
    spans = sections.find_sections(media, asset.id)["sections"]
    dead = [s for s in spans if s["signals"]["dead_share"] > 0.9]
    assert len(dead) == 1 and abs(dead[0]["start"] - 720) <= 5 and abs(dead[0]["end"] - 840) <= 5
    assert dead[0]["score"] < min(s["score"] for s in spans if s is not dead[0])
    assert "after a stretch of activity" in dead[0]["starts_because"]


def test_each_section_names_its_topic_and_lists_the_signals(full):
    media, asset = full
    spans = sections.find_sections(media, asset.id)["sections"]
    assert {"schema", "database", "query"} & set(spans[0]["key_terms"])
    assert {"container", "kubernetes", "pipeline", "deploy"} & set(spans[3]["key_terms"])
    assert "postgres" in spans[0]["screen_terms"] or "schema" in spans[0]["screen_terms"]
    assert spans[0]["title_hint"] and spans[0]["opening"]
    sig = spans[0]["signals"]
    assert set(sig) == {
        "words",
        "words_per_minute",
        "activity_mean",
        "activity_max",
        "silence_share",
        "dead_share",
        "scene_cuts",
    }
    assert sig["words_per_minute"] > 60 and sig["scene_cuts"] >= 1
    assert spans[0]["starts_because"] == ["start"]
    assert set(spans[0]["score_parts"]) == {"speech", "screen", "novelty", "dead"}


def test_every_section_is_a_start_and_end_a_condensed_plan_can_keep(full):
    media, asset = full
    for s in sections.find_sections(media, asset.id)["sections"]:
        assert {"start", "end"} <= set(s) and s["end"] > s["start"]


@pytest.mark.parametrize("skip", [("ocr", "scenes"), ("speech",), ("speech", "scenes")])
def test_a_missing_signal_is_skipped_with_a_note(skip):
    media, asset = _build(skip=skip)
    found = sections.find_sections(media, asset.id, dead_stretches=False)
    assert len(found["notes"]) == len(skip)
    assert found["sections"][0]["start"] == 0 and found["sections"][-1]["end"] == pytest.approx(fs.DURATION)
    if "speech" in skip:
        assert found["sections"][0]["signals"]["words"] is None and found["sections"][0]["key_terms"] == []


def test_speech_alone_still_finds_the_topic_changes():
    media, asset = _build(skip=("ocr", "scenes"))
    starts = _starts(sections.find_sections(media, asset.id, dead_stretches=False))
    assert any(abs(s - 330) <= fs.TOLERANCE for s in starts) and any(abs(s - 1200) <= fs.TOLERANCE for s in starts)


def test_nothing_stored_is_an_error_that_names_the_commands():
    media, asset = _build(skip=("speech", "ocr", "scenes"))
    with pytest.raises(sections.NoSignalsError, match="transcribe"):
        sections.find_sections(media, asset.id)


def test_a_long_section_is_split_to_stay_under_max_seconds(full):
    media, asset = full
    found = sections.find_sections(media, asset.id, max_seconds=240, min_seconds=60, dead_stretches=False)
    assert all(s["duration"] <= 240 + 1e-6 for s in found["sections"])
    assert len(found["sections"]) > 5


def test_a_higher_min_strength_takes_fewer_boundaries(full):
    media, asset = full
    loose = sections.find_sections(media, asset.id, min_strength=0.0, dead_stretches=False)
    strict = sections.find_sections(media, asset.id, min_strength=0.9, dead_stretches=False)
    assert len(strict["sections"]) <= len(loose["sections"])


def test_the_same_signals_give_the_same_answer(full):
    media, asset = full
    assert sections.dumps(sections.find_sections(media, asset.id)) == sections.dumps(
        sections.find_sections(media, asset.id)
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"min_seconds": 5},
        {"min_seconds": 100, "max_seconds": 150},
        {"context_seconds": 10},
        {"min_strength": 2},
        {"min_seconds": "x"},
        {"dead_preset": "nope"},
    ],
)
def test_bad_arguments_say_what_is_allowed(full, kwargs):
    media, asset = full
    with pytest.raises(sections.SectionError):
        sections.find_sections(media, asset.id, **kwargs)


def test_target_seconds_sets_how_fine_the_sections_are(full):
    media, asset = full
    coarse = sections.find_sections(media, asset.id, target_seconds=720, dead_stretches=False)
    fine = sections.find_sections(media, asset.id, target_seconds=120, min_seconds=60, dead_stretches=False)
    assert len(coarse["sections"]) < len(fine["sections"])
    assert coarse["params"]["target_seconds"] == 720


def test_a_target_below_the_minimum_is_refused(full):
    media, asset = full
    with pytest.raises(sections.SectionError, match="target_seconds"):
        sections.find_sections(media, asset.id, target_seconds=60)
