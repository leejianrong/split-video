"""Condensed plans (SPL-150): keep spans, dead stretches and a target become an edit plan with a dry-run report."""

import fake_waits as fw
import pytest
from fake_signals import make_store

from split_video import assets, condensed_plan, edit_plan
from split_video.error_catalogue import describe
from split_video.store import InMemoryProjectStore


@pytest.fixture(scope="module")
def waits():
    media = make_store("memory", None, duration=fw.DURATION, path="waits.mp4")
    return media, fw.waits(media, "waits.mp4")


def condense(waits, keep, target=100.0, **kwargs):
    media, asset = waits
    store = kwargs.pop("store", None) or InMemoryProjectStore()
    kwargs.setdefault("dead_stretches", [])  # the lookup is tested on its own
    return condensed_plan.build_condensed_plan(media, store, asset.id, keep, target, "reel", **kwargs), store


def span(start, end):
    return {"start": start, "end": end}


def test_overlapping_and_adjacent_spans_merge_in_source_order(waits):
    out, _ = condense(waits, [span(50, 80), span(10, 30), span(30, 45), span(40, 60), span(200, 210)])
    assert [(s["source_start"], s["source_end"]) for s in out["spans"]] == [(10, 80), (200, 210)]
    assert sorted(out["spans"][0]["from"]) == [0, 1, 2, 3] and out["spans"][1]["from"] == [4]
    assert [(s["output_start"], s["output_end"]) for s in out["spans"]] == [(0, 70), (70, 80)]
    assert out["totals"]["kept"] == out["totals"]["output"] == 80 and out["totals"]["sped_up"] == 0
    assert out["totals"]["cut"] == fw.DURATION - 80


def test_the_plan_is_an_edit_plan_apply_plan_accepts(waits):
    out, _ = condense(waits, [span(10, 20), span(30, 45)])
    plan = out["plan"]
    assert plan["schema_version"] == 1 and plan["project"] == "reel" and plan["mode"] == "create"
    clips = plan["tracks"][0]["clips"]
    assert [(c["in"], c["out"]) for c in clips] == [(10, 20), (30, 45)]
    assert edit_plan.validate_plan(waits[0], plan).ok
    assert out["plan_check"]["duration"] == out["totals"]["output"] == 25


def test_spans_are_clipped_to_the_asset_and_outside_ones_dropped(waits):
    out, _ = condense(waits, [span(-5, 10), span(590, 700), span(900, 950)])
    assert [(s["source_start"], s["source_end"]) for s in out["spans"]] == [(0, 10), (590, 600)]
    assert [d["reason"] for d in out["dropped"]] == ["outside_asset"]
    codes = [w["code"] for w in out["warnings"]]
    assert codes.count("condensed.span_clipped") == 2 and "condensed.span_dropped" in codes


def test_dead_stretches_are_cut_out_of_the_middle_of_a_span(waits):
    out, _ = condense(waits, [span(50, 250)], dead_stretches=[span(100, 190), span(400, 450)])
    assert [(s["source_start"], s["source_end"]) for s in out["spans"]] == [(50, 100), (190, 250)]
    assert [(s["output_start"], s["output_end"]) for s in out["spans"]] == [(0, 50), (50, 110)]
    assert out["spans"][0]["from"] == out["spans"][1]["from"] == [0]
    assert out["totals"]["cut_dead"] == 90 and out["totals"]["output"] == 110
    assert out["dead_stretches"]["source"] == "given" and out["dead_stretches"]["cut_seconds"] == 90


def test_dead_mode_keep_leaves_them_in_and_reports_them(waits):
    out, _ = condense(waits, [span(50, 250)], dead_stretches=[span(100, 190)], dead_mode="keep")
    assert len(out["spans"]) == 1 and out["totals"]["output"] == 200 and out["totals"]["cut_dead"] == 0
    assert out["dead_stretches"]["left_in_seconds"] == 90 and out["dead_stretches"]["cut_seconds"] == 0


def test_default_dead_stretches_come_from_the_stored_signals(waits):
    out, _ = condense(waits, [span(0, 400)], dead_stretches=None)
    assert out["dead_stretches"]["source"] == "found" and len(out["dead_stretches"]["spans"]) == 2
    assert len(out["spans"]) == 3
    assert out["totals"]["cut_dead"] == pytest.approx(160, abs=8)
    left, _ = condense(waits, [span(0, 400)], dead_stretches=None, dead_mode="keep")
    assert len(left["spans"]) == 1 and left["dead_stretches"]["left_in_seconds"] == pytest.approx(160, abs=8)


def test_without_stored_signals_the_lookup_is_skipped_with_a_warning():
    media = make_store("memory", None, duration=600.0, path="bare.mp4")
    asset = assets.register_path(media, "bare.mp4")
    out = condensed_plan.build_condensed_plan(
        media, InMemoryProjectStore(), asset.id, [span(0, 100)], 100, "reel", dead_stretches=None
    )
    assert out["dead_stretches"]["source"] == "none" and out["totals"]["output"] == 100
    assert "condensed.dead_unavailable" in [w["code"] for w in out["warnings"]]


def test_spans_too_short_to_be_clips_are_dropped_and_reported(waits):
    out, _ = condense(waits, [span(10, 10.05), span(20, 30)])
    assert [(s["source_start"], s["source_end"]) for s in out["spans"]] == [(20, 30)]
    assert out["dropped"] == [
        {"from": [0], "start": 10, "end": 10.05, "duration": 0.05, "reason": "too_short"},
    ]
    assert any(w["code"] == "condensed.span_dropped" for w in out["warnings"])


