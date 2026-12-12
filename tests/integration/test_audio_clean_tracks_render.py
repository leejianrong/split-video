"""Noise reduction per clip and separate audio tracks (SPL-162, SPL-163), with real ffmpeg and generated audio: a noisy
clip renders with a lower noise floor when `denoise` is set (and untouched when it is not), and a recording with three
audio streams (game, microphone, music, as OBS writes them) plays the chosen streams or all of them mixed."""

import shutil
import subprocess

import numpy as np
import pytest

from split_video import assets, library, preview_range, timeline_service
from split_video.local_media_store import LocalMediaStore
from split_video.local_store import LocalProjectStore

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")

RATE = 16000
LENGTH = 6
TONES = {1: 300, 2: 700, 3: 1500}  # game, microphone, music


def _ffmpeg(*args):
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", *args], check=True, timeout=120)


def _band_rms(path, at, width, centre=None, whole=False):
    """RMS (0..1) of the sound in the `width` seconds from `at`; with `centre` only the narrow band around that frequency."""
    band = [] if whole else ["-af", f"bandpass=f={centre}:width_type=h:w={centre * 0.15:.0f}"]
    out = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{at}", "-t", f"{width}", "-i", str(path), *band,
         "-f", "s16le", "-ac", "1", "-ar", str(RATE), "-"],
        capture_output=True, check=True, timeout=60,
    )  # fmt: skip
    samples = np.frombuffer(out.stdout, dtype="<i2").astype(float) / 32768
    return float(np.sqrt((samples**2).mean()))


@pytest.fixture
def world(tmp_path):
    # Three audio streams, titled like OBS's tracks.
    inputs = ["-f", "lavfi", "-i", f"color=c=gray:size=160x90:rate=10:duration={LENGTH}"]
    for hz in TONES.values():
        inputs += ["-f", "lavfi", "-i", f"sine=frequency={hz}:sample_rate={RATE}:duration={LENGTH},volume=4"]
    maps = ["-map", "0:v", "-map", "1:a", "-map", "2:a", "-map", "3:a"]
    titles = []
    for n, title in enumerate(("Game", "Mic", "Music")):
        titles += [f"-metadata:s:a:{n}", f"title={title}"]
    _ffmpeg(*inputs, *maps, *titles, "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac",
            str(tmp_path / "obs.mkv"))  # fmt: skip
    # A noisy clip: 3 s of white noise alone, then a 440 Hz tone over the noise.
    _ffmpeg(
        "-f", "lavfi", "-i", f"color=c=gray:size=160x90:rate=10:duration={LENGTH}",
        "-f", "lavfi", "-i", f"anoisesrc=color=white:amplitude=0.03:sample_rate={RATE}:duration={LENGTH}",
        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate={RATE}:duration={LENGTH},volume=3,volume=enable='lt(t,3)':volume=0",
        "-filter_complex", "[1][2]amix=inputs=2:normalize=0[a]", "-map", "0:v", "-map", "[a]",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(tmp_path / "noisy.mp4"),
    )  # fmt: skip
    media, store = LocalMediaStore(tmp_path), LocalProjectStore(tmp_path)
    ids = {n: assets.register_path(media, f).id for n, f in (("obs", "obs.mkv"), ("noisy", "noisy.mp4"))}
    return tmp_path, media, store, ids


def _render(media, store, name, tmp_path):
    project = timeline_service.load_existing(store, name, media)
    timeline_service.run_render(project, media, f"{name}.mp4", width=160, height=90)
    return tmp_path / f"{name}.mp4"


def _project(world, name, asset, **properties):
    tmp_path, media, store, ids = world
    timeline_service.create_project(store, name)
    timeline_service.add_clip(store, media, name, asset=ids[asset])
    if properties:
        clip = store.load_timeline(name).tracks[0].clips[0].id
        timeline_service.set_clip_properties(store, name, clip, media=media, **properties)
    return tmp_path, media, store


def _levels(path):
    return {n: _band_rms(path, 1.0, 3.0, hz) for n, hz in TONES.items()}


# --- separate audio tracks ----------------------------------------------------------------------------------------


def test_the_asset_info_lists_every_audio_track(world):
    _, media, _, ids = world
    row = next(a for a in library.listing(media) if a["id"] == ids["obs"])
    assert [(t["index"], t["title"]) for t in row["audio_tracks"]] == [(1, "Game"), (2, "Mic"), (3, "Music")]
    assert row["audio_tracks"][0]["codec"] == "aac" and row["audio_tracks"][0]["channels"] == 1
    single = next(a for a in library.listing(media) if a["id"] == ids["noisy"])
    assert [t["index"] for t in single["audio_tracks"]] == [1]


