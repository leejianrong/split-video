"""Linked clips (SPL-197, SPL-198): detach_audio, link_clips / unlink_clips, and the edits carried over to a group."""

from dataclasses import replace

import pytest

from split_video import clip_links, timeline, timeline_ops
from split_video.timeline import Clip, Project, Track


def clip(cid, start=0.0, in_point=0.0, out_point=10.0, **kw):
    return Clip(
        id=cid, source="a.mp4", asset="a_" + "0" * 16, in_point=in_point, out_point=out_point, start=start, **kw
    )


def project(*main_ids, locked_audio=False):
    """A main track of 10 s clips back to back, and an empty audio track `au`."""
    clips = tuple(clip(c, start=10.0 * n) for n, c in enumerate(main_ids))
    return Project(
        tracks=(
            Track(id="main", kind="video", clips=clips),
            Track(id="au", kind="audio", magnetic=False, locked=locked_audio),
        )
    )


def by_id(p, cid):
    return timeline_ops.find_clip_in(p, cid)


def detached(*ids):
    p = project(*ids)
    for i in ids:
        p, _ = clip_links.detach_audio(p, i, audio_clip_id="s" + i)
    return p


def geometry(p, cid):
    c = by_id(p, cid)
    return (c.start, c.in_point, c.out_point)


# --- the file format -------------------------------------------------------------------------------------------------


def test_link_is_saved_and_an_older_file_loads_unlinked():
    p = detached("v1", "v2")
    data = timeline.to_dict(p)
    assert data["version"] == timeline.FORMAT_VERSION
    saved = [c for t in data["tracks"] for c in t["clips"] if "link" in c]
    assert {c["id"] for c in saved} == {"v1", "v2", "sv1", "sv2"}
    assert timeline.from_dict(data) == p
    old = {
        "version": timeline.FORMAT_VERSION - 1,
        "tracks": [{"id": "m", "kind": "video", "clips": [{"id": "c", "source": "a.mp4", "in": 0, "out": 5}]}],
    }
    loaded = timeline.from_dict(old)
    assert loaded.tracks[0].clips[0].link == "" and timeline.to_dict(loaded)["version"] == timeline.FORMAT_VERSION
    assert all("link" not in c for t in timeline.to_dict(loaded)["tracks"] for c in t["clips"])


# --- detach_audio ----------------------------------------------------------------------------------------------------


def test_detach_audio_makes_a_linked_sound_clip_and_silences_the_picture():
    p = project("v1", "v2")
    p = timeline_ops.set_clip_properties(p, "v2", gain=1.5, fade_in=1.0, speed=2.0)
    p, sound = clip_links.detach_audio(p, "v2", audio_clip_id="s2")
    picture = by_id(p, "v2")
    assert sound.id == "s2" and timeline_ops.find_clip(p, "s2")[0].kind == "audio"
    assert (sound.in_point, sound.out_point, sound.start, sound.speed, sound.gain) == (0.0, 10.0, 10.0, 2.0, 1.5)
    assert sound.fade_in == 1.0 and sound.transition == "cut" and sound.label == ""
    assert picture.gain == 0.0 and picture.speed == 2.0
    assert picture.link and picture.link == sound.link
    assert by_id(p, "v1").link == ""


def test_detach_audio_moves_volume_keyframes_and_ducking_to_the_sound():
    p = project("v1")
    p = timeline_ops.set_keyframes(p, "v1", "volume", [{"at": 0, "value": 1}, {"at": 5, "value": 0.2}])
    p = timeline_ops.set_keyframes(p, "v1", "scale", [{"at": 0, "value": 1}, {"at": 5, "value": 2}])
    p, sound = clip_links.detach_audio(p, "v1", audio_clip_id="s1")
    assert {k[0] for k in sound.keyframes} == {"volume"}
    assert {k[0] for k in by_id(p, "v1").keyframes} == {"scale"}


