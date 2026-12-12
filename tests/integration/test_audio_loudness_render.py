"""Loudness normalisation and music ducking (SPL-90), with real ffmpeg and generated audio: a project with a loudness
target renders to that integrated loudness (measured with ffmpeg's ebur128) whatever level the source had, and a clip
with `duck` is quieter while the main track speaks than while it is silent."""

import re
import shutil
import subprocess

import numpy as np
import pytest

from split_video import assets, timeline_service
from split_video.local_media_store import LocalMediaStore
from split_video.local_store import LocalProjectStore

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")

RATE = 16000
LENGTH = 8
SPEECH_END = 4  # the "speech" in the main track runs to here, then it is silent


def _ffmpeg(*args):
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", *args], check=True, timeout=120)


def _video(path, audio_filter):
    """A video with a 300 Hz tone as sound, shaped by `audio_filter`."""
    _ffmpeg(
        "-f", "lavfi", "-i", f"color=c=gray:size=160x90:rate=10:duration={LENGTH}",
        "-f", "lavfi", "-i", f"sine=frequency=300:sample_rate={RATE}:duration={LENGTH}",
        "-af", audio_filter, "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac",
        "-shortest", str(path),
    )  # fmt: skip


def _noise_video(path, amplitude):
    _ffmpeg(
        "-f", "lavfi", "-i", f"color=c=gray:size=160x90:rate=10:duration={LENGTH}",
        "-f", "lavfi", "-i", f"anoisesrc=color=pink:amplitude={amplitude}:sample_rate={RATE}:duration={LENGTH}",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path),
    )  # fmt: skip


def _lufs(path) -> float:
    done = subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-i", str(path), "-af", "ebur128=peak=true", "-f", "null", "-"],
        check=False, capture_output=True, text=True, timeout=120,
    )  # fmt: skip
    summary = done.stderr[done.stderr.rindex("Integrated loudness") :]
    return float(re.search(r"I:\s+(-?[\d.]+) LUFS", summary).group(1))


def _band_rms(path, at, width, band="bandpass=f=880:width_type=h:w=60"):
    """RMS (0..1) of the sound in the `width` seconds from `at`, after `band`, which keeps the music (880 Hz) and rejects the speech (300 Hz)."""
    out = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{at}", "-t", f"{width}", "-i", str(path), "-af", band,
         "-f", "s16le", "-ac", "1", "-ar", str(RATE), "-"],
        capture_output=True, check=True, timeout=60,
    )  # fmt: skip
    samples = np.frombuffer(out.stdout, dtype="<i2").astype(float) / 32768
    return float(np.sqrt((samples**2).mean()))


def _render(media, store, name, tmp_path):
    project = timeline_service.load_existing(store, name, media)
    used = timeline_service.run_render(project, media, f"{name}.mp4", width=160, height=90)
    return tmp_path / f"{name}.mp4", used


@pytest.fixture
def world(tmp_path):
    _noise_video(tmp_path / "quiet.mp4", 0.02)
    _noise_video(tmp_path / "loud.mp4", 0.4)
    _video(tmp_path / "speech.mp4", f"volume=2.5,volume=enable='gt(t,{SPEECH_END})':volume=0")
    _ffmpeg(
        "-f", "lavfi", "-i", f"sine=frequency=880:sample_rate={RATE}:duration={LENGTH}", "-af", "volume=1.5",
        str(tmp_path / "music.wav"),
    )  # fmt: skip
    media, store = LocalMediaStore(tmp_path), LocalProjectStore(tmp_path)
    ids = {n: assets.register_path(media, f).id for n, f in (
        ("quiet", "quiet.mp4"), ("loud", "loud.mp4"), ("speech", "speech.mp4"), ("music", "music.wav"))}  # fmt: skip
    return tmp_path, media, store, ids


@pytest.mark.parametrize("source", ["quiet", "loud"])
@pytest.mark.parametrize("target", [-16.0, -30.0])
def test_the_export_hits_the_loudness_target_whatever_the_source_level(world, source, target):
    tmp_path, media, store, ids = world
    timeline_service.create_project(store, "norm")
    timeline_service.add_clip(store, media, "norm", asset=ids[source])
    plain, _ = _render(media, store, "norm", tmp_path)
    before = _lufs(plain)
    assert abs(before - target) > 3, before  # the source is not already there

    timeline_service.set_loudness(store, "norm", target, media)
    out, used = _render(media, store, "norm", tmp_path)

    assert abs(_lufs(out) - target) <= 1.0, (target, _lufs(out))
    assert used["loudness"]["target"] == target
    assert used["loudness"]["measured"] == pytest.approx(before, abs=1.0)


def test_without_a_target_the_levels_are_untouched(world):
    tmp_path, media, store, ids = world
    timeline_service.create_project(store, "none")
    timeline_service.add_clip(store, media, "none", asset=ids["quiet"])
    out, used = _render(media, store, "none", tmp_path)
    assert "loudness" not in used
    assert _lufs(out) < -30


def test_a_silent_mix_is_left_alone_with_a_warning(world):
    tmp_path, media, store, ids = world
    timeline_service.create_project(store, "mute")
    timeline_service.add_clip(store, media, "mute", asset=ids["quiet"])
    clip = store.load_timeline("mute").tracks[0].clips[0].id
    timeline_service.set_clip_properties(store, "mute", clip, media=media, muted=True)
    timeline_service.set_loudness(store, "mute", -16.0, media)
    _, used = _render(media, store, "mute", tmp_path)
    assert used["loudness"]["measured"] is None
    assert [w["code"] for w in used["warnings"]] == ["render.loudness_silent"]


def _with_music(world, name, duck):
    tmp_path, media, store, ids = world
    timeline_service.create_project(store, name)
    timeline_service.add_clip(store, media, name, asset=ids["speech"])
    timeline_service.add_track(store, name, "audio", media)
    track = store.load_timeline(name).tracks[1].id
    timeline_service.add_clip(store, media, name, asset=ids["music"], track_id=track, start=0)
    if duck:
        clip = store.load_timeline(name).tracks[1].clips[0].id
        timeline_service.set_clip_properties(store, name, clip, media=media, duck=duck)
    return _render(media, store, name, tmp_path)[0]


def _music_levels(path):
    """The music's RMS while the main track speaks and while it is silent (away from the ramps)."""
    return _band_rms(path, 1.0, 2.5), _band_rms(path, SPEECH_END + 1.5, 2.0)


def test_music_without_ducking_is_as_loud_under_speech_as_after_it(world):
    under, after = _music_levels(_with_music(world, "flat", 0))
    assert under == pytest.approx(after, rel=0.15)


def test_ducked_music_dips_while_speech_is_present_and_comes_back(world):
    flat_under, flat_after = _music_levels(_with_music(world, "flat", 0))
    under, after = _music_levels(_with_music(world, "ducked", 12))
    assert under < 0.5 * flat_under, (under, flat_under)  # at least 6 dB down under speech
    assert after == pytest.approx(flat_after, rel=0.15)  # back to full once the speech stops
    assert under < 0.5 * after


def test_deeper_ducking_lowers_the_music_further(world):
    shallow, _ = _music_levels(_with_music(world, "shallow", 6))
    deep, _ = _music_levels(_with_music(world, "deep", 15))
    assert deep < shallow * 0.8, (deep, shallow)
