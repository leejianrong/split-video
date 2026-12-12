"""Fade in and out of a clip (SPL-83): the model and its file format, the ops and plan rules, what a cut does to a fade
and the filter graph. The rendered result is in tests/integration/test_clip_fade_render.py."""

import pytest
from test_edit_plan import World

from split_video import edit_ops, edit_plan, render, timeline, timeline_ops, timeline_service
from split_video.edit_ops import OpsInvalidError
from split_video.ffmpeg import MediaInfo
from split_video.timeline import Clip, Project, TimelineError, Track, empty_project

INFO = MediaInfo(30, 640, 360, True)


def _project(length=10.0):
    p = empty_project()
    p, clip = timeline_ops.add_clip(p, p.tracks[0].id, "a.mp4", length)
    return p, clip.id


def _clip(p, cid):
    return timeline_ops.find_clip_in(p, cid)


@pytest.fixture(params=["memory", "local"])
def world(request, tmp_path):
    return World(request.param, tmp_path)


# --- the file format ----------------------------------------------------------------------------------------------


def test_fades_are_written_only_when_set_and_survive_a_round_trip():
    p, cid = _project()
    assert "fade_in" not in timeline.to_dict(p)["tracks"][0]["clips"][0]
    p = timeline_ops.set_clip_properties(p, cid, fade_in=1.5, fade_out=0.5)
    saved = timeline.to_dict(p)["tracks"][0]["clips"][0]
    assert (saved["fade_in"], saved["fade_out"]) == (1.5, 0.5)
    again = _clip(timeline.from_dict(timeline.to_dict(p)), cid)
    assert (again.fade_in, again.fade_out) == (1.5, 0.5)
    only_out = timeline_ops.set_clip_properties(p, cid, fade_in=0.0)
    assert "fade_in" not in timeline.to_dict(only_out)["tracks"][0]["clips"][0]


def test_a_version_5_file_loads_without_fades_and_is_saved_as_the_current_version():
    clip = {"id": "c1", "source": "a.mp4", "in": 0, "out": 5}
    old = {"version": 5, "tracks": [{"id": "m", "kind": "video", "magnetic": True, "clips": [clip]}]}
    loaded = timeline.from_dict(old)
    assert (loaded.tracks[0].clips[0].fade_in, loaded.tracks[0].clips[0].fade_out) == (0.0, 0.0)
    assert timeline.FORMAT_VERSION == 6 and timeline.to_dict(loaded)["version"] == 6
    assert old["version"] == 5  # the migration made a new dict


# --- the rules ----------------------------------------------------------------------------------------------------


def test_set_clip_properties_takes_fades_in_range():
    p, cid = _project()
    for bad in (-0.1, 10.5, True):
        with pytest.raises(TimelineError):
            timeline_ops.set_clip_properties(p, cid, fade_in=bad)
    assert _clip(timeline_ops.set_clip_properties(p, cid, fade_out=2), cid).fade_out == 2


def test_the_two_fades_must_fit_in_the_clip():
    p, cid = _project(4.0)
    p = timeline_ops.set_clip_properties(p, cid, fade_in=3.0)
    with pytest.raises(timeline_ops.RuleViolation) as caught:
        timeline_ops.set_clip_properties(p, cid, fade_out=1.5)
    assert caught.value.reason == "fade_too_long"
    assert _clip(timeline_ops.set_clip_properties(p, cid, fade_out=1.0), cid).fade_out == 1.0  # exactly fits


def test_a_title_cannot_fade():
    p = empty_project()
    p, track = timeline_ops.add_track(p, "video")
    p, text = timeline_ops.add_text_clip(p, track.id, "hi", 3.0)
    with pytest.raises(timeline_ops.RuleViolation) as caught:
        timeline_ops.set_clip_properties(p, text.id, fade_in=1.0)
    assert caught.value.reason == "fade_not_applicable"


def test_fades_longer_than_a_trimmed_clip_are_shrunk_when_drawn_not_stored():
    p, cid = _project(10.0)
    p = timeline_ops.set_clip_properties(p, cid, fade_in=3.0, fade_out=3.0)
    p = timeline_ops.trim_clip(p, cid, 10.0, in_point=0.0, out_point=4.0)
    clip = _clip(p, cid)
    assert (clip.fade_in, clip.fade_out) == (3.0, 3.0) and clip.fades == (3.0, 1.0)  # the fade in is kept whole
    assert Clip(id="x", source="a", in_point=0, out_point=2, fade_in=5, fade_out=5).fades == (2.0, 0.0)


# --- what a cut does to a fade ------------------------------------------------------------------------------------


def test_split_keeps_the_fade_in_on_the_left_half_and_the_fade_out_on_the_right():
    p, cid = _project(10.0)
    p = timeline_ops.set_clip_properties(p, cid, fade_in=1.0, fade_out=2.0)
    p, right = timeline_ops.split_clip(p, cid, 4.0)
    left = _clip(p, cid)
    assert (left.fade_in, left.fade_out) == (1.0, 0.0)
    assert (right.fade_in, right.fade_out) == (0.0, 2.0)


def test_cutting_a_range_out_of_the_middle_fades_only_the_outer_ends():
    p, cid = _project(10.0)
    p = timeline_ops.set_clip_properties(p, cid, fade_in=1.0, fade_out=2.0)
    p, removed, dropped = timeline_ops.remove_source_ranges(
        p, p.tracks[0].id, "", [(3.0, 4.0), (6.0, 7.0)], asset_of=lambda c: ""
    )
    clips = p.tracks[0].clips
    assert [(c.fade_in, c.fade_out) for c in clips] == [(1.0, 0.0), (0.0, 0.0), (0.0, 2.0)]
    assert len(removed) == 2 and not dropped


