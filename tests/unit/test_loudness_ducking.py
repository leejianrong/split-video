"""Loudness target and ducking (SPL-90): the model and its file format, the ops, plan and CLI rules, and the filter
graph. The rendered result is in tests/integration/test_audio_loudness_render.py."""

import json

import pytest
from test_edit_plan import World
from typer.testing import CliRunner

from split_video import edit_ops, edit_plan, render, timeline, timeline_ops, timeline_service
from split_video.cli import app as compose_app
from split_video.edit_ops import OpsInvalidError
from split_video.ffmpeg import MediaInfo
from split_video.local_store import LocalProjectStore
from split_video.timeline import Clip, Project, TimelineError, Track, empty_project

INFO = MediaInfo(30, 640, 360, True)


def _project(length=10.0):
    p = empty_project()
    p, clip = timeline_ops.add_clip(p, p.tracks[0].id, "a.mp4", length)
    return p, clip.id


@pytest.fixture(params=["memory", "local"])
def world(request, tmp_path):
    return World(request.param, tmp_path)


# --- the file format ----------------------------------------------------------------------------------------------


def test_loudness_and_duck_are_written_only_when_set_and_survive_a_round_trip():
    p, cid = _project()
    saved = timeline.to_dict(p)
    assert "loudness" not in saved and "duck" not in saved["tracks"][0]["clips"][0]
    p = timeline_ops.set_loudness(timeline_ops.set_clip_properties(p, cid, duck=9.0), -16)
    saved = timeline.to_dict(p)
    assert saved["loudness"] == -16.0 and saved["tracks"][0]["clips"][0]["duck"] == 9.0
    again = timeline.from_dict(saved)
    assert again.loudness == -16.0 and again.tracks[0].clips[0].duck == 9.0
    assert timeline_ops.set_loudness(p, None).loudness is None


def test_an_older_file_loads_without_either_and_is_saved_as_the_current_version():
    clip = {"id": "c1", "source": "a.mp4", "in": 0, "out": 5}
    old = {"version": 6, "tracks": [{"id": "m", "kind": "video", "magnetic": True, "clips": [clip]}]}
    loaded = timeline.from_dict(old)
    assert loaded.loudness is None and loaded.tracks[0].clips[0].duck == 0.0
    assert timeline.to_dict(loaded)["version"] == timeline.FORMAT_VERSION
    assert old["version"] == 6  # the migration made a new dict


# --- the rules ----------------------------------------------------------------------------------------------------


def test_duck_and_loudness_are_range_checked():
    p, cid = _project()
    for bad in (-1.0, 18.5, True):
        with pytest.raises(TimelineError):
            timeline_ops.set_clip_properties(p, cid, duck=bad)
    for bad in (-41.0, -4.0, True, "loud"):
        with pytest.raises(timeline_ops.RuleViolation) as caught:
            timeline_ops.set_loudness(p, bad)
        assert caught.value.reason == "loudness_range"
    assert timeline_ops.set_loudness(p, -40).loudness == -40.0
    assert timeline_ops.set_loudness(p, -5).loudness == -5.0


def _seed(world):
    timeline_service.create_project(world.store, "reel")
    timeline_service.add_clip(world.store, world.media, "reel", asset=world.ids["a"], in_point=0, out_point=6)
    return world.store.load_timeline("reel").tracks[0].clips[0].id


def _ops(*ops):
    return {"schema_version": 1, "project": "reel", "ops": list(ops)}


def test_the_set_loudness_op_sets_and_clears_the_target(world):
    _seed(world)
    edit_ops.apply_ops(world.media, world.store, _ops({"op": "set_loudness", "target": -14}))
    assert world.store.load_timeline("reel").loudness == -14.0
    edit_ops.apply_ops(world.media, world.store, _ops({"op": "set_loudness", "target": None}))
    assert world.store.load_timeline("reel").loudness is None


def test_the_set_loudness_op_refuses_a_target_out_of_range_and_a_missing_one(world):
    _seed(world)
    for op in ({"op": "set_loudness", "target": -3}, {"op": "set_loudness", "target": -70}, {"op": "set_loudness"}):
        with pytest.raises(OpsInvalidError) as caught:
            edit_ops.apply_ops(world.media, world.store, _ops(op))
        assert [e.path for e in caught.value.report.errors] == ["/ops/0/target"]
    assert world.store.load_timeline("reel").loudness is None


def test_the_set_clip_properties_op_sets_duck_and_refuses_it_on_a_title(world):
    cid = _seed(world)
    edit_ops.apply_ops(world.media, world.store, _ops({"op": "set_clip_properties", "clip": cid, "duck": 12}))
    assert world.store.load_timeline("reel").tracks[0].clips[0].duck == 12.0
    ops = _ops(
        {"op": "add_track", "id": "ov", "kind": "video"},
        {"op": "add_text_clip", "id": "tx", "track": "ov", "text": "hi", "duration": 2},
        {"op": "set_clip_properties", "clip": "tx", "duck": 6},
    )
    with pytest.raises(OpsInvalidError) as caught:
        edit_ops.apply_ops(world.media, world.store, ops)
    assert [e.code for e in caught.value.report.errors] == ["plan.clip.field_not_applicable"]