def test_detach_audio_reuses_a_free_lane_of_linked_sound_and_adds_one_when_it_is_busy():
    p = detached("v1", "v2")
    assert [t.id for t in p.tracks if t.kind == "audio"] == [
        "au"
    ]  # the first sound found the empty lane, the second shared it
    assert timeline_ops.find_clip(p, "sv2")[0].id == "au"
    p = project("v1")
    p = replace(p, tracks=(*p.tracks[:1], replace(p.tracks[1], clips=(clip("music", out_point=30.0),))))
    p, sound = clip_links.detach_audio(
        p, "v1", audio_clip_id="s1"
    )  # the lane holds music: unlinked clips are not shared
    assert timeline_ops.find_clip(p, "s1")[0].id != "au" and len([t for t in p.tracks if t.kind == "audio"]) == 2


@pytest.mark.parametrize(
    "setup, reason",
    [
        (lambda p: (p, "sv1"), "detach_not_video"),
        (
            lambda p: (
                replace(
                    p, tracks=(replace(p.tracks[0], clips=(replace(p.tracks[0].clips[0], kind="text"),)), p.tracks[1])
                ),
                "v1",
            ),
            "detach_not_media",
        ),
        (lambda p: (p, "v1"), "already_detached"),
    ],
)
def test_detach_audio_refusals(setup, reason):
    p, target = setup(detached("v1"))
    with pytest.raises(timeline_ops.RuleViolation) as caught:
        clip_links.detach_audio(p, target)
    assert caught.value.reason == reason


# --- link_clips / unlink_clips ---------------------------------------------------------------------------------------


def test_link_unlink_and_groups_merge():
    p = project("v1", "v2", "v3")
    p = clip_links.link_clips(p, ["v1", "v2"])
    assert by_id(p, "v1").link == by_id(p, "v2").link != ""
    p = clip_links.link_clips(p, ["v2", "v3"])  # v2 brings v1 along
    assert {by_id(p, i).link for i in ("v1", "v2", "v3")} == {by_id(p, "v1").link}
    p = clip_links.unlink_clips(p, ["v3"])
    assert by_id(p, "v3").link == "" and by_id(p, "v1").link
    p = clip_links.unlink_clips(p, ["v1"])  # v2 is alone now, so it is unlinked too
    assert all(by_id(p, i).link == "" for i in ("v1", "v2", "v3"))


@pytest.mark.parametrize(
    "ids, reason",
    [(["v1"], "link_count"), (["v1", "v1"], "link_count"), ([f"v{n}" for n in range(1, 18)], "link_count")],
)
def test_link_clips_refuses_the_wrong_number_of_clips(ids, reason):
    p = project(*[f"v{n}" for n in range(1, 18)])
    with pytest.raises(timeline_ops.RuleViolation) as caught:
        clip_links.link_clips(p, ids)
    assert caught.value.reason == reason


def test_unlinking_clips_that_are_not_linked_is_refused():
    with pytest.raises(timeline_ops.RuleViolation) as caught:
        clip_links.unlink_clips(project("v1", "v2"), ["v1"])
    assert caught.value.reason == "not_linked"


# --- edits carried over ----------------------------------------------------------------------------------------------


def test_trimming_the_picture_trims_its_sound_and_the_clips_after_follow():
    p = detached("v1", "v2", "v3")
    p = timeline_ops.trim_clip(p, "v1", 60.0, out_point=7.0)  # 3 s off the end
    assert geometry(p, "sv1") == (0.0, 0.0, 7.0)
    assert geometry(p, "v2")[0] == geometry(p, "sv2")[0] == 7.0
    assert geometry(p, "v3")[0] == geometry(p, "sv3")[0] == 17.0


