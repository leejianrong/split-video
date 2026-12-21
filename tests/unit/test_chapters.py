"""Chapters anchored to a moment of a recording (SPL-153): they follow their content through edits."""

import json

import pytest
from test_edit_plan import World

from split_video import chapters, edit_ops, edit_plan, timeline, timeline_ops, timeline_service
from split_video.edit_ops import OpsInvalidError

NAME = "reel"


@pytest.fixture(params=["memory", "local"])
def world(request, tmp_path):
    return World(request.param, tmp_path)


def seed(w, keys=("a", "b", "c")):
    timeline_service.create_project(w.store, NAME)
    for key in keys:
        timeline_service.add_clip(w.store, w.media, NAME, asset=w.ids[key], in_point=0, out_point=30)
    return w.store.load_timeline(NAME)


def ops(w, *items, **extra):
    doc = {"schema_version": 1, "project": NAME, "ops": list(items), **extra}
    return edit_ops.apply_ops(w.media, w.store, doc)


def chapter_view(w):
    return {c["id"]: c for c in timeline_service.describe(w.media, NAME, w.store.load_timeline(NAME))["chapters"]}


def test_a_chapter_added_by_source_time_resolves_to_the_timeline(world):
    seed(world)
    ops(world, {"op": "add_chapter", "id": "x", "title": "Intro", "asset": world.ids["b"], "source_at": 10})
    shown = chapter_view(world)["x"]
    assert shown["start"] == 40 and shown["status"] == "ok" and shown["at"] == 10  # b starts at 30


def test_a_chapter_added_by_timeline_time_is_anchored_to_its_clip(world):
    seed(world)
    ops(world, {"op": "add_chapter", "id": "x", "title": "Part two", "at": 45})
    stored = world.store.load_timeline(NAME).chapters[0]
    assert (stored.asset, stored.at) == (world.ids["b"], 15)


def test_a_chapter_moves_with_its_content_when_earlier_clips_are_removed(world):
    t = seed(world)
    ops(world, {"op": "add_chapter", "id": "x", "title": "Later", "at": 75})  # inside clip c
    assert chapter_view(world)["x"]["start"] == 75
    first = t.tracks[0].clips[0].id
    ops(world, {"op": "remove_clip", "clip": first})
    assert chapter_view(world)["x"]["start"] == 45 and chapter_view(world)["x"]["status"] == "ok"


def test_a_chapter_follows_a_trim_of_the_clip_before_it(world):
    t = seed(world)
    ops(world, {"op": "add_chapter", "id": "x", "title": "B", "at": 40})
    ops(world, {"op": "trim_clip", "clip": t.tracks[0].clips[0].id, "out": 20})  # a is 10 s shorter
    assert chapter_view(world)["x"]["start"] == 30


def test_a_chapter_in_a_removed_span_is_flagged_and_returns_with_the_content(world):
    t = seed(world)
    ops(world, {"op": "add_chapter", "id": "x", "title": "Gone", "at": 40})
    middle = t.tracks[0].clips[1]
    ops(world, {"op": "remove_clip", "clip": middle.id})
    gone = chapter_view(world)["x"]
    assert gone["status"] == "removed" and gone["start"] is None
    assert chapters.published(world.store.load_timeline(NAME)) == []
    # undo brings the clip back, and the chapter with it (it was never deleted)
    world.store.step_history("timeline", NAME, "undo", None)
    assert chapter_view(world)["x"]["status"] == "ok" and chapter_view(world)["x"]["start"] == 40


def test_resolved_chapters_are_in_time_order_with_removed_ones_last(world):
    t = seed(world)
    ops(
        world,
        {"op": "add_chapter", "id": "late", "title": "Late", "at": 70},
        {"op": "add_chapter", "id": "gone", "title": "Gone", "at": 40},
        {"op": "add_chapter", "id": "early", "title": "Early", "at": 5},
    )
    ops(world, {"op": "remove_clip", "clip": t.tracks[0].clips[1].id})
    assert [c.id for c in chapters.resolve(world.store.load_timeline(NAME))] == ["early", "late", "gone"]
    assert [c.id for c in chapters.published(world.store.load_timeline(NAME))] == ["early", "late"]


def test_set_and_remove_chapter(world):
    seed(world)
    ops(world, {"op": "add_chapter", "id": "x", "title": "One", "at": 5})
    ops(world, {"op": "set_chapter", "chapter": "x", "title": "  Renamed  ", "at": 50})
    got = chapter_view(world)["x"]
    assert got["title"] == "Renamed" and got["start"] == 50
    ops(world, {"op": "remove_chapter", "chapter": "x"})
    assert chapter_view(world) == {}


