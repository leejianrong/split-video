"""Clip speed (SPL-121): the model and its file format, the duration and layout maths, the ops and plan rules, what the
cuts do to a sped-up clip and the filter graph. The rendered result is in tests/integration/test_clip_speed_render.py."""

from dataclasses import replace

import pytest
from test_edit_plan import World

from split_video import chapters, edit_ops, edit_plan, render, timeline, timeline_ops, timeline_service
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


def test_speed_is_written_only_when_not_one_and_survives_a_round_trip():
    p, cid = _project()
    assert "speed" not in timeline.to_dict(p)["tracks"][0]["clips"][0]
    p = timeline_ops.set_clip_properties(p, cid, speed=2.0)
    assert timeline.to_dict(p)["tracks"][0]["clips"][0]["speed"] == 2.0
    assert _clip(timeline.from_dict(timeline.to_dict(p)), cid).speed == 2.0
    back = timeline_ops.set_clip_properties(p, cid, speed=1.0)
    assert "speed" not in timeline.to_dict(back)["tracks"][0]["clips"][0]


def test_a_version_12_file_loads_at_normal_speed_and_is_saved_as_the_current_version():
    clip = {"id": "c1", "source": "a.mp4", "in": 0, "out": 5}
    old = {"version": 12, "tracks": [{"id": "m", "kind": "video", "magnetic": True, "clips": [clip]}]}
    loaded = timeline.from_dict(old)
    assert loaded.tracks[0].clips[0].speed == 1.0 and loaded.tracks[0].clips[0].duration == 5.0
    assert timeline.to_dict(loaded)["version"] == timeline.FORMAT_VERSION
    assert old["version"] == 12  # the migration made a new dict


def test_a_file_with_a_speed_of_zero_is_refused():
    clip = {"id": "c1", "source": "a.mp4", "in": 0, "out": 5, "speed": 0}
    with pytest.raises(ValueError):
        timeline.from_dict(
            {"version": timeline.FORMAT_VERSION, "tracks": [{"id": "m", "kind": "video", "clips": [clip]}]}
        )


# --- duration and layout ------------------------------------------------------------------------------------------


def test_the_duration_is_the_source_span_over_the_speed():
    c = Clip(id="x", source="a", in_point=10, out_point=70, speed=2.0)
    assert (c.duration, c.source_span, c.end) == (30.0, 60.0, 30.0)
    assert c.timeline_at(40) == 15.0 and c.source_at(15.0) == 40.0
    slow = Clip(id="y", source="a", in_point=0, out_point=3, speed=0.25, start=5.0)
    assert (slow.duration, slow.end) == (12.0, 17.0)


def test_speeding_up_a_main_track_clip_closes_the_gap_behind_it():
    p, first = _project(10.0)
    p, second = timeline_ops.add_clip(p, p.tracks[0].id, "a.mp4", 10.0)
    p = timeline_ops.set_clip_properties(p, first, speed=2.0)
    assert [(c.start, c.duration) for c in p.tracks[0].clips] == [(0.0, 5.0), (5.0, 10.0)]
    assert p.duration == 15.0
    p = timeline_ops.set_clip_properties(p, first, speed=0.5)
    assert [(c.start, c.duration) for c in p.tracks[0].clips] == [(0.0, 20.0), (20.0, 10.0)]


def test_a_free_track_clip_that_would_overlap_its_neighbour_is_refused():
    p, _ = _project(10.0)
    p, track = timeline_ops.add_track(p, "video")
    p, a = timeline_ops.add_clip(p, track.id, "a.mp4", 10.0, start=0.0)
    p, _ = timeline_ops.add_clip(p, track.id, "a.mp4", 10.0, start=12.0)
    with pytest.raises(timeline_ops.RuleViolation) as caught:
        timeline_ops.set_clip_properties(p, a.id, speed=0.5)  # 20 s long: runs into the clip at 12 s
    assert caught.value.reason == "overlap"
    assert _clip(timeline_ops.set_clip_properties(p, a.id, speed=2.0), a.id).end == 5.0


@pytest.mark.parametrize("bad", [0.0, 0.2, 4.5, True])
def test_speed_must_be_within_range(bad):
    p, cid = _project()
    with pytest.raises(TimelineError):
        timeline_ops.set_clip_properties(p, cid, speed=bad)
    for ok in (0.25, 4.0):
        assert _clip(timeline_ops.set_clip_properties(p, cid, speed=ok), cid).speed == ok


