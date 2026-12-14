"""Clip speed renders for real (SPL-121), with ffmpeg: the output lasts (out - in) / speed, the pitch of the sound is
kept, a main-track clip pushes the next one, and an old (version 12) timeline file still renders."""

import json
import shutil
import subprocess

import numpy as np
import pytest

from split_video import assets, timeline, timeline_service
from split_video.local_media_store import LocalMediaStore
from split_video.local_store import LocalProjectStore

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")

RATE = 16000
LENGTH = 8
TONE_HZ = 440


def _ffmpeg(*args):
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", *args], check=True, timeout=120)


def _duration(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)],
        capture_output=True, text=True, check=True, timeout=60, stdin=subprocess.DEVNULL,
    )  # fmt: skip
    return float(json.loads(out.stdout)["format"]["duration"])


def _dominant_hz(path):
    """The strongest frequency of the first seconds of the sound."""
    out = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-ss", "0.5", "-t", "2", "-i", str(path), "-f", "s16le", "-ac", "1",
         "-ar", str(RATE), "-"],
        capture_output=True, check=True, timeout=60,
    )  # fmt: skip
    samples = np.frombuffer(out.stdout, dtype="<i2").astype(float)
    spectrum = np.abs(np.fft.rfft(samples * np.hanning(len(samples))))
    return float(np.argmax(spectrum) * RATE / len(samples))


@pytest.fixture
def stores(tmp_path):
    _ffmpeg(
        "-f", "lavfi", "-i", f"testsrc=size=320x180:rate=25:duration={LENGTH}",
        "-f", "lavfi", "-i", f"sine=frequency={TONE_HZ}:sample_rate={RATE}:duration={LENGTH}",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
        str(tmp_path / "tone.mp4"),
    )  # fmt: skip
    media, store = LocalMediaStore(tmp_path), LocalProjectStore(tmp_path)
    return tmp_path, media, store, assets.register_path(media, "tone.mp4").id


def _render(media, store, name, tmp_path):
    project = timeline_service.load_existing(store, name, media)
    timeline_service.run_render(project, media, f"{name}.mp4", width=320, height=180)
    return tmp_path / f"{name}.mp4"


@pytest.mark.parametrize("speed", [2.0, 4.0, 0.5, 0.25])
def test_the_output_lasts_the_source_span_over_the_speed_and_the_pitch_is_kept(stores, speed):
    tmp_path, media, store, asset = stores
    name = f"s{speed}".replace(".", "_")
    timeline_service.create_project(store, name)
    timeline_service.add_clip(store, media, name, asset=asset, in_point=0, out_point=6 if speed >= 1 else 2)
    clip = store.load_timeline(name).tracks[0].clips[0]
    timeline_service.set_clip_properties(store, name, clip.id, media=media, speed=speed)
    out = _render(media, store, name, tmp_path)

    assert _duration(out) == pytest.approx(clip.source_span / speed, abs=0.25)
    assert _dominant_hz(out) == pytest.approx(TONE_HZ, abs=25)  # atempo, not a resample: the tone does not move


def test_a_sped_up_clip_moves_the_next_one_up(stores):
    tmp_path, media, store, asset = stores
    timeline_service.create_project(store, "two")
    timeline_service.add_clip(store, media, "two", asset=asset, in_point=0, out_point=8)
    timeline_service.add_clip(store, media, "two", asset=asset, in_point=0, out_point=4)
    first = store.load_timeline("two").tracks[0].clips[0]
    timeline_service.set_clip_properties(store, "two", first.id, media=media, speed=2.0)
    project = store.load_timeline("two")
    assert [(c.start, c.duration) for c in project.tracks[0].clips] == [(0.0, 4.0), (4.0, 4.0)]
    assert _duration(_render(media, store, "two", tmp_path)) == pytest.approx(8.0, abs=0.3)


def test_an_old_version_12_timeline_file_loads_and_renders(stores):
    tmp_path, media, store, asset = stores
    timeline_service.create_project(store, "old")
    timeline_service.add_clip(store, media, "old", asset=asset, in_point=0, out_point=3)
    data = timeline.to_dict(store.load_timeline("old"))
    assert "speed" not in data["tracks"][0]["clips"][0]
    data["version"] = 12
    assert timeline.from_dict(data).tracks[0].clips[0].speed == 1.0
    assert _duration(_render(media, store, "old", tmp_path)) == pytest.approx(3.0, abs=0.3)
