"""A clip's fade in and out renders as a ramp (SPL-83), with real ffmpeg: a white picture with a steady tone is faded at
both ends and the decoded brightness and loudness are read at the start, the middle and the end; an overlay's fade is a
ramp of its transparency over the main track's picture."""

import shutil
import subprocess

import numpy as np
import pytest

from split_video import assets, timeline_service
from split_video.local_media_store import LocalMediaStore
from split_video.local_store import LocalProjectStore

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")

RATE = 16000
LENGTH = 6


def _ffmpeg(*args):
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", *args], check=True, timeout=120)


def _source(path, colour, tone=True):
    inputs = ["-f", "lavfi", "-i", f"color=c={colour}:size=320x180:rate=25:duration={LENGTH}"]
    inputs += ["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate={RATE}:duration={LENGTH}"]
    _ffmpeg(
        *inputs,
        "-af",
        "volume=4",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-shortest",
        str(path),
    )


def _brightness(path, at, box="crop=8:8:156:86"):
    """Mean luma (0..255) of the centre of the frame at `at` seconds."""
    out = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{at}", "-i", str(path), "-frames:v", "1",
         "-vf", f"{box},format=gray", "-f", "rawvideo", "-"],
        capture_output=True, check=True, timeout=60,
    )  # fmt: skip
    return float(np.frombuffer(out.stdout, dtype=np.uint8).mean())


def _loudness(path, at, width=0.2):
    """RMS of the sound (0..1) in the `width` seconds from `at`."""
    out = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{at}", "-t", f"{width}", "-i", str(path),
         "-f", "s16le", "-ac", "1", "-ar", str(RATE), "-"],
        capture_output=True, check=True, timeout=60,
    )  # fmt: skip
    samples = np.frombuffer(out.stdout, dtype="<i2").astype(float) / 32768
    return float(np.sqrt((samples**2).mean()))


@pytest.fixture
def stores(tmp_path):
    _source(tmp_path / "white.mp4", "white")
    _source(tmp_path / "blue.mp4", "blue")
    media, store = LocalMediaStore(tmp_path), LocalProjectStore(tmp_path)
    ids = {n: assets.register_path(media, f"{n}.mp4").id for n in ("white", "blue")}
    return tmp_path, media, store, ids


def _render(media, store, name, tmp_path):
    project = timeline_service.load_existing(store, name, media)
    timeline_service.run_render(project, media, f"{name}.mp4", width=320, height=180)
    return tmp_path / f"{name}.mp4"


def test_a_clip_fades_from_and_to_black_and_silence(stores):
    tmp_path, media, store, ids = stores
    timeline_service.create_project(store, "fade")
    timeline_service.add_clip(store, media, "fade", asset=ids["white"])
    clip = store.load_timeline("fade").tracks[0].clips[0].id
    timeline_service.set_clip_properties(store, "fade", clip, media=media, fade_in=1.5, fade_out=1.5)
    out = _render(media, store, "fade", tmp_path)

    start, middle, end = (_brightness(out, t) for t in (0.0, 3.0, 5.9))
    assert start < 40 and end < 60, (start, end)  # near black at both ends
    assert middle > 200, middle  # white in the middle
    assert _brightness(out, 0.75) == pytest.approx(128, abs=60)  # half way up the ramp

    quiet_start, loud, quiet_end = _loudness(out, 0.0, 0.1), _loudness(out, 2.5), _loudness(out, 5.85, 0.15)
    assert loud > 0.1
    assert quiet_start < 0.25 * loud and quiet_end < 0.25 * loud, (quiet_start, loud, quiet_end)


def test_a_clip_without_fades_is_untouched(stores):
    tmp_path, media, store, ids = stores
    timeline_service.create_project(store, "plain")
    timeline_service.add_clip(store, media, "plain", asset=ids["white"])
    out = _render(media, store, "plain", tmp_path)
    assert _brightness(out, 0.0) > 200 and _brightness(out, 5.9) > 200
    assert _loudness(out, 0.0, 0.1) > 0.1


def test_an_overlay_fades_in_over_the_main_picture(stores):
    tmp_path, media, store, ids = stores
    timeline_service.create_project(store, "over")
    timeline_service.add_clip(store, media, "over", asset=ids["blue"])
    timeline_service.add_track(store, "over", "video", media)
    overlay_track = store.load_timeline("over").tracks[1].id
    timeline_service.add_clip(store, media, "over", asset=ids["white"], track_id=overlay_track, start=0)
    clip = store.load_timeline("over").tracks[1].clips[0].id
    timeline_service.set_clip_properties(store, "over", clip, media=media, scale=0.5, fade_in=2.0)
    out = _render(media, store, "over", tmp_path)

    blue = _brightness(out, 0.0, "crop=8:8:4:4")  # outside the overlay: the main picture
    assert _brightness(out, 0.0) == pytest.approx(blue, abs=25)  # the overlay is still transparent
    assert _brightness(out, 4.0) > blue + 100  # and fully there after the fade
