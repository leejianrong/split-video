"""Named markers on the timeline (SPL-79): anchored like chapters, persisted, listed in show_timeline."""

import pytest
from test_edit_plan import World

from split_video import edit_ops, timeline, timeline_service
from split_video.edit_ops import OpsInvalidError

NAME = "reel"


@pytest.fixture(params=["memory", "local"])
def world(request, tmp_path):
    return World(request.param, tmp_path)


def seed(w):
    timeline_service.create_project(w.store, NAME)
    for key in ("a", "b", "c"):
        timeline_service.add_clip(w.store, w.media, NAME, asset=w.ids[key], in_point=0, out_point=30)
    return w.store.load_timeline(NAME)


def ops(w, *items):
    return edit_ops.apply_ops(w.media, w.store, {"schema_version": 1, "project": NAME, "ops": list(items)})


def view(w):
    return {m["id"]: m for m in timeline_service.describe(w.media, NAME, w.store.load_timeline(NAME))["markers"]}


def test_a_marker_is_listed_persisted_and_follows_its_content(world):
    t = seed(world)
    ops(world, {"op": "add_marker", "id": "m1", "name": "good take", "at": 75})
    assert view(world)["m1"]["start"] == 75 and view(world)["m1"]["status"] == "ok"
    ops(world, {"op": "remove_clip", "clip": t.tracks[0].clips[0].id})
    assert view(world)["m1"]["start"] == 45
    data = timeline.to_dict(world.store.load_timeline(NAME))
    assert data["version"] == timeline.FORMAT_VERSION and data["markers"][0]["name"] == "good take"
    assert timeline.from_dict(data).markers == world.store.load_timeline(NAME).markers


def test_marker_by_source_time_set_and_remove_and_cut_status(world):
    t = seed(world)
    ops(world, {"op": "add_marker", "id": "m1", "name": "x", "asset": world.ids["b"], "source_at": 10})
    assert view(world)["m1"]["start"] == 40
    ops(world, {"op": "set_marker", "marker": "m1", "name": "renamed", "at": 5})
    assert view(world)["m1"]["name"] == "renamed" and view(world)["m1"]["start"] == 5
    ops(world, {"op": "remove_clip", "clip": t.tracks[0].clips[0].id})
    assert view(world)["m1"]["status"] == "removed" and view(world)["m1"]["start"] is None
    ops(world, {"op": "remove_marker", "marker": "m1"})
    assert view(world) == {}


def test_marker_refusals(world):
    seed(world)
    for op, code in (
        ({"op": "add_marker", "name": "  ", "at": 5}, "ops.marker.name"),
        ({"op": "add_marker", "name": "x"}, "ops.marker.anchor"),
        ({"op": "add_marker", "name": "x", "at": 500}, "ops.marker.anchor"),
        ({"op": "set_marker", "marker": "nope", "name": "x"}, "ops.marker.not_found"),
        ({"op": "remove_marker", "marker": "nope"}, "ops.marker.not_found"),
    ):
        with pytest.raises(OpsInvalidError) as caught:
            ops(world, op)
        assert [e.code for e in caught.value.report.errors] == [code], op


def test_a_version_9_file_loads_and_gains_no_markers():
    old = {"version": 9, "tracks": [{"id": "t", "kind": "video", "clips": []}]}
    assert timeline.from_dict(old).markers == ()
    assert timeline.to_dict(timeline.from_dict(old))["version"] == timeline.FORMAT_VERSION
