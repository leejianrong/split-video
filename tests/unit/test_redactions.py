"""Redactions: the model, the ops, the filter graph and the captions (SPL-175, SPL-176), with no ffmpeg."""

import json
from dataclasses import replace

import pytest
from fake_transcript import document_from_words
from test_edit_plan import World

from split_video import captions, edit_ops, edit_plan, redactions, render, timeline, timeline_service
from split_video import timeline_ops as tops
from split_video.edit_ops import OpsInvalidError
from split_video.export_modes import _single_clip
from split_video.ffmpeg import MediaInfo
from split_video.timeline import Redaction, empty_project

NAME = "reel"
REGION = {"x": 0.1, "y": 0.2, "w": 0.5, "h": 0.25}
INFO = MediaInfo(duration=60.0, width=640, height=360, has_audio=True, fps=25.0)


@pytest.fixture(params=["memory", "local"])
def world(request, tmp_path):
    return World(request.param, tmp_path)


def ops(w, *items):
    return edit_ops.apply_ops(w.media, w.store, {"schema_version": 1, "project": NAME, "ops": list(items)})


def seed(w):
    timeline_service.create_project(w.store, NAME)
    timeline_service.add_clip(w.store, w.media, NAME, asset=w.ids["a"], in_point=0, out_point=30)


def view(w):
    return timeline_service.describe(w.media, NAME, w.store.load_timeline(NAME))["redactions"]


def project(*clips, redactions_=()):
    p = empty_project()
    tid = p.tracks[0].id
    for asset, a, b in clips:
        p, _ = tops.add_clip(p, tid, f"{asset}.mp4", 60.0, in_point=a, out_point=b, asset=asset)
    return replace(p, redactions=tuple(redactions_))


# --- the file format ----------------------------------------------------------------------------------------------


def test_the_file_round_trips_and_older_files_migrate():
    old = {"version": 6, "tracks": [{"id": "v", "kind": "video", "clips": []}]}
    loaded = timeline.from_dict(old)
    assert loaded.redactions == () and "redactions" not in timeline.to_dict(loaded)
    assert timeline.to_dict(loaded)["version"] == timeline.FORMAT_VERSION and old["version"] == 6
    doc = {
        **timeline.to_dict(loaded),
        "redactions": [
            {
                "id": "r1",
                "asset": "a_0",
                "start": 1.5,
                "end": 3,
                "kind": "blur",
                "region": {"x": 0, "y": 0.5, "w": 1, "h": 0.5},
            },
            {"id": "r2", "asset": "a_0", "start": 4, "end": 5, "kind": "mute"},
        ],
    }
    again = timeline.from_dict(json.loads(json.dumps(doc)))
    assert again.redactions[0] == Redaction("r1", "a_0", 1.5, 3.0, "blur", (0.0, 0.5, 1.0, 0.5))
    assert again.redactions[1].region is None
    assert timeline.to_dict(again)["redactions"] == doc["redactions"]
    with pytest.raises(ValueError):
        timeline.from_dict({**doc, "redactions": [{"id": "x", "asset": "a", "start": 0, "end": 1, "kind": "melt"}]})


# --- the ops ------------------------------------------------------------------------------------------------------


def test_ops_add_and_remove_a_redaction(world):
    seed(world)
    a = world.ids["a"]
    ops(
        world,
        {"op": "add_redaction", "id": "r1", "asset": a, "start": 4, "end": 6.5, "kind": "blur", "region": REGION},
        {"op": "add_redaction", "asset": a, "start": 9, "end": 10, "kind": "bleep"},
    )
    shown = view(world)
    assert shown[0] == {"id": "r1", "asset": a, "start": 4.0, "end": 6.5, "kind": "blur", "region": REGION}
    assert shown[1]["kind"] == "bleep" and shown[1]["region"] is None and shown[1]["id"] not in ("r1", "")
    ops(world, {"op": "remove_redaction", "redaction": "r1"})
    assert [r["kind"] for r in view(world)] == ["bleep"]


@pytest.mark.parametrize(
    ("op", "code"),
    [
        ({"kind": "blur", "start": 1, "end": 2}, "ops.redaction.region"),  # a blur needs a region
        ({"kind": "mute", "start": 1, "end": 2, "region": REGION}, "ops.redaction.region"),
        (
            {"kind": "blur", "start": 1, "end": 2, "region": {**REGION, "x": 0.8}},
            "ops.redaction.region",
        ),  # off the frame
        ({"kind": "box", "start": 1, "end": 2, "region": {**REGION, "w": 0.0}}, "ops.redaction.region"),
        ({"kind": "mute", "start": 3, "end": 3}, "ops.redaction.span"),
        ({"kind": "mute", "start": 4, "end": 3}, "ops.redaction.span"),
    ],
)
def test_ops_refuse_bad_redactions(world, op, code):
    seed(world)
    with pytest.raises(OpsInvalidError) as caught:
        ops(world, {"op": "add_redaction", "asset": world.ids["a"], **op})
    assert code in [e.code for e in caught.value.report.errors]
    assert view(world) == []


