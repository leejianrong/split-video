"""A separate camera file linked to a recording with an offset (SPL-170): the offset maths, the audio estimate, and
the camera track following every cut of the main clip, on both stores."""

import wave
from dataclasses import replace

import numpy as np
import pytest
from test_edit_plan import World

from split_video import assets, camera_link, edit_ops, linked_tracks, project, timeline
from split_video.errors import RevisionConflictError
from split_video.local_media_store import LocalMediaStore
from split_video.store import SavedSegment
from split_video.timeline import CameraLink, TimelineError

VIDEO = "a.mp4"  # 300 s
LINK_OFFSET = 10.0  # b.mp4 (120 s) started 10 s after a.mp4


@pytest.fixture(params=["memory", "local"])
def world(request, tmp_path):
    return World(request.param, tmp_path)


def three_segments(w):
    segments = [SavedSegment(0, 100), SavedSegment(100, 200), SavedSegment(200, 300)]
    project.save_segments(w.store, VIDEO, segments, media=w.media)


def link(w, offset=LINK_OFFSET, **kwargs):
    return camera_link.link_camera(w.store, w.media, VIDEO, w.ids["b"], offset=offset, **kwargs)


def cam_clips(w):
    t = project.video_timeline(w.store, w.media, VIDEO)
    track = next(t for t in t.tracks if linked_tracks.is_link_track(t))
    return [(c.in_point, c.out_point, c.start) for c in track.clips]


def ops(w, *items, base=None):
    doc = {"schema_version": 1, "ops": list(items)}
    target = project.video_ops_target(w.store, w.media, VIDEO)
    return edit_ops.apply_ops(w.media, w.store, doc, target=target, base_revision=base)


def main_ids(w):
    return [c.id for c in project.video_timeline(w.store, w.media, VIDEO).tracks[0].clips]


# --- the maths ---------------------------------------------------------------------------------------------------------


def test_mirrored_range_maps_primary_time_to_camera_time():
    lk = CameraLink("l", "p", "c", "c.mp4", offset=10.0, camera_duration=120.0)
    clip = timeline.Clip(id="x", source="p", in_point=50.0, out_point=80.0, start=7.0)
    assert linked_tracks.mirrored_range(lk, clip) == (40.0, 70.0, 7.0)
    before = timeline.Clip(id="x", source="p", in_point=0.0, out_point=30.0, start=0.0)
    assert linked_tracks.mirrored_range(lk, before) == (0.0, 20.0, 10.0)  # the camera starts 10 s in
    after = timeline.Clip(id="x", source="p", in_point=100.0, out_point=200.0, start=0.0)
    assert linked_tracks.mirrored_range(lk, after) == (90.0, 120.0, 0.0)  # and ends before the clip does
    assert linked_tracks.mirrored_range(lk, replace(after, in_point=140.0, out_point=150.0)) is None
    early = replace(lk, offset=-5.0)  # the camera started first: its first 5 s are before the recording
    assert linked_tracks.mirrored_range(early, before) == (5.0, 35.0, 0.0)


# --- estimating the offset from sound ---------------------------------------------------------------------------------


def noise(seconds, seed, rate=4000):
    return np.random.default_rng(seed).standard_normal(int(seconds * rate)).astype(np.float32)


@pytest.mark.parametrize("shift", [2.5, 0.0, -1.25])
def test_correlate_finds_the_known_offset(shift):
    rate = 4000
    base = noise(30, 1)
    if shift >= 0:
        primary, cam = base, base[int(shift * rate) :]
    else:  # the camera started before the primary: it has extra sound at its start
        primary, cam = base[int(-shift * rate) :], base
    offset, confidence = camera_link.correlate(primary, cam, rate)
    assert offset == pytest.approx(shift, abs=0.001)
    assert confidence > 0.9


def test_correlate_survives_noise_and_a_different_level():
    rate = 4000
    base = noise(40, 2)
    cam = 0.3 * base[3 * rate :] + 0.5 * noise(37, 3)
    offset, confidence = camera_link.correlate(base, cam, rate)
    assert offset == pytest.approx(3.0, abs=0.001) and confidence > 0.5


def test_unrelated_sound_has_low_confidence():
    _, confidence = camera_link.correlate(noise(30, 4), noise(30, 5), 4000)
    assert confidence < camera_link.MIN_CONFIDENCE


def test_correlate_refuses_silence_and_tiny_clips():
    with pytest.raises(camera_link.CameraLinkError, match="silent"):
        camera_link.correlate(np.zeros(40000, np.float32), noise(10, 1), 4000)
    with pytest.raises(camera_link.CameraLinkError, match="second"):
        camera_link.correlate(noise(0.5, 1), noise(10, 1), 4000)


