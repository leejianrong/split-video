"""Noise reduction and audio track choice of a clip (SPL-162, SPL-163): the model and its file format, the ops, plan and
CLI rules, the asset table's track list and the filter graph. The rendered result is in
tests/integration/test_audio_clean_tracks_render.py."""

import json

import pytest
from test_edit_plan import World
from typer.testing import CliRunner

from split_video import assets, edit_ops, edit_plan, render, timeline, timeline_ops, timeline_service
from split_video.cli import app
from split_video.edit_ops import OpsInvalidError
from split_video.ffmpeg import AudioTrack, MediaInfo
from split_video.local_store import LocalProjectStore
from split_video.timeline import Clip, Project, TimelineError, Track, empty_project

THREE = MediaInfo(30, 640, 360, True, audio_tracks=tuple(AudioTrack(n) for n in (1, 2, 3)))
ONE = MediaInfo(30, 640, 360, True, audio_tracks=(AudioTrack(1),))


def _project(length=10.0):
    p = empty_project()
    p, clip = timeline_ops.add_clip(p, p.tracks[0].id, "a.mp4", length)
    return p, clip.id


@pytest.fixture(params=["memory", "local"])
def world(request, tmp_path):
    return World(request.param, tmp_path)


# --- the file format ----------------------------------------------------------------------------------------------


def test_denoise_and_audio_tracks_are_written_only_when_set_and_survive_a_round_trip():
    p, cid = _project()
    clip = timeline.to_dict(p)["tracks"][0]["clips"][0]
    assert "denoise" not in clip and "audio_tracks" not in clip
    p = timeline_ops.set_clip_properties(p, cid, denoise=0.6, audio_tracks=[3, 1])
    saved = timeline.to_dict(p)["tracks"][0]["clips"][0]
    assert saved["denoise"] == 0.6 and saved["audio_tracks"] == [1, 3]
    again = timeline.from_dict(timeline.to_dict(p)).tracks[0].clips[0]
    assert again.denoise == 0.6 and again.audio_tracks == (1, 3)
    back = timeline_ops.set_clip_properties(p, cid, denoise=0.0, audio_tracks=None).tracks[0].clips[0]
    assert back.denoise == 0.0 and back.audio_tracks == ()


def test_an_older_file_loads_with_noise_reduction_off_and_all_tracks():
    clip = {"id": "c1", "source": "a.mp4", "in": 0, "out": 5}
    old = {"version": 7, "tracks": [{"id": "m", "kind": "video", "magnetic": True, "clips": [clip]}]}
    loaded = timeline.from_dict(old).tracks[0].clips[0]
    assert loaded.denoise == 0.0 and loaded.audio_tracks == ()
    assert timeline.to_dict(timeline.from_dict(old))["version"] == timeline.FORMAT_VERSION


# --- the rules ----------------------------------------------------------------------------------------------------


def test_denoise_is_range_checked_and_audio_tracks_must_be_distinct_whole_numbers():
    p, cid = _project()
    for bad in (-0.1, 1.5, True):
        with pytest.raises(TimelineError):
            timeline_ops.set_clip_properties(p, cid, denoise=bad)
    for bad in ([], [0], [1, 1], [1.5], ["a"], [True], "2", list(range(1, 20))):
        with pytest.raises(timeline_ops.RuleViolation) as caught:
            timeline_ops.set_clip_properties(p, cid, audio_tracks=bad)
        assert caught.value.reason == "audio_tracks_invalid", bad
    with pytest.raises(timeline_ops.RuleViolation) as caught:
        timeline_ops.set_clip_properties(p, cid, audio_tracks=[1, 4], audio_streams=3)
    assert caught.value.reason == "audio_track_unknown"
    assert timeline_ops.set_clip_properties(p, cid, audio_tracks=[3], audio_streams=3)


def _seed(world):
    timeline_service.create_project(world.store, "reel")
    timeline_service.add_clip(world.store, world.media, "reel", asset=world.ids["a"], in_point=0, out_point=6)
    return world.store.load_timeline("reel").tracks[0].clips[0].id


def _ops(*ops):
    return {"schema_version": 1, "project": "reel", "ops": list(ops)}


def test_the_set_clip_properties_op_sets_denoise_and_audio_tracks(world):
    cid = _seed(world)
    op = {"op": "set_clip_properties", "clip": cid, "denoise": 0.5, "audio_tracks": [1]}
    edit_ops.apply_ops(world.media, world.store, _ops(op))
    clip = world.store.load_timeline("reel").tracks[0].clips[0]
    assert clip.denoise == 0.5 and clip.audio_tracks == (1,)
    edit_ops.apply_ops(world.media, world.store, _ops({**op, "denoise": 0, "audio_tracks": None}))
    clip = world.store.load_timeline("reel").tracks[0].clips[0]
    assert clip.denoise == 0.0 and clip.audio_tracks == ()


