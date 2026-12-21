"""Edit by transcript (SPL-87): `cut_words` removes the video under deleted words, atomically, as one undo step."""

import pytest
from fake_transcript import document_from_words
from test_edit_plan import World

from split_video import assets, edit_ops, timeline_ops, timeline_service, transcribe, transcript_cut
from split_video.edit_ops import OpsInvalidError
from split_video.errors import RevisionConflictError

NAME = "talk"
# 20 words, one every second, each 0.8 s long: word i is [i, i + 0.8]. The gap between words is 0.2 s.
WORDS = [(float(i), i + 0.8, f"w{i}") for i in range(20)]


@pytest.fixture(params=["memory", "local"])
def world(request, tmp_path):
    w = World(request.param, tmp_path)
    a = w.ids["a"]
    transcribe.save(w.media, assets.get_asset(w.media, a), document_from_words(a, WORDS))
    timeline_service.create_project(w.store, NAME)
    timeline_service.add_clip(w.store, w.media, NAME, asset=a, in_point=0, out_point=20)
    return w


def doc(*ops):
    return {"schema_version": 1, "project": NAME, "ops": list(ops)}


def cut(w, op, **kw):
    return edit_ops.apply_ops(w.media, w.store, doc({"op": "cut_words", **op}), **kw)


def main(w):
    return w.store.load_timeline(NAME).tracks[0]


def clip_ranges(w):
    return [(c.in_point, c.out_point) for c in main(w).clips]


def refused(w, *ops):
    with pytest.raises(OpsInvalidError) as caught:
        edit_ops.apply_ops(w.media, w.store, doc(*ops))
    return caught.value.report


def test_cut_by_time_splits_the_clip_closes_the_gap_and_reports(world):
    result = cut(world, {"start_time": 4.0, "end_time": 5.9})
    detail = result["results"][0]["detail"]
    assert clip_ranges(world) == [(0.0, 3.97), (5.83, 20.0)]
    assert main(world).clips[1].start == pytest.approx(3.97)
    assert detail["removed_words"] == 2
    assert detail["cuts"][0]["text"] == "w4 w5"
    assert detail["cuts"][0]["snap"] == {"start": -0.03, "end": -0.07}
    assert detail["source_seconds"] == pytest.approx(1.86)
    assert detail["output_seconds_saved"] == pytest.approx(1.86)
    assert result["duration"] == pytest.approx(20 - 1.86)


def test_pad_never_reaches_into_a_word_that_stays(world):
    cut(world, {"start_time": 4.0, "end_time": 4.8, "pad": 0.25})  # words are 0.2 s apart: at most 0.1 each side
    assert clip_ranges(world) == [(0.0, 3.9), (4.9, 20.0)]


def test_zero_pad_cuts_exactly_on_the_word(world):
    cut(world, {"start_time": 4.0, "end_time": 4.8, "pad": 0})
    assert clip_ranges(world) == [(0.0, 4.0), (4.8, 20.0)]


def test_many_spans_in_one_op_by_time_and_by_word_index(world):
    spans = [{"start": 2.0, "end": 2.8}, {"first_word": 7, "last_word": 8}, {"start": 12.0, "end": 12.8}]
    result = cut(world, {"pad": 0, "spans": spans})
    assert clip_ranges(world) == [(0.0, 2.0), (2.8, 7.0), (8.8, 12.0), (12.8, 20.0)]
    detail = result["results"][0]["detail"]
    assert [c["text"] for c in detail["cuts"]] == ["w2", "w7 w8", "w12"]
    assert detail["output_seconds_saved"] == pytest.approx(0.8 + 1.8 + 0.8)
    assert len({c.id for c in main(world).clips}) == 4


def test_a_cut_at_the_edges_trims_and_a_whole_clip_goes(world):
    cut(world, {"pad": 0, "spans": [{"first_word": 0, "last_word": 1}, {"first_word": 19, "last_word": 19}]})
    assert clip_ranges(world) == [(1.8, 19.0), (19.8, 20.0)]
    cut(world, {"pad": 0.25, "start_time": 0, "end_time": 100})
    assert main(world).clips == ()