def write_wav(path, samples, rate=8000):
    pcm = (np.clip(samples, -1, 1) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(rate)
        f.writeframes(pcm.tobytes())


def test_estimate_offset_from_real_files_through_ffmpeg(tmp_path):
    rate = 8000
    base = np.clip(noise(20, 7, rate) * 0.2, -1, 1)
    write_wav(tmp_path / "main.wav", base, rate)
    write_wav(tmp_path / "cam.wav", base[int(3.0 * rate) :], rate)
    media = LocalMediaStore(tmp_path)
    main, cam = assets.register_path(media, "main.wav"), assets.register_path(media, "cam.wav")
    found = camera_link.estimate_offset(media, main.id, cam.id)
    assert found["offset"] == pytest.approx(3.0, abs=0.01) and found["confidence"] > 0.9
    assert found["primary"] == main.id and found["camera"] == cam.id
    assert camera_link.estimate_video_offset(media, "main.wav", cam.id) == found


def test_estimate_needs_audio(world):
    with pytest.raises(camera_link.CameraLinkError, match="no audio"):
        camera_link.estimate_offset(world.media, world.ids["a"], world.ids["c"])  # c.mp4 has no audio


# --- the link and its track ----------------------------------------------------------------------------------------------


def test_linking_adds_a_camera_clip_for_each_primary_clip_the_camera_covers(world):
    three_segments(world)
    doc = link(world)
    assert doc["links"] == [
        {
            "id": doc["link"]["id"],
            "primary": world.ids["a"],
            "camera": world.ids["b"],
            "offset": 10.0,
            "camera_duration": 120.0,
            "track": "link-" + doc["link"]["id"],
        }
    ]
    # b.mp4 covers primary 10..130 s: the first segment from 10, the second until 130, the third not at all.
    assert cam_clips(world) == [(0.0, 90.0, 10.0), (90.0, 120.0, 100.0)]
    t = project.video_timeline(world.store, world.media, VIDEO)
    first = t.tracks[1].clips[0]
    assert (first.asset, first.muted, first.scale) == (world.ids["b"], True, linked_tracks.DEFAULT_SCALE)
    assert not t.tracks[1].magnetic


def test_cutting_the_main_clip_cuts_the_linked_one(world):
    three_segments(world)
    link(world)
    second = main_ids(world)[1]
    ops(world, {"op": "trim_clip", "clip": second, "in": 110, "out": 190})
    assert cam_clips(world) == [(0.0, 90.0, 10.0), (100.0, 120.0, 100.0)]  # camera 100..120 s <- primary 110..130 s
    ops(world, {"op": "trim_clip", "clip": main_ids(world)[0], "in": 20, "out": 60})
    assert cam_clips(world) == [(10.0, 50.0, 0.0), (100.0, 120.0, 40.0)]  # the later clip closed up behind it


def test_splitting_the_main_clip_splits_the_linked_one(world):
    three_segments(world)
    link(world)
    ops(world, {"op": "split_clip", "clip": main_ids(world)[0], "at": 40})
    assert cam_clips(world) == [(0.0, 30.0, 10.0), (30.0, 90.0, 40.0), (90.0, 120.0, 100.0)]


def test_removing_and_moving_main_clips_follow(world):
    three_segments(world)
    link(world)
    first, second, third = main_ids(world)
    ops(world, {"op": "move_clip", "clip": second, "to_index": 0})
    assert cam_clips(world) == [(90.0, 120.0, 0.0), (0.0, 90.0, 110.0)]
    ops(world, {"op": "remove_clip", "clip": second})
    assert cam_clips(world) == [(0.0, 90.0, 10.0)]
    ops(world, {"op": "remove_clip", "clip": first})
    assert cam_clips(world) == []  # nothing the camera covers is left
    assert main_ids(world) == [third]


def test_the_split_tools_carry_over_too(world):
    three_segments(world)
    link(world)
    project.save_segments(world.store, VIDEO, [SavedSegment(0, 50), SavedSegment(50, 300)], media=world.media)
    assert cam_clips(world) == [(0.0, 40.0, 10.0), (40.0, 120.0, 50.0)]


def test_edits_to_a_camera_clip_survive_the_next_cut(world):
    three_segments(world)
    link(world)
    t = project.video_timeline(world.store, world.media, VIDEO)
    cam = t.tracks[1].clips[0]
    ops(world, {"op": "set_clip_properties", "clip": cam.id, "x": 0.2, "scale": 0.5, "muted": False})
    ops(world, {"op": "trim_clip", "clip": main_ids(world)[1], "in": 110})
    kept = project.video_timeline(world.store, world.media, VIDEO).tracks[1].clips[0]
    assert (kept.id, kept.x, kept.scale, kept.muted) == (cam.id, 0.2, 0.5, False)


def test_a_locked_camera_track_is_left_alone(world):
    three_segments(world)
    doc = link(world)
    ops(world, {"op": "set_track_flags", "track": doc["links"][0]["track"], "locked": True})
    ops(world, {"op": "trim_clip", "clip": main_ids(world)[0], "out": 50})
    assert cam_clips(world) == [(0.0, 90.0, 10.0), (90.0, 120.0, 100.0)]


def test_changing_the_offset_resyncs_and_unlinking_removes_the_track(world):
    three_segments(world)
    doc = link(world)
    link_id = doc["link"]["id"]
    after = camera_link.set_link_offset(world.store, world.media, VIDEO, link_id, 20.0)
    assert after["links"][0]["offset"] == 20.0 and after["revision"] == doc["revision"] + 1
    assert cam_clips(world) == [(0.0, 80.0, 20.0), (80.0, 120.0, 100.0)]
    gone = camera_link.unlink_camera(world.store, world.media, VIDEO, link_id)
    assert gone["links"] == []
    t = project.video_timeline(world.store, world.media, VIDEO)
    assert len(t.tracks) == 1 and not t.links


def test_undo_restores_the_camera_clips_with_the_cut(world):
    three_segments(world)
    link(world)
    before = cam_clips(world)
    ops(world, {"op": "trim_clip", "clip": main_ids(world)[0], "out": 50})
    assert cam_clips(world) != before
    world.store.step_history("split", VIDEO, "undo")
    assert cam_clips(world) == before


def test_link_refusals(world):
    three_segments(world)
    link(world)
    with pytest.raises(TimelineError, match="already linked"):
        link(world)
    with pytest.raises(TimelineError, match="itself"):
        camera_link.link_camera(world.store, world.media, VIDEO, world.ids["a"], offset=0)
    with pytest.raises(TimelineError, match="not both"):
        camera_link.link_camera(world.store, world.media, VIDEO, world.ids["c"], offset=1, estimate=True)
    with pytest.raises(TimelineError, match="number of seconds"):
        camera_link.link_camera(world.store, world.media, VIDEO, world.ids["c"], offset=float("nan"))
    with pytest.raises(TimelineError, match="no camera link"):
        camera_link.set_link_offset(world.store, world.media, VIDEO, "nope", 1.0)
    with pytest.raises(TimelineError, match="no camera link"):
        camera_link.unlink_camera(world.store, world.media, VIDEO, "nope")


def test_estimate_below_the_confidence_floor_is_refused(world, monkeypatch):
    three_segments(world)
    monkeypatch.setattr(
        camera_link,
        "estimate_offset",
        lambda media, primary, cam: {"primary": primary, "camera": cam, "offset": 4.0, "confidence": 0.1},
    )
    with pytest.raises(camera_link.CameraLinkError, match="barely matches"):
        link(world, offset=None, estimate=True)
    assert camera_link.list_links(world.store, world.media, VIDEO)["links"] == []


def test_estimate_true_uses_the_measured_offset(world, monkeypatch):
    three_segments(world)
    found = {"primary": world.ids["a"], "camera": world.ids["b"], "offset": 4.5, "confidence": 0.95}
    monkeypatch.setattr(camera_link, "estimate_offset", lambda media, primary, cam: found)
    doc = link(world, offset=None, estimate=True)
    assert doc["link"]["offset"] == 4.5 and doc["estimate"] == found


def test_writes_carry_revisions(world):
    three_segments(world)
    current = camera_link.list_links(world.store, world.media, VIDEO)["revision"]
    with pytest.raises(RevisionConflictError):
        link(world, base_revision=current - 1)
    assert camera_link.list_links(world.store, world.media, VIDEO)["links"] == []
    doc = link(world, base_revision=current)
    assert doc["revision"] == current + 1


def test_linking_an_unsaved_recording_saves_it_as_one_clip(world):
    doc = link(world)
    assert doc["revision"] == 1
    assert cam_clips(world) == [(0.0, 120.0, 10.0)]


# --- the project file ----------------------------------------------------------------------------------------------------


def test_the_link_is_stored_in_the_project_file(world):
    three_segments(world)
    link(world)
    stored = world.store.load_video_timeline(VIDEO).value
    data = timeline.to_dict(stored)
    assert data["version"] == timeline.FORMAT_VERSION
    assert data["links"][0]["offset"] == 10.0 and data["links"][0]["camera"] == world.ids["b"]
    assert timeline.from_dict(data) == stored


def test_a_version_11_file_loads_without_links_and_is_stamped_current():
    old = timeline.to_dict(timeline.empty_project())
    old["version"] = 11
    migrated = timeline.migrate(old)
    assert migrated["version"] == timeline.FORMAT_VERSION
    assert timeline.from_dict(old).links == ()