def test_the_op_refuses_bad_tracks_and_a_title(world):
    cid = _seed(world)
    for tracks, code in (([0], "ops.clip.audio_tracks_invalid"), ([1, 1], "ops.clip.audio_tracks_invalid")):
        with pytest.raises(OpsInvalidError) as caught:
            edit_ops.apply_ops(
                world.media, world.store, _ops({"op": "set_clip_properties", "clip": cid, "audio_tracks": tracks})
            )
        assert [(e.code, e.path) for e in caught.value.report.errors] == [(code, "/ops/0/audio_tracks")]
    ops = _ops(
        {"op": "add_track", "id": "ov", "kind": "video"},
        {"op": "add_text_clip", "id": "tx", "track": "ov", "text": "hi", "duration": 2},
        {"op": "set_clip_properties", "clip": "tx", "denoise": 0.5},
    )
    with pytest.raises(OpsInvalidError) as caught:
        edit_ops.apply_ops(world.media, world.store, ops)
    assert [e.code for e in caught.value.report.errors] == ["plan.clip.field_not_applicable"]


def test_a_track_the_source_does_not_have_is_refused_when_the_asset_table_knows_its_tracks(world):
    cid = _seed(world)
    with assets.open_book(world.media) as book:
        row = book.get(world.ids["a"])
        book._rows[row.id] = row.__class__(**{**row.__dict__, "audio_tracks": (AudioTrack(1), AudioTrack(2))})
        book.dirty = True
    op = {"op": "set_clip_properties", "clip": cid, "audio_tracks": [3]}
    with pytest.raises(OpsInvalidError) as caught:
        edit_ops.apply_ops(world.media, world.store, _ops(op))
    assert [e.code for e in caught.value.report.errors] == ["ops.clip.audio_track_unknown"]
    with pytest.raises(TimelineError):
        timeline_service.set_clip_properties(world.store, "reel", cid, media=world.media, audio_tracks=[3])
    edit_ops.apply_ops(world.media, world.store, _ops({**op, "audio_tracks": [2]}))
    assert world.store.load_timeline("reel").tracks[0].clips[0].audio_tracks == (2,)


def test_a_plan_clip_takes_both_fields_and_checks_them(world):
    def plan(project, clips):
        return {"schema_version": 1, "project": project, "tracks": [{"kind": "video", "clips": clips}]}

    clip = {"asset": world.ids["a"], "in": 0, "out": 5, "denoise": 0.4, "audio_tracks": [1]}
    edit_plan.apply_plan(world.media, world.store, plan("reel", [clip]))
    saved = world.store.load_timeline("reel").tracks[0].clips[0]
    assert saved.denoise == 0.4 and saved.audio_tracks == (1,)
    with pytest.raises(edit_plan.PlanInvalidError) as caught:
        edit_plan.apply_plan(
            world.media, world.store, plan("bad", [{**clip, "audio_tracks": [2, 2], "denoise": 3}]), dry_run=True
        )
    assert {e.code for e in caught.value.report.errors} >= {"plan.clip.audio_tracks_invalid"}
    title = {"kind": "text", "text": "hi", "duration": 2, "denoise": 0.5}
    with pytest.raises(edit_plan.PlanInvalidError) as caught:
        edit_plan.apply_plan(world.media, world.store, plan("t", [title]), dry_run=True)
    assert "plan.clip.field_not_applicable" in [e.code for e in caught.value.report.errors]


def test_the_view_the_surfaces_return_lists_both_fields(world):
    cid = _seed(world)
    shown = timeline_service.describe(world.media, "reel", world.store.load_timeline("reel"))
    clip = shown["tracks"][0]["clips"][0]
    assert clip["denoise"] == 0.0 and clip["audio_tracks"] == []
    timeline_service.set_clip_properties(world.store, "reel", cid, media=world.media, denoise=0.25, audio_tracks=[1])
    clip = timeline_service.describe(world.media, "reel", world.store.load_timeline("reel"))["tracks"][0]["clips"][0]
    assert clip["denoise"] == 0.25 and clip["audio_tracks"] == [1]