def test_trimming_the_start_of_the_picture_keeps_the_pair_in_step():
    p = detached("v1", "v2")
    p = timeline_ops.trim_clip(p, "v1", 60.0, in_point=2.0)
    assert geometry(p, "v1") == geometry(p, "sv1") == (0.0, 2.0, 10.0)
    assert geometry(p, "v2") == geometry(p, "sv2") == (8.0, 0.0, 10.0)


def test_trimming_the_sound_trims_the_picture_too():
    p = detached("v1", "v2")
    p = timeline_ops.trim_clip(p, "sv1", 60.0, in_point=2.0)
    assert (
        geometry(p, "v1") == geometry(p, "sv1") == (0.0, 2.0, 10.0)
    )  # the picture ripples, so the sound stays at 0 with it
    assert geometry(p, "v2") == geometry(p, "sv2") == (8.0, 0.0, 10.0)


def test_trimming_one_side_alone_is_a_j_or_l_cut_and_later_edits_keep_the_offset():
    p, _ = clip_links.detach_audio(project("v1", "v2"), "v1", audio_clip_id="sv1")
    p = timeline_ops.trim_clip(p, "sv1", 60.0, out_point=12.0, linked=False)  # sound runs 2 s past the picture
    assert geometry(p, "sv1") == (0.0, 0.0, 12.0) and geometry(p, "v1") == (0.0, 0.0, 10.0)
    assert by_id(p, "sv1").link == by_id(p, "v1").link != ""
    p = timeline_ops.trim_clip(p, "v1", 60.0, out_point=8.0)  # picture 2 s shorter: the sound follows by the same
    assert geometry(p, "sv1") == (0.0, 0.0, 10.0) and geometry(p, "v2")[0] == 8.0


def test_a_linked_trim_that_cannot_apply_to_the_partner_is_refused():
    p = detached("v1")
    p = timeline_ops.trim_clip(p, "sv1", 60.0, in_point=0.0, out_point=0.2, linked=False)
    with pytest.raises(timeline_ops.RuleViolation) as caught:
        timeline_ops.trim_clip(p, "v1", 60.0, out_point=5.0)  # the same 5 s off the 0.2 s sound
    assert caught.value.reason == "linked_range"


def test_moving_the_picture_moves_the_sound():
    p = detached("v1", "v2", "v3")
    p = timeline_ops.move_clip(p, "v3", 0)
    assert [by_id(p, i).start for i in ("v3", "v1", "v2")] == [0.0, 10.0, 20.0]
    assert [by_id(p, i).start for i in ("sv3", "sv1", "sv2")] == [0.0, 10.0, 20.0]


def test_placing_the_sound_alone_offsets_it_and_moving_the_picture_keeps_the_offset():
    p, _ = clip_links.detach_audio(project("v1", "v2"), "v2", audio_clip_id="sv2")
    p = timeline_ops.place_clip(
        p, "sv2", start=11.0
    )  # linked, but its picture is on the magnetic main track: only the sound moves
    assert by_id(p, "sv2").start == 11.0 and by_id(p, "v2").start == 10.0
    p = timeline_ops.move_clip(p, "v2", 0)
    assert by_id(p, "v2").start == 0.0 and by_id(p, "sv2").start == 1.0


def test_removing_the_picture_removes_the_sound_and_the_rest_closes_up():
    p = detached("v1", "v2", "v3")
    p = timeline_ops.remove_clip(p, "v2")
    assert [c.id for c in p.tracks[1].clips] == ["sv1", "sv3"]
    assert by_id(p, "v3").start == by_id(p, "sv3").start == 10.0
    assert by_id(p, "v1").link and by_id(p, "v3").link != by_id(p, "v1").link


def test_removing_one_side_alone_leaves_the_other():
    p = detached("v1", "v2")
    p = timeline_ops.remove_clip(p, "sv1", linked=False)
    assert [c.id for c in p.tracks[1].clips] == ["sv2"] and by_id(p, "v1").link == ""  # v1 is alone, so it is unlinked


