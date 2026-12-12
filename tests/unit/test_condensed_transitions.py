"""The transition at each join of a condensed plan (SPL-151): a default for every jump cut, per-join overrides, the
shorter output a crossfade makes, and what the edit plan carries."""

import fake_waits as fw
import pytest
from fake_signals import make_store

from split_video import condensed_plan, edit_plan
from split_video.store import InMemoryProjectStore

KEEP = [{"start": 10, "end": 30}, {"start": 100, "end": 120}, {"start": 200, "end": 230}, {"start": 300, "end": 310}]


@pytest.fixture(scope="module")
def waits():
    media = make_store("memory", None, duration=fw.DURATION, path="waits.mp4")
    return media, fw.waits(media, "waits.mp4")


def condense(waits, keep=KEEP, **kwargs):
    media, asset = waits
    store = kwargs.pop("store", None) or InMemoryProjectStore()
    kwargs.setdefault("dead_stretches", [])
    return condensed_plan.build_condensed_plan(media, store, asset.id, keep, 80.0, "reel", **kwargs), store


def test_by_default_every_join_is_a_cut_and_the_report_says_so(waits):
    out, _ = condense(waits)
    assert [(s["transition"], s["transition_duration"]) for s in out["spans"]] == [("cut", 0.0)] * 4
    assert all("transition" not in c for c in out["plan"]["tracks"][0]["clips"])
    assert out["totals"]["output"] == out["totals"]["kept"] == 80


def test_a_default_crossfade_joins_every_span_and_shortens_the_output(waits):
    out, _ = condense(waits, transition="crossfade", transition_duration=1.0)
    assert [(s["transition"], s["transition_duration"]) for s in out["spans"]] == [("cut", 0.0)] + [
        ("crossfade", 1.0)
    ] * 3
    assert [(s["output_start"], s["output_end"]) for s in out["spans"]] == [(0, 20), (19, 39), (38, 68), (67, 77)]
    assert out["totals"]["kept"] == 80 and out["totals"]["output"] == 77
    assert out["target"]["difference"] == -3
    clips = out["plan"]["tracks"][0]["clips"]
    assert [c.get("transition") for c in clips] == [None, "crossfade", "crossfade", "crossfade"]
    assert out["plan_check"]["duration"] == 77  # the edit plan agrees on the length


def test_a_join_override_beats_the_default_either_way(waits):
    out, _ = condense(
        waits,
        transition="crossfade",
        transition_duration=1.0,
        joins=[{"at": 2, "transition": "cut"}, {"at": 3, "transition": "crossfade", "duration": 2.0}],
    )
    assert [(s["transition"], s["transition_duration"]) for s in out["spans"]] == [
        ("cut", 0.0),
        ("crossfade", 1.0),
        ("cut", 0.0),
        ("crossfade", 2.0),
    ]
    assert out["totals"]["output"] == 80 - 3
    only_one, _ = condense(waits, joins=[{"at": 1, "transition": "crossfade"}])  # the default length is 0.5 s
    assert [s["transition_duration"] for s in only_one["spans"]] == [0.0, 0.5, 0.0, 0.0]
    assert only_one["totals"]["output"] == 79.5


def test_a_crossfade_is_shortened_to_fit_the_spans_around_it_with_a_warning(waits):
    out, _ = condense(
        waits, [{"start": 10, "end": 20}, {"start": 100, "end": 102}], transition="crossfade", transition_duration=5.0
    )
    assert out["spans"][1]["transition_duration"] == 1.0  # half of the 2 s span
    assert "condensed.transition_shortened" in [w["code"] for w in out["warnings"]]
    assert edit_plan.validate_plan(waits[0], out["plan"]).ok


def test_the_fades_into_a_short_span_leave_it_room_for_the_next_one(waits):
    keep = [{"start": 10, "end": 20}, {"start": 100, "end": 102}, {"start": 200, "end": 210}]
    out, _ = condense(waits, keep, transition="crossfade", transition_duration=5.0)
    assert [s["transition_duration"] for s in out["spans"]] == [0.0, 1.0, 0.5]  # 1 s in, so only (2 - 1) / 2 is left
    assert edit_plan.validate_plan(waits[0], out["plan"]).ok


def test_dead_stretch_cuts_are_joins_like_any_other(waits):
    out, _ = condense(
        waits, [{"start": 50, "end": 250}], dead_stretches=[{"start": 100, "end": 190}], transition="crossfade"
    )
    assert [s["transition"] for s in out["spans"]] == ["cut", "crossfade"]


def test_applied_the_timeline_holds_the_crossfades(waits):
    media, asset = waits
    out, store = condense(
        waits, transition="crossfade", transition_duration=1.0, joins=[{"at": 3, "transition": "cut"}]
    )
    applied, _ = condense(waits, store=store, transition="crossfade", transition_duration=1.0, apply=True)
    clips = store.load_timeline("reel").tracks[0].clips
    assert [(c.transition, c.transition_duration) for c in clips] == [
        ("cut", 0.0), ("crossfade", 1.0), ("crossfade", 1.0), ("crossfade", 1.0),
    ]  # fmt: skip
    assert applied["applied"]["duration"] == 77 and out["totals"]["output"] == 78


@pytest.mark.parametrize(
    "kwargs",
    [
        {"transition": "wipe"},
        {"transition": "crossfade", "transition_duration": 0},
        {"transition": "crossfade", "transition_duration": 11},
        {"joins": [{"at": 0, "transition": "cut"}]},
        {"joins": [{"at": 4, "transition": "cut"}]},  # there are 4 spans: joins 1 to 3
        {"joins": [{"at": 1, "transition": "dip"}]},
        {"joins": [{"at": 1, "transition": "cut"}, {"at": 1, "transition": "crossfade"}]},
        {"joins": [{"at": 1, "transition": "cut", "colour": "red"}]},
        {"joins": [{"transition": "cut"}]},
        {"joins": ["cut"]},
    ],
)
def test_bad_transition_arguments_are_one_clear_error(waits, kwargs):
    with pytest.raises(condensed_plan.CondensedPlanError):
        condense(waits, **kwargs)