def test_the_cli_sets_denoise_and_audio_tracks(tmp_path):
    runner = CliRunner()
    store = LocalProjectStore(tmp_path)
    timeline_service.create_project(store, "reel")
    (tmp_path / "a.mp4").write_bytes(b"x")  # only used as a name; the clip is added to the file directly
    p = store.load_timeline("reel")
    p, clip = timeline_ops.add_clip(p, p.tracks[0].id, "a.mp4", 5)
    store.update_timeline("reel", lambda _: p, None, "seed")
    base = ["compose", "set", "reel", "1", "--root", str(tmp_path), "--json"]
    ok = runner.invoke(app, [*base, "--denoise", "0.5", "--audio-tracks", "1,3"])
    assert ok.exit_code == 0, ok.output
    shown = json.loads(ok.output)["tracks"][0]["clips"][0]
    assert shown["denoise"] == 0.5 and shown["audio_tracks"] == [1, 3]
    back = runner.invoke(app, [*base, "--audio-tracks", "all"])
    assert back.exit_code == 0 and json.loads(back.output)["tracks"][0]["clips"][0]["audio_tracks"] == []
    bad = runner.invoke(app, [*base, "--audio-tracks", "mic"])
    assert bad.exit_code != 0


# --- the asset table ----------------------------------------------------------------------------------------------


def test_a_row_with_tracks_round_trips_and_an_old_row_has_none():
    row = assets.Asset("a_1", "x.mkv", 1, 1.0, 5.0, True, 160, 90, 10.0, (AudioTrack(1, "aac", 2, "eng", "Game"),))
    again = assets._asset_from_dict("a_1", row.to_dict())
    assert again.audio_tracks == row.audio_tracks and row.summary(True)["audio_tracks"][0]["title"] == "Game"
    old = {k: v for k, v in row.to_dict().items() if k != "audio_tracks"}
    assert assets._asset_from_dict("a_1", old).audio_tracks is None
    assert "audio_tracks" not in assets.Asset("a_1", "x", 1, 1.0, 5.0, True).to_dict()  # not read yet: not written
    assert row.info.audio_tracks == row.audio_tracks


# --- the filter graph ---------------------------------------------------------------------------------------------


def _graph(*clips, infos=None, floors=None):
    project = Project(tracks=(Track(id="main", kind="video", clips=tuple(clips), magnetic=True),))
    return render.build_plan(project, infos or {"a.mp4": ONE}, 640, 360, noise_floors=floors).graph


def _clip(**kw):
    return Clip(id="c1", source="a.mp4", in_point=0, out_point=10, asset="a_1", **kw)


def test_a_single_stream_file_is_read_as_always_and_noise_reduction_is_off():
    graph = _graph(_clip())
    assert "[0:a]asetpts=PTS-STARTPTS," in graph and "afftdn" not in graph and "amix" not in graph


def test_denoise_adds_afftdn_with_the_measured_floor_and_a_strength_scaled_reduction():
    graph = _graph(_clip(denoise=0.5), floors={"a_1": -42.3})
    assert ",afftdn=nr=20.00:nf=-42.3," in graph
    assert ",afftdn=nr=40.00:nf=-50.0," in _graph(_clip(denoise=1.0))  # no measurement: the default floor
    assert ",afftdn=nr=40.00:nf=-80.0," in _graph(_clip(denoise=1.0), floors={"a_1": -95})  # clamped to afftdn's range


def test_a_multi_stream_file_mixes_all_streams_by_default_and_picks_the_chosen_ones():
    info = {"a.mp4": THREE}
    every = _graph(_clip(), infos=info)
    assert "[0:a:0]" in every and "[0:a:2]" in every and "amix=inputs=3:normalize=0[sm0]" in every
    assert "[sm0]asetpts=PTS-STARTPTS," in every
    one = _graph(_clip(audio_tracks=(2,)), infos=info)
    assert "[0:a:1]asetpts=PTS-STARTPTS," in one and "amix" not in one
    two = _graph(_clip(audio_tracks=(1, 3)), infos=info)
    assert "[0:a:1]" not in two and "amix=inputs=2:normalize=0[sm0]" in two


def test_a_track_the_file_does_not_have_is_an_error_at_render_time():
    with pytest.raises(TimelineError, match="audio track 3.*2 audio streams"):
        _graph(
            _clip(audio_tracks=(3,)),
            infos={"a.mp4": MediaInfo(30, 640, 360, True, audio_tracks=(AudioTrack(1), AudioTrack(2)))},
        )


def test_the_overlay_and_audio_track_clips_choose_streams_too():
    main = Track(id="main", kind="video", clips=(_clip(),), magnetic=True)
    music = Clip(id="m1", source="a.mp4", in_point=0, out_point=4, asset="a_1", audio_tracks=(3,), denoise=0.5)
    audio = Track(id="au", kind="audio", clips=(music,), magnetic=False)
    graph = render.build_plan(Project(tracks=(main, audio)), {"a.mp4": THREE}, 640, 360).graph
    assert "[1:a:2]asetpts=PTS-STARTPTS," in graph and "afftdn=" in graph