def test_ops_refuse_an_unknown_kind_a_bad_asset_and_a_missing_redaction(world):
    seed(world)
    for bad in (
        {"asset": world.ids["a"], "start": 1, "end": 2, "kind": "melt"},
        {"asset": "not-an-asset", "start": 1, "end": 2, "kind": "mute"},
        {"start": 1, "end": 2, "kind": "mute"},
    ):
        with pytest.raises(OpsInvalidError):
            ops(world, {"op": "add_redaction", **bad})
    with pytest.raises(OpsInvalidError) as caught:
        ops(world, {"op": "remove_redaction", "redaction": "nope"})
    assert "ops.redaction.not_found" in [e.code for e in caught.value.report.errors]
    with pytest.raises(OpsInvalidError):
        ops(
            world,
            {"op": "add_redaction", "id": "x", "asset": world.ids["a"], "start": 1, "end": 2, "kind": "mute"},
            {"op": "add_redaction", "id": "x", "asset": world.ids["a"], "start": 3, "end": 4, "kind": "mute"},
        )


def test_replacing_a_project_with_a_plan_keeps_its_redactions(world):
    seed(world)
    ops(world, {"op": "add_redaction", "id": "r1", "asset": world.ids["a"], "start": 4, "end": 6, "kind": "mute"})
    plan = {
        "schema_version": 1,
        "project": NAME,
        "mode": "replace",
        "replace_unconditionally": True,
        "tracks": [{"kind": "video", "clips": [{"asset": world.ids["b"], "in": 0, "out": 10}]}],
    }
    edit_plan.apply_plan(world.media, world.store, plan)
    assert [r.id for r in world.store.load_timeline(NAME).redactions] == ["r1"]


# --- which clips and which output spans ---------------------------------------------------------------------------


def test_a_redaction_covers_every_clip_that_shows_the_span_and_follows_cuts():
    r = Redaction("r", "a", 10.0, 20.0, "mute")
    # the recording `a` is used twice, the second time after a 5 s clip of `b`; only 15..30 of it in the second use
    p = project(("a", 0, 12), ("b", 0, 5), ("a", 15, 30), redactions_=[r])
    assert redactions.audio_spans(p) == {"mute": [(10.0, 12.0), (17.0, 22.0)]}  # 10..12 of use one; 15..20 of use two
    assert redactions.silent_spans(p) == [(10.0, 12.0), (17.0, 22.0)]
    b_clip = p.tracks[0].clips[1]
    assert redactions.windows(p, b_clip, ("mute",)) == []  # another recording is not touched


def test_spans_that_touch_are_merged_and_each_kind_is_kept_apart():
    p = project(
        ("a", 0, 30),
        redactions_=[
            Redaction("r1", "a", 1, 3, "mute"),
            Redaction("r2", "a", 3, 4, "mute"),
            Redaction("r3", "a", 8, 9, "bleep"),
        ],
    )
    assert redactions.audio_spans(p) == {"mute": [(1.0, 4.0)], "bleep": [(8.0, 9.0)]}


def test_single_clip_exports_carry_the_redactions():
    p = project(("a", 5, 30), redactions_=[Redaction("r", "a", 10.0, 12.0, "blur", (0, 0, 1, 1))])
    single = _single_clip(p.tracks[0].clips[0], None, p.redactions)
    assert single.redactions == p.redactions
    assert _single_clip(p.tracks[0].clips[0]).redactions == ()


# --- the filter graph ---------------------------------------------------------------------------------------------


def graph(p, **kw):
    infos = {c.source: INFO for t in p.tracks for c in t.clips if c.kind == "media"}
    return render.build_plan(p, infos, 640, 360, **kw).graph


def test_a_project_without_redactions_has_the_graph_it_always_had():
    plain = project(("a", 0, 30))
    assert "split" not in graph(plain) and "drawbox" not in graph(plain) and "volume=0:enable" not in graph(plain)
    with_one = project(("a", 0, 30), redactions_=[Redaction("r", "b", 1, 2, "blur", (0, 0, 1, 1))])
    assert graph(with_one) == graph(plain)  # another recording's redaction changes nothing


def test_a_blur_is_drawn_on_the_source_frame_for_the_overlap_in_clip_time():
    p = project(("a", 10, 30), redactions_=[Redaction("r", "a", 5.0, 12.0, "blur", (0.1, 0.2, 0.5, 0.25))])
    g = graph(p)
    # 10..12 of the source is 0..2 of the clip; region 64,72 .. 320x90 px of the 640x360 frame, before crop and fit
    assert "split=2[rm0a0][rm0b0]" in g
    assert "crop=320:90:64:72" in g
    assert "overlay=64:72:enable='between(t,0.000,2.000)'" in g
    assert g.index("overlay=64:72") < g.index("pad=640:360")  # drawn before the clip is fitted


