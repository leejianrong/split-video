"""Keyframes (SPL-84): validation, storage, migration and the filter expressions the render builds."""

import pytest

from split_video import render, timeline
from split_video import timeline_ops as ops
from split_video.timeline import TimelineError, empty_project


def _project():
    p = empty_project()
    main = p.tracks[0].id
    p, a = ops.add_clip(p, main, "a.mp4", 10.0)
    p, track = ops.add_track(p, "video")
    p, ov = ops.add_clip(p, track.id, "b.mp4", 10.0, start=2.0)
    p, title = ops.add_text_clip(p, track.id, "hi", 1.0, start=20.0)
    p, audio = ops.add_track(p, "audio")
    p, snd = ops.add_clip(p, audio.id, "c.mp3", 10.0, start=0.0)
    return p, a, ov, title, snd


def pts(*pairs):
    return [{"at": at, "value": v} for at, v in pairs]


def test_set_keyframes_stores_sorted_and_replaces_one_property():
    p, a, ov, *_ = _project()
    p = ops.set_keyframes(p, ov.id, "x", pts((0, 0.1), (4, 0.9)))
    p = ops.set_keyframes(p, ov.id, "opacity", pts((1, 1), (2, 0)))
    p = ops.set_keyframes(p, ov.id, "x", pts((0, 0.2)))
    clip = ops.find_clip_in(p, ov.id)
    assert clip.keyframe_points("x") == ((0.0, 0.2),) and clip.keyframe_points("opacity") == ((1.0, 1.0), (2.0, 0.0))
    assert [r[0] for r in clip.keyframes] == ["x", "opacity", "opacity"]
    assert ops.find_clip_in(ops.set_keyframes(p, ov.id, "x", []), ov.id).keyframe_points("x") == ()


@pytest.mark.parametrize(
    "prop, points",
    [
        ("x", pts((1, 0.5), (1, 0.6))),  # not increasing
        ("x", pts((2, 0.5), (1, 0.6))),
        ("x", pts((-1, 0.5))),
        ("x", pts((0, 1.5))),  # out of range
        ("scale", pts((0, 0.0))),
        ("opacity", pts((0, -0.1))),
        ("volume", pts((0, 5))),
        ("rotation", pts((0, 1))),
        ("x", [{"at": 0}]),
        ("x", [{"at": "0", "value": 0.5}]),
        ("x", pts(*[(i, 0.5) for i in range(33)])),
    ],
)
def test_bad_keyframes_are_refused(prop, points):
    p, a, ov, *_ = _project()
    with pytest.raises(TimelineError) as caught:
        ops.set_keyframes(p, ov.id, prop, points)
    assert caught.value.reason == "keyframes_invalid"


def test_keyframes_need_something_to_animate():
    p, a, ov, title, snd = _project()
    for clip, prop in ((snd, "x"), (title, "volume"), (title, "scale")):
        with pytest.raises(TimelineError) as caught:
            ops.set_keyframes(p, clip.id, prop, pts((0, 1)))
        assert caught.value.reason == "keyframes_not_applicable"
    ops.set_keyframes(p, snd.id, "volume", pts((0, 1)))
    ops.set_keyframes(p, title.id, "opacity", pts((0, 1)))


def test_keyframes_round_trip_survive_a_split_and_a_v9_file_loads():
    p, a, ov, *_ = _project()
    p = ops.set_keyframes(p, ov.id, "x", pts((0, 0.1), (8, 0.9)))
    data = timeline.to_dict(p)
    assert data["version"] == timeline.FORMAT_VERSION
    assert timeline.from_dict(data) == p
    split, right = ops.split_clip(p, ov.id, 6.0)
    assert right.keyframe_points("x") == ((0.0, 0.1), (8.0, 0.9)) and right.in_point == 4.0
    old = {"version": 9, "tracks": [{"id": "t", "kind": "video", "clips": []}]}
    assert timeline.from_dict(old).tracks[0].clips == ()


def test_the_expression_interpolates_linearly_and_holds_the_ends():
    p, a, ov, *_ = _project()
    clip = ops.find_clip_in(ops.set_keyframes(p, ov.id, "x", pts((1, 0.2), (3, 0.6))), ov.id)
    expr = render._kf(clip, "x", clip.start)  # in_point 0, start 2: the source second 1 is shown at t = 3
    assert expr == "if(lt(t,3.000000),0.2,if(lt(t,5.000000),0.2+(0.4)*(t-(3.000000))/2.000000,0.6))"

    def value(t):  # evaluate the same expression in python
        env = {"_if": lambda c, x, y: x if c else y, "_lt": lambda x, y: x < y, "t": t}
        return eval(expr.replace("if(", "_if(").replace("lt(", "_lt("), env)

    assert (value(0.0), value(4.0), value(9.0)) == (0.2, pytest.approx(0.4), 0.6)
    assert render._kf(clip, "scale", 0.0) is None