def test_a_title_has_no_speed():
    p = empty_project()
    p, track = timeline_ops.add_track(p, "video")
    p, text = timeline_ops.add_text_clip(p, track.id, "hi", 3.0)
    with pytest.raises(timeline_ops.RuleViolation) as caught:
        timeline_ops.set_clip_properties(p, text.id, speed=2.0)
    assert caught.value.reason == "speed_not_applicable"


def test_fades_longer_than_a_sped_up_clip_are_shrunk_when_drawn():
    p, cid = _project(10.0)
    p = timeline_ops.set_clip_properties(p, cid, fade_in=3.0, fade_out=3.0)
    p = timeline_ops.set_clip_properties(p, cid, speed=4.0)  # now 2.5 s long
    assert _clip(p, cid).fades == (2.5, 0.0)


# --- cuts and trims work in timeline time -------------------------------------------------------------------------


def test_split_cuts_at_a_timeline_time_and_continues_the_source():
    p, cid = _project(20.0)
    p = timeline_ops.set_clip_properties(p, cid, speed=2.0)  # 10 s long
    p, right = timeline_ops.split_clip(p, cid, 4.0)
    left = _clip(p, cid)
    assert (left.in_point, left.out_point, left.duration) == (0.0, 8.0, 4.0)
    assert (right.in_point, right.out_point, right.start, right.speed) == (8.0, 20.0, 4.0, 2.0)
    assert p.duration == 10.0


def test_delete_range_cuts_timeline_seconds():
    p, cid = _project(20.0)
    p = timeline_ops.set_clip_properties(p, cid, speed=2.0)
    p = timeline_ops.delete_range(p, 2.0, 4.0)  # source 4..8
    clips = p.tracks[0].clips
    assert [(c.in_point, c.out_point, c.start) for c in clips] == [(0.0, 4.0, 0.0), (8.0, 20.0, 2.0)]
    assert p.duration == 8.0


def test_trimming_the_start_of_a_free_track_clip_keeps_the_picture_in_place():
    p, _ = _project(20.0)
    p, track = timeline_ops.add_track(p, "video")
    p, a = timeline_ops.add_clip(p, track.id, "a.mp4", 20.0, start=10.0)
    p = timeline_ops.set_clip_properties(p, a.id, speed=2.0)
    p = timeline_ops.trim_clip(p, a.id, 20.0, in_point=4.0)  # 4 source seconds = 2 timeline seconds later
    assert _clip(p, a.id).start == 12.0


def test_a_chapter_follows_its_moment_through_a_speed_change():
    p = empty_project()
    p, added = timeline_ops.add_clip(p, p.tracks[0].id, "a.mp4", 20.0, asset="a_1")
    p = timeline_ops.set_clip_properties(p, added.id, speed=2.0)
    p = replace(p, chapters=(timeline.Chapter("c", "Verse", "a_1", 8.0),))
    assert chapters.timeline_time_of(p, "a_1", 8.0) == 4.0
    assert chapters.source_moment_at(p, 4.0) == ("a_1", 8.0)


# --- ops and plans ------------------------------------------------------------------------------------------------


def _seed(world):
    timeline_service.create_project(world.store, "reel")
    timeline_service.add_clip(world.store, world.media, "reel", asset=world.ids["a"], in_point=0, out_point=6)
    return world.store.load_timeline("reel").tracks[0].clips[0].id


def _ops(*ops):
    return {"schema_version": 1, "project": "reel", "ops": list(ops)}


def test_the_set_clip_properties_op_sets_speed_and_refuses_out_of_range(world):
    cid = _seed(world)
    op = {"op": "set_clip_properties", "clip": cid, "speed": 2.0}
    edit_ops.apply_ops(world.media, world.store, _ops(op))
    clip = world.store.load_timeline("reel").tracks[0].clips[0]
    assert (clip.speed, clip.duration) == (2.0, 3.0)
    with pytest.raises(OpsInvalidError):
        edit_ops.apply_ops(world.media, world.store, _ops({**op, "speed": 8}))