def test_splitting_cuts_both_and_links_the_halves_pairwise():
    p = detached("v1", "v2")
    p, right = timeline_ops.split_clip(p, "v1", 4.0)
    sound_right = next(c for c in p.tracks[1].clips if c.start == 4.0)
    assert (sound_right.in_point, sound_right.out_point) == (4.0, 10.0) and geometry(p, "sv1") == (0.0, 0.0, 4.0)
    assert right.link == sound_right.link != "" and right.link != by_id(p, "v1").link
    assert by_id(p, "v1").link == by_id(p, "sv1").link != ""


def test_splitting_one_side_alone_leaves_the_other_whole():
    p = detached("v1")
    p, right = timeline_ops.split_clip(p, "v1", 4.0, linked=False)
    assert geometry(p, "sv1") == (0.0, 0.0, 10.0) and right.link == "" and by_id(p, "v1").link


def test_deleting_a_range_cuts_the_sound_and_shifts_the_sounds_after_it():
    p = detached("v1", "v2")
    p = timeline_ops.delete_range(p, 3.0, 5.0)
    assert [(c.start, c.end) for c in p.tracks[0].clips] == [(0.0, 3.0), (3.0, 8.0), (8.0, 18.0)]
    sounds = [(c.start, c.in_point, c.out_point) for c in p.tracks[1].clips]
    assert sounds == [(0.0, 0.0, 3.0), (3.0, 5.0, 10.0), (8.0, 0.0, 10.0)]
    ids = {c.link for c in p.tracks[0].clips}
    assert len(ids) == 3 and {c.link for c in p.tracks[1].clips} == ids


def test_deleting_a_range_leaves_unlinked_sound_alone():
    p = detached("v1", "v2")
    p = replace(
        p,
        tracks=(
            p.tracks[0],
            replace(p.tracks[1], clips=(*p.tracks[1].clips, clip("music", start=30.0, out_point=5.0))),
        ),
    )
    p = timeline_ops.delete_range(p, 3.0, 5.0)
    assert by_id(p, "music").start == 30.0


def test_a_locked_partner_track_refuses_the_edit():
    p = detached("v1")
    p = timeline_ops.set_track_flags(p, "au", locked=True)
    with pytest.raises(timeline_ops.RuleViolation) as caught:
        timeline_ops.trim_clip(p, "v1", 60.0, out_point=5.0)
    assert caught.value.reason == "track_locked"
    assert geometry(timeline_ops.trim_clip(p, "v1", 60.0, out_point=5.0, linked=False), "v1")[2] == 5.0


def test_cutting_source_ranges_cuts_the_sound_with_the_picture():
    p = detached("v1", "v2")
    p, removed, _ = timeline_ops.remove_source_ranges(p, "main", "a_" + "0" * 16, [(3.0, 5.0)])
    assert removed
    pictures = [(c.id, c.start, c.in_point, c.out_point, c.link) for c in p.tracks[0].clips]
    sounds = {c.link: (c.start, c.in_point, c.out_point) for c in p.tracks[1].clips}
    for _, start, i, o, link in pictures:
        assert sounds[link] == (start, i, o)
    assert (
        len(pictures) == 4 and len(sounds) == 4
    )  # v1 became two pieces, v2 too (every clip uses the same source range)


def test_cutting_source_ranges_is_refused_for_a_sound_that_was_offset():
    p = detached("v1")
    p = timeline_ops.trim_clip(p, "sv1", 60.0, out_point=12.0, linked=False)
    with pytest.raises(timeline_ops.RuleViolation) as caught:
        timeline_ops.remove_source_ranges(p, "main", "a_" + "0" * 16, [(3.0, 5.0)])
    assert caught.value.reason == "linked_cut"
    unlinked = clip_links.unlink_clips(p, ["sv1"])
    assert timeline_ops.remove_source_ranges(unlinked, "main", "a_" + "0" * 16, [(3.0, 5.0)])[1]