def test_a_plan_clip_takes_duck_and_a_title_does_not(world):
    def plan(project, clips):
        return {"schema_version": 1, "project": project, "tracks": [{"kind": "video", "clips": clips}]}

    clip = {"asset": world.ids["a"], "in": 0, "out": 5, "duck": 8}
    edit_plan.apply_plan(world.media, world.store, plan("reel", [clip]))
    assert world.store.load_timeline("reel").tracks[0].clips[0].duck == 8.0
    title = {"kind": "text", "text": "hi", "duration": 2, "duck": 8}
    with pytest.raises(edit_plan.PlanInvalidError) as caught:
        edit_plan.apply_plan(world.media, world.store, plan("t", [title]), dry_run=True)
    assert "plan.clip.field_not_applicable" in [e.code for e in caught.value.report.errors]


def test_the_view_the_surfaces_return_lists_loudness_and_duck(world):
    cid = _seed(world)
    shown = timeline_service.describe(world.media, "reel", world.store.load_timeline("reel"))
    assert shown["loudness"] is None and shown["tracks"][0]["clips"][0]["duck"] == 0.0
    timeline_service.set_loudness(world.store, "reel", -16, world.media)
    timeline_service.set_clip_properties(world.store, "reel", cid, media=world.media, duck=7.5)
    shown = timeline_service.describe(world.media, "reel", world.store.load_timeline("reel"))
    assert shown["loudness"] == -16.0 and shown["tracks"][0]["clips"][0]["duck"] == 7.5


def test_the_cli_sets_and_clears_the_loudness_target(tmp_path):
    runner = CliRunner()
    store = LocalProjectStore(tmp_path)
    timeline_service.create_project(store, "reel")
    ok = runner.invoke(
        compose_app, ["compose", "set-loudness", "reel", "--target", "-16", "--root", str(tmp_path), "--json"]
    )
    assert ok.exit_code == 0, ok.output
    assert json.loads(ok.output)["loudness"] == -16.0
    assert store.load_timeline("reel").loudness == -16.0
    off = runner.invoke(
        compose_app, ["compose", "set-loudness", "reel", "--target", "off", "--root", str(tmp_path), "--json"]
    )
    assert off.exit_code == 0 and json.loads(off.output)["loudness"] is None
    for bad in ("-3", "loud"):
        failed = runner.invoke(
            compose_app, ["compose", "set-loudness", "reel", "--target", bad, "--root", str(tmp_path), "--json"]
        )
        assert failed.exit_code != 0, bad


# --- the filter graph ---------------------------------------------------------------------------------------------


def _music(cid, **kw):
    return Clip(id=cid, source="a.mp4", in_point=0, out_point=6, asset="a_1", **kw)


def _graph(music, picture=True):
    speech = Clip(id="c1", source="a.mp4", in_point=0, out_point=10, asset="a_1")
    tracks = (
        Track(id="main", kind="video", clips=(speech,), magnetic=True),
        Track(id="m", kind="audio", clips=(music,), magnetic=False),
    )
    return render.build_plan(Project(tracks=tracks), {"a.mp4": INFO}, 640, 360, picture=picture)


def test_a_ducked_clip_is_compressed_by_the_main_tracks_sound():
    graph = _graph(_music("m1", duck=12.0, start=2.0)).graph
    assert "asplit=2[amain][sc0]" in graph
    assert "[sc0]apad=whole_dur=" in graph
    assert "[ax0][sc0p]sidechaincompress=" in graph and "detection=peak" in graph
    assert "[amain][ax0d]amix=inputs=2" in graph


def test_deeper_ducking_has_a_higher_ratio_and_the_deepest_is_capped():
    def ratio(db):
        graph = _graph(_music("m1", duck=db)).graph
        return float(graph.split("sidechaincompress=")[1].split("ratio=")[1].split(":")[0])

    assert 1.0 < ratio(3) < ratio(9) < ratio(18) <= 20.0


def test_a_clip_without_duck_is_mixed_as_before():
    graph = _graph(_music("m1", start=2.0)).graph
    assert "sidechaincompress" not in graph and "asplit" not in graph
    assert "[a0][ax0]amix=inputs=2" in graph


def test_without_a_picture_the_plan_has_only_sound():
    plan = _graph(_music("m1", duck=6.0), picture=False)
    assert plan.video_label == "" and plan.audio_label
    assert "[0:v]" not in plan.graph and "overlay" not in plan.graph and "color=" not in plan.graph
    full = _graph(_music("m1", duck=6.0))
    assert plan.audio_label == full.audio_label and [c.id for c in plan.clips] == [c.id for c in full.clips]
