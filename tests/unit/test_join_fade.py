"""The audio join fade of jump cuts (SPL-147): which joins of the main track get it in the filter graph, and what the
`cut_words` report says about snapping and the fade."""

from dataclasses import replace

import pytest
from fake_transcript import document_from_words
from test_edit_plan import World

from split_video import assets, render, timeline_service, transcribe
from split_video.ffmpeg import MediaInfo
from split_video.timeline import Clip, Project, Track

INFO = MediaInfo(30, 640, 360, True)


def _clip(cid, a, b, *, asset="a_1", **kw):
    return Clip(id=cid, source="a.mp4", in_point=a, out_point=b, asset=asset, **kw)


def _graph(*clips):
    project = Project(tracks=(Track(id="main", kind="video", clips=tuple(clips), magnetic=True),))
    return render.build_plan(project, {"a.mp4": INFO}, 640, 360).graph


def test_a_jump_inside_one_recording_fades_both_sides_of_the_join():
    graph = _graph(_clip("c1", 0, 5), _clip("c2", 8, 12), _clip("c3", 12, 15))
    assert "volume=1,afade=t=out:st=4.980:d=0.020[a0]" in graph
    assert "volume=1,afade=t=in:st=0:d=0.020[a1]" in graph  # c2 -> c3 continues the source: no fade out on c2
    assert "[a2]" in graph and "afade" not in graph.split("[a1];")[1].split("[a2]")[0]


def test_other_joins_are_left_alone():
    assert "afade" not in _graph(_clip("c1", 0, 5), _clip("c2", 5, 9))  # the source continues
    assert "afade" not in _graph(_clip("c1", 0, 5), _clip("c2", 8, 12, asset="a_2"))  # another recording
    crossfaded = _clip("c2", 8, 12, transition="crossfade", transition_duration=0.5)
    assert "afade" not in _graph(_clip("c1", 0, 5), crossfaded)
    assert "afade" not in _graph(_clip("c1", 0, 5))


def test_the_fade_is_at_most_a_quarter_of_a_short_clip():
    graph = _graph(_clip("c1", 0, 0.04), _clip("c2", 8, 12))
    assert "afade=t=out:st=0.030:d=0.010" in graph


def test_a_zero_fade_leaves_the_graph_as_it_was(monkeypatch):
    monkeypatch.setattr(render, "JOIN_FADE_SECONDS", 0.0)
    assert "afade" not in _graph(_clip("c1", 0, 5), _clip("c2", 8, 12))


@pytest.fixture(params=["memory", "local"])
def world(request, tmp_path):
    w = World(request.param, tmp_path)
    a = w.ids["a"]
    words = [(float(i), i + 0.6, f"w{i}") for i in range(20)]
    transcribe.save(w.media, assets.get_asset(w.media, a), document_from_words(a, words))
    timeline_service.create_project(w.store, "talk")
    timeline_service.add_clip(w.store, w.media, "talk", asset=a, in_point=0, out_point=20)
    return w


def test_the_cut_report_gives_the_snap_distance_and_the_fade(world):
    _, report = timeline_service.cut_words(
        world.store, world.media, "talk", [{"start": 3.2, "end": 3.4}, {"first_word": 8, "last_word": 9}]
    )
    first, second = report["cuts"]
    # the span 3.2..3.4 lies inside word 3 (3.0..3.6): the cut snaps out to the word, plus the 0.03 pad
    assert first["snap"] == {"start": -0.23, "end": 0.23} and first["snap_seconds"] == 0.23
    assert second["snap_seconds"] == 0.03
    assert report["max_snap_seconds"] == 0.23
    assert report["join_fade_seconds"] == render.JOIN_FADE_SECONDS == 0.02


def test_cut_clips_of_one_asset_are_jump_cuts(world):
    project, _ = timeline_service.cut_words(world.store, world.media, "talk", [{"start": 3.0, "end": 3.6}])
    first, second = project.tracks[0].clips
    assert render.is_jump_cut(first, second) and not render.is_jump_cut(
        second, replace(second, in_point=second.out_point)
    )