def test_dry_run_reports_and_writes_nothing(world):
    before = world.store.load_timeline(NAME)
    result = cut(world, {"start_time": 4, "end_time": 5}, dry_run=True)
    assert result["results"][0]["detail"]["output_seconds_saved"] > 0
    assert world.store.load_timeline(NAME) == before


def test_one_undo_step_restores_the_clips(world):
    before = main(world).clips
    cut(world, {"pad": 0, "spans": [{"start": 2, "end": 3}, {"start": 8, "end": 9}]})
    assert len(main(world).clips) == 3
    assert world.store.history_state("timeline", NAME).undo_label == "Cut words"
    world.store.step_history("timeline", NAME, "undo")
    assert main(world).clips == before


def test_stale_base_revision_is_a_conflict(world):
    with pytest.raises(RevisionConflictError):
        cut(world, {"start_time": 4, "end_time": 5}, base_revision=0)


def test_single_edit_twin_does_the_same(world):
    project, report = timeline_service.cut_words(world.store, world.media, NAME, [{"start": 4.0, "end": 5.0}], pad=0.0)
    assert [(c.in_point, c.out_point) for c in project.tracks[0].clips] == [(0.0, 4.0), (4.8, 20.0)]
    assert report["output_seconds_saved"] == pytest.approx(0.8)
    assert world.store.history_state("timeline", NAME).undo_label == "Cut words"


@pytest.mark.parametrize(
    ("op", "code", "path"),
    [
        ({"start_time": 30, "end_time": 40}, "ops.cut_words.outside_transcript", "/spans/0"),
        ({"spans": [{"first_word": 5, "last_word": 25}]}, "ops.cut_words.outside_transcript", "/spans/0"),
        ({"start_time": 4.85, "end_time": 4.95}, "ops.cut_words.no_words", "/spans/0"),
        (
            {"spans": [{"start": 1, "end": 2, "first_word": 1, "last_word": 2}]},
            "ops.cut_words.span_invalid",
            "/spans/0",
        ),
        ({"spans": [{"start": 3, "end": 2}]}, "ops.cut_words.span_invalid", "/spans/0"),
        ({"start_time": 3}, "ops.cut_words.span_invalid", "/end_time"),
        ({"spans": [{"start": 1}]}, "ops.cut_words.span_invalid", "/spans/0"),
        ({"start_time": 3, "end_time": 4, "asset": "a_ffffffffffffffff"}, "ops.cut_words.asset_not_on_track", "/asset"),
        ({"start_time": 3, "end_time": 4, "track": "nope"}, "ops.track.not_found", "/track"),
    ],
)
def test_refusals(world, op, code, path):
    report = refused(world, {"op": "cut_words", **op})
    assert [(e.path, e.code) for e in report.errors] == [(f"/ops/0{path}", code)]


def test_shape_errors_use_the_schema_codes(world):
    report = refused(world, {"op": "cut_words", "spans": [{"start": "x"}, 3, {"bogus": 1}], "pad": 5})
    got = {(e.path, e.code) for e in report.errors}
    assert got >= {
        ("/ops/0/spans/0/start", "ops.field.type"),
        ("/ops/0/spans/1", "ops.field.type"),
        ("/ops/0/spans/2/bogus", "ops.field.unknown"),
        ("/ops/0/pad", "ops.field.range"),
    }


def test_needs_spans(world):
    assert [e.code for e in refused(world, {"op": "cut_words", "pad": 0.1}).errors] == ["ops.op.no_changes"]


def test_no_transcript_and_several_assets(world):
    timeline_service.add_clip(world.store, world.media, NAME, asset=world.ids["b"], in_point=0, out_point=10)
    span = {"start_time": 1, "end_time": 2}
    assert [e.code for e in refused(world, {"op": "cut_words", **span}).errors] == ["ops.cut_words.asset_required"]
    report = refused(world, {"op": "cut_words", "asset": world.ids["b"], **span})
    assert [e.code for e in report.errors] == ["ops.cut_words.no_transcript"]
    cut(world, {"asset": world.ids["a"], **span})  # the clip of the other asset is untouched
    assert clip_ranges(world)[-1] == (0.0, 10.0)