@pytest.mark.parametrize(
    ("op", "code"),
    [
        ({"op": "add_chapter", "title": "x", "at": 500}, "ops.chapter.anchor"),
        ({"op": "add_chapter", "title": "x"}, "ops.chapter.anchor"),
        ({"op": "add_chapter", "title": "x", "at": 5, "source_at": 5}, "ops.chapter.anchor"),
        ({"op": "add_chapter", "title": "   ", "at": 5}, "ops.chapter.title"),
        ({"op": "add_chapter", "title": "x", "source_at": 5}, "ops.chapter.anchor"),  # three recordings: name one
        ({"op": "set_chapter", "chapter": "nope", "title": "x"}, "ops.chapter.not_found"),
        ({"op": "remove_chapter", "chapter": "nope"}, "ops.chapter.not_found"),
    ],
)
def test_bad_chapter_ops_say_why(world, op, code):
    seed(world)
    with pytest.raises(OpsInvalidError) as caught:
        ops(world, op)
    assert code in [e.code for e in caught.value.report.errors]


def test_a_single_recording_does_not_need_an_asset_name(world):
    seed(world, keys=("a",))
    ops(world, {"op": "add_chapter", "id": "x", "title": "Only", "source_at": 12})
    assert chapter_view(world)["x"]["start"] == 12


def test_two_chapters_with_one_id_in_a_batch_are_refused(world):
    seed(world)
    with pytest.raises(OpsInvalidError):
        ops(
            world,
            {"op": "add_chapter", "id": "x", "title": "A", "at": 5},
            {"op": "add_chapter", "id": "x", "title": "B", "at": 6},
        )


def test_the_file_round_trips_and_older_files_migrate():
    project = timeline.from_dict(
        {
            "version": 4,
            "tracks": [{"id": "v", "kind": "video", "clips": []}],
        }
    )
    assert project.chapters == ()
    assert (
        "chapters" not in timeline.to_dict(project) and timeline.to_dict(project)["version"] == timeline.FORMAT_VERSION
    )
    with_one = timeline.from_dict(
        {**timeline.to_dict(project), "chapters": [{"id": "c1", "title": "Hi", "asset": "a_0", "at": 3.5}]}
    )
    assert json.loads(json.dumps(timeline.to_dict(with_one)))["chapters"] == [
        {"id": "c1", "title": "Hi", "asset": "a_0", "at": 3.5}
    ]


def test_replacing_a_project_by_plan_keeps_its_chapters(world):
    seed(world)
    ops(world, {"op": "add_chapter", "id": "x", "title": "Keep", "at": 5})
    plan = {
        "schema_version": 1,
        "project": NAME,
        "mode": "replace",
        "replace_unconditionally": True,
        "tracks": [{"kind": "video", "clips": [{"asset": world.ids["a"], "in": 0, "out": 30}]}],
    }
    edit_plan.apply_plan(world.media, world.store, plan)
    assert [c.id for c in world.store.load_timeline(NAME).chapters] == ["x"]


# --- the YouTube list (SPL-154) -------------------------------------------------------------------------------------


def _add(w, *items):
    ops(w, *[{"op": "add_chapter", "title": t, "at": a} for t, a in items])


def test_a_valid_list_starts_at_zero_has_three_chapters_and_is_paste_ready(world):
    seed(world)
    _add(world, ("Intro", 0), ("Setting up", 20), ("The bug", 61), ("Wrap up", 75))
    out = chapters.export(world.store.load_timeline(NAME))
    assert out["ok"] and out["problems"] == []
    assert out["text"] == "0:00 Intro\n0:20 Setting up\n1:01 The bug\n1:15 Wrap up"
    assert [c["duration"] for c in out["chapters"]] == [20, 41, 14, 15]


def test_the_first_chapter_must_be_at_zero_and_an_intro_title_fixes_it(world):
    seed(world)
    _add(world, ("A", 15), ("B", 40), ("C", 70))
    bare = chapters.export(world.store.load_timeline(NAME))
    assert not bare["ok"] and [p["code"] for p in bare["problems"]] == ["chapters.first_not_zero"]
    fixed = chapters.export(world.store.load_timeline(NAME), intro_title="Intro")
    assert fixed["ok"] and fixed["text"].splitlines()[0] == "0:00 Intro"


def test_fewer_than_three_chapters_is_reported(world):
    seed(world)
    _add(world, ("A", 0), ("B", 30))
    assert [p["code"] for p in chapters.export(world.store.load_timeline(NAME))["problems"]] == ["chapters.too_few"]
    assert chapters.export(world.store.load_timeline(NAME))["text"] == "0:00 A\n0:30 B"  # still printed


def test_a_chapter_under_ten_seconds_is_named(world):
    seed(world)
    _add(world, ("A", 0), ("Blink", 20), ("C", 26), ("D", 60))
    problems = chapters.export(world.store.load_timeline(NAME))["problems"]
    assert [(p["code"], p["chapter"]) for p in problems] == [("chapters.too_short", "Blink")]
    assert "6s" in problems[0]["message"]


def test_the_last_chapter_counts_to_the_end_of_the_video(world):
    seed(world)  # 90 s
    _add(world, ("A", 0), ("B", 30), ("Tail", 85))
    problems = chapters.export(world.store.load_timeline(NAME))["problems"]
    assert [(p["code"], p["chapter"]) for p in problems] == [("chapters.too_short", "Tail")]


