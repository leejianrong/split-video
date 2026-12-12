"""Chapters anchored to a moment of a recording (SPL-153): they follow their content through edits."""

import json

import pytest
from test_edit_plan import World

from split_video import chapters, edit_ops, edit_plan, timeline, timeline_service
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
    assert "chapters" not in timeline.to_dict(project) and timeline.to_dict(project)["version"] == 5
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