def test_speed_on_a_title_is_not_applicable_in_ops(world):
    _seed(world)
    ops = _ops(
        {"op": "add_track", "id": "ov", "kind": "video"},
        {"op": "add_text_clip", "id": "tx", "track": "ov", "text": "hi", "duration": 2},
        {"op": "set_clip_properties", "clip": "tx", "speed": 2},
    )
    with pytest.raises(OpsInvalidError) as caught:
        edit_ops.apply_ops(world.media, world.store, ops)
    assert [e.code for e in caught.value.report.errors] == ["plan.clip.field_not_applicable"]


def test_a_plan_clip_takes_a_speed_and_lays_out_by_the_sped_up_length(world):
    def plan(**extra):
        clips = [
            {"asset": world.ids["a"], "in": 0, "out": 6, "speed": 2},
            {"asset": world.ids["a"], "in": 0, "out": 6, **extra},
        ]
        return {"schema_version": 1, "project": "reel", "tracks": [{"kind": "video", "clips": clips}]}

    edit_plan.apply_plan(world.media, world.store, plan())
    first, second = world.store.load_timeline("reel").tracks[0].clips
    assert (first.speed, first.duration, second.start) == (2.0, 3.0, 3.0)

    with pytest.raises(edit_plan.PlanInvalidError) as caught:
        edit_plan.apply_plan(world.media, world.store, plan(speed=9), dry_run=True)
    assert caught.value.report.errors  # above the range of 0.25..4


def test_the_view_the_surfaces_return_lists_speed_and_the_sped_up_duration(world):
    cid = _seed(world)
    timeline_service.set_clip_properties(world.store, "reel", cid, media=world.media, speed=0.5)
    clip = timeline_service.describe(world.media, "reel", world.store.load_timeline("reel"))["tracks"][0]["clips"][0]
    assert (clip["speed"], clip["duration"], clip["out_point"]) == (0.5, 12.0, 6.0)


# --- the filter graph ---------------------------------------------------------------------------------------------


def _graph(*clips, tracks=()):
    project = Project(tracks=(Track(id="main", kind="video", clips=tuple(clips), magnetic=True), *tracks))
    return render.build_plan(project, {"a.mp4": INFO}, 640, 360).graph


def _media_clip(cid, a, b, **kw):
    return Clip(id=cid, source="a.mp4", in_point=a, out_point=b, asset="a_1", **kw)


def test_a_clip_at_normal_speed_has_no_speed_filters():
    graph = _graph(_media_clip("c1", 0, 10))
    assert "atempo" not in graph and "setpts=PTS-STARTPTS," in graph


def test_the_picture_is_retimed_and_the_sound_tempo_changed_and_trimmed_to_the_new_length():
    graph = _graph(_media_clip("c1", 0, 10, speed=1.5))
    assert "setpts=(PTS-STARTPTS)/1.5,fps=" in graph
    assert ",atempo=1.500000,atrim=0:6.667," in graph


@pytest.mark.parametrize(
    ("speed", "chain"),
    [(4.0, "atempo=2.0,atempo=2.000000"), (3.0, "atempo=2.0,atempo=1.500000"), (0.25, "atempo=0.5,atempo=0.500000")],
)
def test_speeds_outside_what_one_atempo_takes_are_a_chain_that_multiplies_to_the_speed(speed, chain):
    graph = _graph(_media_clip("c1", 0, 8, speed=speed))
    assert chain in graph


def test_an_overlay_keeps_its_place_on_the_timeline_when_sped_up():
    overlay = Track(id="ov", kind="video", magnetic=False, clips=(_media_clip("o1", 0, 8, start=6.0, speed=2.0),))
    graph = _graph(_media_clip("c1", 0, 20), tracks=(overlay,))
    assert "setpts=(PTS-STARTPTS)/2+6.000/TB" in graph
    assert "between(t,6.000,10.000)" in graph  # 8 source seconds at 2x last 4


def test_the_input_reads_the_source_span_not_the_timeline_length():
    clip = _media_clip("c1", 5, 15, speed=2.0)
    assert render._clip_inputs([clip], ["/x/a.mp4"]) == ["-ss", "5.000", "-t", "10.000", "-i", "/x/a.mp4"]


def test_keyframes_stay_on_the_source_and_are_stretched_by_the_speed():
    clip = _media_clip("c1", 10, 30, speed=2.0, keyframes=(("opacity", 10.0, 0.0), ("opacity", 30.0, 1.0)))
    expr = render._kf(clip, "opacity", 0.0)
    assert "lt(t,10.000000)" in expr  # the second keyframe, 20 source seconds in = 10 s on the timeline
