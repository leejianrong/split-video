"""Ripple delete and gap closing (SPL-77): remove_clip and delete_range, on the main and on free tracks."""

import pytest

from split_video import timeline_ops as ops
from split_video.timeline import TimelineError, empty_project


def _main():
    p = empty_project()
    tid = p.tracks[0].id
    p, a = ops.add_clip(p, tid, "a.mp4", 10.0)
    p, b = ops.add_clip(p, tid, "b.mp4", 10.0)
    p, c = ops.add_clip(p, tid, "c.mp4", 10.0)
    return p, tid, a, b, c


def _free():
    p, tid, *_ = _main()
    p, t = ops.add_track(p, "video")
    p, x = ops.add_clip(p, t.id, "x.mp4", 5.0, start=2.0)
    p, y = ops.add_clip(p, t.id, "y.mp4", 5.0, start=10.0)
    p, z = ops.add_clip(p, t.id, "z.mp4", 5.0, start=20.0)
    return p, t.id, x, y, z


def _starts(p, tid):
    return [(c.source, c.start, c.end) for c in ops.find_track(p, tid).clips]


def test_remove_clip_on_main_track_closes_the_gap():
    p, tid, a, b, c = _main()
    assert _starts(ops.remove_clip(p, b.id), tid) == [("a.mp4", 0, 10), ("c.mp4", 10, 20)]


def test_non_ripple_delete_on_main_track_is_refused():
    p, tid, a, b, c = _main()
    with pytest.raises(TimelineError) as e:
        ops.remove_clip(p, b.id, ripple=False)
    assert e.value.reason == "ripple_required"


def test_free_track_leaves_a_hole_by_default_and_ripples_on_request():
    p, tid, x, y, z = _free()
    assert [s for _, s, _ in _starts(ops.remove_clip(p, y.id), tid)] == [2, 20]
    assert [s for _, s, _ in _starts(ops.remove_clip(p, y.id, ripple=True), tid)] == [2, 15]


def test_delete_range_splits_a_clip_and_closes_the_gap():
    p, tid, a, b, c = _main()
    new = ops.delete_range(p, 5.0, 25.0)
    clips = ops.find_track(new, tid).clips
    assert [(k.source, k.in_point, k.out_point, k.start) for k in clips] == [("a.mp4", 0, 5, 0), ("c.mp4", 5, 10, 5)]
    assert clips[0].id == a.id and clips[1].id == c.id


def test_delete_range_inside_one_clip_makes_a_new_second_half():
    p, tid, a, b, c = _main()
    clips = ops.find_track(ops.delete_range(p, 12.0, 14.0), tid).clips
    assert [(k.in_point, k.out_point, k.start) for k in clips[1:3]] == [(0, 2, 10), (4, 10, 12)]
    assert clips[1].id == b.id and clips[2].id != b.id
    assert clips[-1].end == 28.0


def test_delete_range_main_track_refuses_non_ripple_and_bad_ranges():
    p, *_ = _main()
    for args, reason in (
        ((1, 2, None, False), "ripple_required"),
        ((3, 3), "range_invalid"),
        ((50, 60), "range_empty"),
    ):
        with pytest.raises(TimelineError) as e:
            ops.delete_range(p, *args)
        assert e.value.reason == reason


def test_delete_range_on_a_free_track_ripple_or_hole():
    p, tid, x, y, z = _free()
    # span 8..12 cuts the 10..15 clip to 12..15
    hole = ops.find_track(ops.delete_range(p, 8.0, 12.0, tid), tid).clips
    assert [(c.start, c.in_point) for c in hole] == [(2, 0), (12, 2), (20, 0)]
    rip = ops.find_track(ops.delete_range(p, 8.0, 12.0, tid, ripple=True), tid).clips
    assert [(c.start, c.in_point) for c in rip] == [(2, 0), (8, 2), (16, 0)]


def test_delete_range_leaves_other_tracks_alone_and_respects_locks():
    p, tid, x, y, z = _free()
    main = ops.main_track_id(p)
    assert ops.find_track(ops.delete_range(p, 8.0, 12.0, main), tid).clips == ops.find_track(p, tid).clips
    locked = ops.set_track_flags(p, tid, locked=True)
    with pytest.raises(TimelineError) as e:
        ops.delete_range(locked, 8.0, 12.0, tid)
    assert e.value.reason == "track_locked"


def test_a_clip_after_the_cut_loses_a_crossfade_with_a_removed_neighbour():
    p, tid, a, b, c = _main()
    p = ops.set_transition(p, c.id, "crossfade", 1.0)
    clips = ops.find_track(ops.delete_range(p, 10.0, 20.0), tid).clips
    assert [k.transition for k in clips] == ["cut", "cut"]