def test_free_track_and_locked_track_are_refused(world):
    ops = [
        {"op": "add_track", "id": "ov", "kind": "video"},
        {"op": "cut_words", "track": "ov", "start_time": 1, "end_time": 2},
    ]
    assert [e.code for e in refused(world, *ops).errors] == ["ops.cut_words.track_not_magnetic"]
    ops = [
        {"op": "set_track_flags", "track": main(world).id, "locked": True},
        {"op": "cut_words", "start_time": 1, "end_time": 2},
    ]
    assert [e.code for e in refused(world, *ops).errors] == ["ops.track.locked"]


def test_words_already_cut_out_are_not_on_the_timeline(world):
    cut(world, {"pad": 0, "start_time": 4, "end_time": 5})
    report = refused(world, {"op": "cut_words", "pad": 0, "spans": [{"first_word": 4, "last_word": 4}]})
    assert [e.code for e in report.errors] == ["ops.cut_words.not_on_timeline"]


def test_warnings_partly_outside_and_other_tracks(world):
    ops = [
        {"op": "add_track", "id": "ov", "kind": "video"},
        {"op": "add_clip", "asset": world.ids["b"], "track": "ov", "in": 0, "out": 5},
        {"op": "cut_words", "pad": 0, "spans": [{"start": 18.0, "end": 25.0}]},
    ]
    result = edit_ops.apply_ops(world.media, world.store, doc(*ops), dry_run=True)
    assert {w["code"] for w in result["warnings"]} == {"ops.cut_words.partly_outside", "ops.cut_words.other_tracks"}


def test_a_leftover_sliver_goes_with_the_cut(world):
    project = world.store.load_timeline(NAME)
    clip = main(world).clips[0]
    new, removed, dropped = timeline_ops.remove_source_ranges(
        project, main(world).id, clip.asset, [(1.0, 3.0), (3.05, 20.0)]
    )
    assert [(c.in_point, c.out_point) for c in new.tracks[0].clips] == [(0.0, 1.0)]
    assert [(d["start"], d["end"]) for d in dropped] == [(3.0, 3.05)]
    assert len(removed) == 2


def test_plan_cuts_merges_overlapping_spans_and_keeps_neighbours():
    transcript = document_from_words("a_0123456789abcdef", WORDS)
    runs, _ = transcript_cut.plan_cuts(transcript, [{"start": 4, "end": 5.5}, {"start": 5, "end": 6.9}], 0.0)
    assert [(r.first, r.last) for r in runs] == [(4, 6)]


def test_the_schema_publishes_cut_words():
    body = edit_ops.schema()["$defs"]["cut_words"]
    assert body["properties"]["spans"]["items"]["properties"]["first_word"]["type"] == "integer"
    assert body["properties"]["pad"]["maximum"] == transcript_cut.MAX_PAD


def test_a_chapter_on_a_cut_word_moves_to_the_next_kept_moment_and_is_reported(world):
    edit_ops.apply_ops(
        world.media,
        world.store,
        doc({"op": "add_chapter", "id": "x", "title": "Five", "asset": world.ids["a"], "source_at": 5.0}),
    )
    result = cut(world, {"spans": [{"first_word": 5, "last_word": 5}]}, dry_run=True)
    detail = result["results"][0]["detail"]
    assert [(m["id"], m["from"], m["to"]) for m in detail["chapters_moved"]] == [("x", 5.0, 5.83)]
    assert "ops.cut_words.chapters_moved" in [w["code"] for w in detail["warnings"]]
    cut(world, {"spans": [{"first_word": 5, "last_word": 5}]})
    assert world.store.load_timeline(NAME).chapters[0].at == pytest.approx(5.83)