def test_a_box_is_a_filled_rectangle_and_a_mute_and_bleep_act_on_the_mix():
    p = project(
        ("a", 0, 30),
        redactions_=[
            Redaction("r1", "a", 1.0, 2.0, "box", (0.0, 0.0, 0.5, 0.5)),
            Redaction("r2", "a", 3.0, 4.0, "mute"),
            Redaction("r3", "a", 6.0, 7.0, "bleep"),
        ],
    )
    g = graph(p)
    assert "drawbox=x=0:y=0:w=320:h=180:color=black:t=fill:enable='between(t,1.000,2.000)'" in g
    assert "volume=0:enable='between(t,3.000,4.000)+between(t,6.000,7.000)'" in g
    assert "sine=f=1000" in g and "between(t,6.000,7.000)" in g.split("sine=")[1]


def test_audio_false_skips_the_sound_redactions():
    p = project(("a", 0, 30), redactions_=[Redaction("r", "a", 1.0, 2.0, "mute")])
    assert "volume=0:enable" not in graph(p, audio=False)


# --- captions -----------------------------------------------------------------------------------------------------


def test_no_captions_for_words_spoken_over_a_mute_or_bleep():
    p = project(
        ("a", 0, 30), redactions_=[Redaction("r", "a", 4.0, 6.0, "mute"), Redaction("s", "a", 9.0, 10.0, "bleep")]
    )
    words = [(1.0, 1.5, "keep"), (4.2, 4.6, "secret"), (5.5, 6.5, "edge"), (7.0, 7.5, "also"), (9.2, 9.6, "token")]
    doc = document_from_words("a", words)
    [kept], report = captions.collect(p, captions.request("classic"), lambda asset: doc)
    assert [w.text for w in kept] == ["keep", "also"]
    assert report["words"] == 2
    blur_only = project(("a", 0, 30), redactions_=[Redaction("r", "a", 4.0, 6.0, "blur", (0, 0, 1, 1))])
    [everything], _ = captions.collect(blur_only, captions.request("classic"), lambda asset: doc)
    assert len(everything) == 5  # a picture redaction does not touch the words


# --- from confirmed findings --------------------------------------------------------------------------------------


def _finding(fid, source, status, start, end, earliest=None):
    return {
        "id": fid,
        "source": source,
        "status": status,
        "start": start,
        "end": end,
        "earliest_start": start if earliest is None else earliest,
    }


def test_only_confirmed_findings_become_padded_redaction_ops():
    doc = {
        "asset": "a_0123456789abcdef",
        "findings": [
            _finding("f_aaaa", "screen", "confirmed", 30.0, 90.0, earliest=20.0),
            _finding("f_bbbb", "speech", "confirmed", 12.0, 14.0),
            _finding("f_cccc", "screen", "flagged", 40.0, 50.0),
            _finding("f_dddd", "speech", "dismissed", 60.0, 61.0),
            _finding("f_eeee", "speech", "confirmed", 0.4, 1.0),
        ],
    }
    out = redactions.from_findings(
        doc, pad=1.0, spoken="bleep", screen_kind="box", region={"x": 0, "y": 0.5, "w": 1, "h": 0.5}
    )
    assert [o["id"] for o in out] == ["red_aaaa", "red_bbbb", "red_eeee"]
    screen, speech, early = out
    assert (screen["kind"], screen["start"], screen["end"]) == ("box", 19.0, 91.0)  # from the earlier sampled frame
    assert screen["region"] == {"x": 0, "y": 0.5, "w": 1, "h": 0.5}
    assert (speech["kind"], speech["start"], speech["end"]) == ("bleep", 11.0, 15.0)
    assert early["start"] == 0.0  # never below zero
    whole = redactions.from_findings(doc)[0]
    assert whole["kind"] == "blur" and whole["region"] == {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}
    with pytest.raises(tops.RuleViolation):
        redactions.from_findings(doc, pad=-1)
    with pytest.raises(tops.RuleViolation):
        redactions.from_findings(doc, spoken="delete")


def test_the_ops_made_from_findings_apply(world):
    seed(world)
    doc = {
        "asset": world.ids["a"],
        "findings": [
            _finding("f_aaaa", "screen", "confirmed", 5.0, 8.0),
            _finding("f_bbbb", "speech", "confirmed", 12.0, 13.0),
        ],
    }
    ops(world, *redactions.from_findings(doc))
    assert [(r["kind"], r["start"], r["end"]) for r in view(world)] == [("blur", 4.0, 9.0), ("mute", 11.0, 14.0)]