# --- ops and plans ------------------------------------------------------------------------------------------------


def _seed(world):
    timeline_service.create_project(world.store, "reel")
    timeline_service.add_clip(world.store, world.media, "reel", asset=world.ids["a"], in_point=0, out_point=6)
    return world.store.load_timeline("reel").tracks[0].clips[0].id


def _ops(*ops):
    return {"schema_version": 1, "project": "reel", "ops": list(ops)}


def test_the_set_clip_properties_op_sets_fades_and_refuses_too_long_ones(world):
    cid = _seed(world)
    op = {"op": "set_clip_properties", "clip": cid, "fade_in": 1.0, "fade_out": 2.0}
    edit_ops.apply_ops(world.media, world.store, _ops(op))
    clip = world.store.load_timeline("reel").tracks[0].clips[0]
    assert (clip.fade_in, clip.fade_out) == (1.0, 2.0)
    with pytest.raises(OpsInvalidError) as caught:
        edit_ops.apply_ops(world.media, world.store, _ops({**op, "fade_in": 5.0}))
    assert [(e.code, e.path) for e in caught.value.report.errors] == [("ops.clip.fade_too_long", "/ops/0/fade_in")]
    assert world.store.load_timeline("reel").tracks[0].clips[0].fade_in == 1.0


def test_a_fade_on_a_title_is_not_applicable_in_ops(world):
    _seed(world)
    ops = _ops(
        {"op": "add_track", "id": "ov", "kind": "video"},
        {"op": "add_text_clip", "id": "tx", "track": "ov", "text": "hi", "duration": 2},
        {"op": "set_clip_properties", "clip": "tx", "fade_out": 1},
    )
    with pytest.raises(OpsInvalidError) as caught:
        edit_ops.apply_ops(world.media, world.store, ops)
    assert [e.code for e in caught.value.report.errors] == ["plan.clip.field_not_applicable"]


def test_a_plan_clip_takes_fades_and_checks_them(world):
    def plan(project="reel", **fades):
        clips = [{"asset": world.ids["a"], "in": 0, "out": 5, **fades}]
        return {"schema_version": 1, "project": project, "tracks": [{"kind": "video", "clips": clips}]}

    edit_plan.apply_plan(world.media, world.store, plan(fade_in=1, fade_out=1.5))
    clip = world.store.load_timeline("reel").tracks[0].clips[0]
    assert (clip.fade_in, clip.fade_out) == (1.0, 1.5)

    with pytest.raises(edit_plan.PlanInvalidError) as caught:
        edit_plan.apply_plan(world.media, world.store, plan("long", fade_in=3, fade_out=3), dry_run=True)
    assert [e.code for e in caught.value.report.errors] == ["plan.clip.fade_too_long"]
    with pytest.raises(edit_plan.PlanInvalidError) as caught:
        edit_plan.apply_plan(world.media, world.store, plan("range", fade_in=11), dry_run=True)
    assert caught.value.report.errors  # above the range of 0..10


def test_the_view_the_surfaces_return_lists_the_fades(world):
    cid = _seed(world)
    timeline_service.set_clip_properties(world.store, "reel", cid, media=world.media, fade_in=0.25)
    shown = timeline_service.describe(world.media, "reel", world.store.load_timeline("reel"))
    clip = shown["tracks"][0]["clips"][0]
    assert (clip["fade_in"], clip["fade_out"]) == (0.25, 0.0)


# --- the filter graph ---------------------------------------------------------------------------------------------


def _graph(*clips, tracks=()):
    project = Project(tracks=(Track(id="main", kind="video", clips=tuple(clips), magnetic=True), *tracks))
    return render.build_plan(project, {"a.mp4": INFO}, 640, 360).graph


def _media_clip(cid, a, b, **kw):
    return Clip(id=cid, source="a.mp4", in_point=a, out_point=b, asset="a_1", **kw)


def test_a_main_track_clip_fades_picture_and_sound_at_its_ends():
    graph = _graph(_media_clip("c1", 0, 10, fade_in=1.0, fade_out=2.5))
    assert ",fade=t=in:st=0.000:d=1.000," in graph and ",fade=t=out:st=7.500:d=2.500," in graph
    assert ",afade=t=in:st=0:d=1.000" in graph and ",afade=t=out:st=7.500:d=2.500" in graph


def test_a_clip_without_fades_has_none_in_its_graph():
    graph = _graph(_media_clip("c1", 0, 10), _media_clip("c2", 10, 12))
    assert "fade" not in graph


def test_a_fade_in_adds_to_the_join_fade_of_a_jump_cut_without_replacing_it():
    graph = _graph(_media_clip("c1", 0, 5), _media_clip("c2", 8, 12, fade_in=1.0))
    assert "afade=t=in:st=0:d=0.020,afade=t=in:st=0:d=1.000" in graph


def test_an_overlay_fades_its_transparency_from_its_place_on_the_timeline():
    overlay = Track(
        id="ov", kind="video", magnetic=False, clips=(_media_clip("o1", 0, 4, start=6.0, fade_in=1.0, fade_out=1.0),)
    )
    graph = _graph(_media_clip("c1", 0, 20), tracks=(overlay,))
    assert ",fade=t=in:st=6.000:d=1.000:alpha=1," in graph or ",fade=t=in:st=6.000:d=1.000:alpha=1[" in graph
    assert "fade=t=out:st=9.000:d=1.000:alpha=1" in graph
    assert "afade=t=out:st=3.000:d=1.000,adelay=6000|6000" in graph  # the sound ramps on the clip's own clock