def test_by_default_every_audio_track_is_mixed(world):
    tmp_path, media, store = _project(world, "all", "obs")
    levels = _levels(_render(media, store, "all", tmp_path))
    assert min(levels.values()) > 0.05, levels  # all three tones are there


@pytest.mark.parametrize("chosen", [[2], [1, 3], [3]])
def test_a_clip_plays_only_the_chosen_audio_tracks(world, chosen):
    tmp_path, media, store = _project(world, "pick", "obs", audio_tracks=chosen)
    levels = _levels(_render(media, store, "pick", tmp_path))
    for track, level in levels.items():
        if track in chosen:
            assert level > 0.05, (chosen, levels)
        else:
            assert level < 0.15 * max(levels[c] for c in chosen), (chosen, levels)


def test_going_back_to_all_tracks_and_unknown_tracks(world):
    tmp_path, media, store = _project(world, "back", "obs", audio_tracks=[2])
    clip = store.load_timeline("back").tracks[0].clips[0].id
    timeline_service.set_clip_properties(store, "back", clip, media=media, audio_tracks=None)
    assert store.load_timeline("back").tracks[0].clips[0].audio_tracks == ()
    with pytest.raises(Exception) as caught:
        timeline_service.set_clip_properties(store, "back", clip, media=media, audio_tracks=[4])
    assert "no audio track 4" in str(caught.value)


def test_a_single_track_file_ignores_nothing_and_still_renders_as_before(world):
    tmp_path, media, store = _project(world, "one", "noisy")
    out = _render(media, store, "one", tmp_path)
    assert _band_rms(out, 4.0, 1.5, 440) > 0.05


# --- noise reduction ----------------------------------------------------------------------------------------------


def test_noise_reduction_lowers_the_noise_floor_and_keeps_the_tone(world):
    tmp_path, media, store = _project(world, "raw", "noisy")
    raw = _render(media, store, "raw", tmp_path)
    tmp_path, media, store = _project(world, "clean", "noisy", denoise=1.0)
    clean = _render(media, store, "clean", tmp_path)

    noise_before, noise_after = _band_rms(raw, 0.5, 2.0, whole=True), _band_rms(clean, 0.5, 2.0, whole=True)
    assert noise_after < 0.4 * noise_before, (noise_before, noise_after)  # at least 8 dB quieter
    tone_before, tone_after = _band_rms(raw, 4.0, 1.5, 440), _band_rms(clean, 4.0, 1.5, 440)
    assert tone_after > 0.8 * tone_before, (tone_before, tone_after)


def test_noise_reduction_is_off_by_default_and_a_stronger_setting_removes_more(world):
    tmp_path, media, store = _project(world, "off", "noisy")
    assert store.load_timeline("off").tracks[0].clips[0].denoise == 0.0
    off = _band_rms(_render(media, store, "off", tmp_path), 0.5, 2.0, whole=True)
    tmp_path, media, store = _project(world, "mild", "noisy", denoise=0.3)
    mild = _band_rms(_render(media, store, "mild", tmp_path), 0.5, 2.0, whole=True)
    tmp_path, media, store = _project(world, "strong", "noisy", denoise=1.0)
    strong = _band_rms(_render(media, store, "strong", tmp_path), 0.5, 2.0, whole=True)
    assert strong < mild < off, (off, mild, strong)


def test_a_preview_range_uses_the_same_noise_reduction_as_the_export(world):
    tmp_path, media, store = _project(world, "prev", "noisy", denoise=1.0)
    project = timeline_service.load_existing(store, "prev", media)
    plan = preview_range.plan_range(
        project, media, preview_range.anchor_of_project("prev"), 0, 2.5, name="prev", height=90
    )
    chunk = preview_range.render_range(media, plan)
    raw_project = _project(world, "prevraw", "noisy")
    raw_plan = preview_range.plan_range(
        timeline_service.load_existing(raw_project[2], "prevraw", media), media,
        preview_range.anchor_of_project("prevraw"), 0, 2.5, name="prevraw", height=90,
    )  # fmt: skip
    raw_chunk = preview_range.render_range(media, raw_plan)
    cleaned, raw = tmp_path / chunk["path"], tmp_path / raw_chunk["path"]
    assert _band_rms(cleaned, 0.2, 2.0, whole=True) < 0.5 * _band_rms(raw, 0.2, 2.0, whole=True)