def test_two_chapters_in_one_second_are_reported(world):
    seed(world)
    _add(world, ("A", 0), ("B", 20.2), ("C", 20.8), ("D", 60))
    assert "chapters.same_second" in [p["code"] for p in chapters.export(world.store.load_timeline(NAME))["problems"]]


def test_cut_chapters_are_left_out_and_listed(world):
    t = seed(world)
    _add(world, ("A", 0), ("B", 40), ("C", 70), ("D", 80))
    ops(world, {"op": "remove_clip", "clip": t.tracks[0].clips[1].id})
    out = chapters.export(world.store.load_timeline(NAME))
    assert [c["title"] for c in out["chapters"]] == ["A", "C", "D"] and len(out["dropped"]) == 1


def test_hour_long_videos_use_hours_everywhere():
    assert chapters.timestamp(75, hours=False) == "1:15"
    assert chapters.timestamp(75, hours=True) == "0:01:15"
    assert chapters.timestamp(3725.9, hours=True) == "1:02:05"


# --- chapters slide through cuts (SPL-187) ---------------------------------------------------------------------


def test_a_chapter_on_a_deleted_range_moves_to_the_next_kept_moment_and_the_dry_run_says_so(world):
    seed(world, keys=("a",))
    ops(world, {"op": "add_chapter", "id": "x", "title": "Mid", "asset": world.ids["a"], "source_at": 10})
    cut = {"op": "delete_range", "start": 5, "end": 15}
    dry = edit_ops.apply_ops(
        world.media, world.store, {"schema_version": 1, "project": NAME, "ops": [cut]}, dry_run=True
    )
    assert [w["code"] for w in dry["warnings"]] == ["ops.chapters_moved"] and "'Mid' 10s to 15s" in dry["warnings"][0][
        "message"
    ]
    assert world.store.load_timeline(NAME).chapters[0].at == 10  # a dry run writes nothing
    ops(world, cut)
    shown = chapter_view(world)["x"]
    assert (shown["at"], shown["start"], shown["status"]) == (15, 5, "ok")


def test_a_chapter_with_nothing_after_the_cut_is_still_dropped(world):
    seed(world, keys=("a",))
    ops(world, {"op": "add_chapter", "id": "x", "title": "End", "asset": world.ids["a"], "source_at": 20})
    result = ops(world, {"op": "delete_range", "start": 15, "end": 30})
    assert chapter_view(world)["x"]["status"] == "removed" and not result["warnings"]


def test_removing_source_ranges_slides_chapters_but_leaves_already_removed_ones(world):
    t = seed(world, keys=("a",))
    asset = world.ids["a"]
    ops(
        world,
        {"op": "add_chapter", "id": "x", "title": "X", "asset": asset, "source_at": 10},
        {"op": "add_chapter", "id": "y", "title": "Y", "asset": asset, "source_at": 40},  # beyond the clip: removed
    )
    t = world.store.load_timeline(NAME)
    new, _, _ = timeline_ops.remove_source_ranges(t, t.tracks[0].id, asset, [(8.0, 12.0)])
    by_id = {c.id: c for c in new.chapters}
    assert by_id["x"].at == 12 and by_id["y"].at == 40
    assert [m["id"] for m in chapters.moved(t, new)] == ["x"]


def test_id_is_an_alias_of_chapter_in_ops_that_change_one(world):
    seed(world)
    ops(world, {"op": "add_chapter", "id": "x", "title": "One", "at": 5})
    op = {"op": "set_chapter", "id": "x", "title": "Renamed"}
    ops(world, op)
    assert op == {"op": "set_chapter", "id": "x", "title": "Renamed"}  # the caller's op is left as it was
    assert chapter_view(world)["x"]["title"] == "Renamed"
    ops(world, {"op": "set_chapter", "id": "x", "chapter": "x", "title": "Same"})
    with pytest.raises(OpsInvalidError) as caught:
        ops(world, {"op": "set_chapter", "id": "y", "chapter": "x", "title": "Clash"})
    assert [e.code for e in caught.value.report.errors] == ["ops.field.conflict"]
    ops(world, {"op": "remove_chapter", "id": "x"})
    assert chapter_view(world) == {}
    with pytest.raises(OpsInvalidError) as caught:
        ops(world, {"op": "remove_chapter", "id": "gone"})
    assert [e.code for e in caught.value.report.errors] == ["ops.chapter.not_found"]


def test_a_pixel_crop_says_regions_are_fractions(world):
    seed(world)
    clip = world.store.load_timeline(NAME).tracks[0].clips[0].id
    with pytest.raises(OpsInvalidError) as caught:
        ops(world, {"op": "set_clip_properties", "clip": clip, "crop": {"x": 100, "y": 50, "w": 640, "h": 360}})
    hint = caught.value.report.errors[0].hint
    assert "fractions" in hint and "not pixels" in hint and '"x": 0.5' in hint