def test_a_sliver_left_by_a_dead_cut_is_dropped(waits):
    out, _ = condense(waits, [span(99.95, 150), span(200, 210)], dead_stretches=[span(100, 190)])
    assert [(s["source_start"], s["source_end"]) for s in out["spans"]] == [(200, 210)]
    assert [(d["from"], d["reason"]) for d in out["dropped"]] == [([0], "too_short")]


def test_nothing_left_is_an_error_with_its_own_code(waits):
    with pytest.raises(condensed_plan.EmptyPlanError) as raised:
        condense(waits, [span(100, 190), span(1000, 1100)], dead_stretches=[span(100, 190)])
    info = describe(raised.value)
    assert info.code == "plan.empty" and "dead_mode" in info.fix
    with pytest.raises(condensed_plan.EmptyPlanError):
        condense(waits, [span(10, 10.05)])


def test_over_and_under_target_are_warnings_not_errors(waits):
    over, _ = condense(waits, [span(0, 130)], target=100)
    assert over["target"]["status"] == "over_target" and over["target"]["difference"] == 30
    assert "condensed.over_target" in [w["code"] for w in over["warnings"]]
    under, _ = condense(waits, [span(0, 60)], target=100)
    assert under["target"]["status"] == "under_target" and under["target"]["difference"] == -40
    assert "condensed.under_target" in [w["code"] for w in under["warnings"]]
    close, _ = condense(waits, [span(0, 103)], target=100)  # inside the default 5% tolerance
    assert close["target"]["status"] == "on_target" and close["warnings"] == []
    tight, _ = condense(waits, [span(0, 103)], target=100, tolerance_seconds=1)
    assert tight["target"]["status"] == "over_target"


def test_order_given_keeps_the_callers_order_and_does_not_merge(waits):
    out, _ = condense(waits, [span(300, 310), span(10, 20), span(15, 25)], order="given")
    assert [s["source_start"] for s in out["spans"]] == [300, 10, 15]
    assert [c["in"] for c in out["plan"]["tracks"][0]["clips"]] == [300, 10, 15]
    assert "condensed.overlap" in [w["code"] for w in out["warnings"]]


def test_a_dry_run_writes_nothing_and_apply_creates_the_timeline(waits):
    store = InMemoryProjectStore()
    dry, _ = condense(waits, [span(10, 20)], store=store)
    assert dry["dry_run"] is True and dry["applied"] is None and not store.timeline_exists("reel")
    done, _ = condense(waits, [span(10, 20)], store=store, apply=True)
    assert done["dry_run"] is False and done["applied"]["action"] == "created" and store.timeline_exists("reel")
    assert done["applied"]["duration"] == 10 and done["applied"]["plan_hash"] == dry["plan_check"]["plan_hash"]
    with pytest.raises(edit_plan.PlanInvalidError):  # the project exists now: a dry run says so too
        condense(waits, [span(10, 20)], store=store)
    replaced, _ = condense(waits, [span(10, 30)], store=store, mode="replace", replace_unconditionally=True, apply=True)
    assert replaced["applied"]["action"] == "replaced" and replaced["applied"]["duration"] == 20


@pytest.mark.parametrize(
    "keep, kwargs",
    [
        ([span(5, 5)], {}),
        ([span(9, 4)], {}),
        ([{"start": "a", "end": 3}], {}),
        (["x"], {}),
        ([], {}),
        ([span(1, 2)], {"target": 0}),
        ([span(1, 2)], {"order": "random"}),
        ([span(1, 2)], {"dead_mode": "speed"}),
        ([span(1, 2)], {"tolerance_seconds": -1}),
        ([span(1, 2)], {"dead_stretches": [span(3, 1)]}),
    ],
)
def test_bad_arguments_are_condensed_plan_errors(waits, keep, kwargs):
    with pytest.raises(condensed_plan.CondensedPlanError):
        condense(waits, keep, **kwargs)


def test_a_target_replaces_the_videos_own_timeline_in_one_undoable_edit(waits):
    from split_video import project
    from split_video.errors import RevisionConflictError

    media, asset = waits
    store = InMemoryProjectStore()
    target = project.video_ops_target(store, media, "waits.mp4")
    keep = [span(10, 20), span(30, 45)]
    dry = condensed_plan.build_condensed_plan(
        media, store, asset.id, keep, 25, None, dead_stretches=[], target=target, base_revision=0
    )
    assert dry["dry_run"] and dry["plan_check"]["action"] == "replaced" and dry["plan_check"]["clips"] == 2
    assert target.load().revision == 0  # a dry run writes nothing
    with pytest.raises(RevisionConflictError):
        condensed_plan.build_condensed_plan(
            media, store, asset.id, keep, 25, None, dead_stretches=[], target=target, base_revision=3
        )
    done = condensed_plan.build_condensed_plan(
        media, store, asset.id, keep, 25, None, dead_stretches=[], target=target, base_revision=0, apply=True
    )
    assert done["applied"]["revision"] == 1 and done["applied"]["project"] == "waits.mp4"
    clips = target.load().tracks[0].clips
    assert [(c.in_point, c.out_point) for c in clips] == [(10, 20), (30, 45)]
    store.step_history("split", "waits.mp4", "undo", 1)
    assert len(target.load().tracks[0].clips) == 1  # one apply is one undo step
