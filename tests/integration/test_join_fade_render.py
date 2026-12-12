"""A cut between two words renders without a click (SPL-147), with real ffmpeg: a 440 Hz tone is cut by transcript so the
two halves meet at a different phase, rendered with and without the join fade, decoded, and the sample-to-sample
jump at the join is compared with the tone's own steepest step."""

import shutil
import subprocess

import numpy as np
import pytest
from fake_transcript import document_from_words

from split_video import assets, render, timeline_service, transcribe
from split_video.local_media_store import LocalMediaStore
from split_video.local_store import LocalProjectStore

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")

RATE = 48000
WORDS = [(float(i), i + 0.7, f"w{i}") for i in range(8)]


def _samples(path):
    out = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-f", "s16le", "-ac", "1", "-ar", str(RATE), "-"],
        capture_output=True,
        check=True,
        timeout=120,
    )
    return np.frombuffer(out.stdout, dtype="<i2").astype(float) / 32768


def _steepest_near(samples, at, radius=0.02):
    lo, hi = int((at - radius) * RATE), int((at + radius) * RATE)
    return float(np.abs(np.diff(samples[lo:hi])).max())


def test_a_cut_between_words_has_no_click_with_the_join_fade(tmp_path, monkeypatch):
    source = tmp_path / "talk.mp4"
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=8",
            "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate={RATE}:duration=8",
            "-af", "volume=4",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "256k",
            "-shortest", str(source),
        ],
        check=True,
        timeout=120,
    )  # fmt: skip
    media, store = LocalMediaStore(tmp_path), LocalProjectStore(tmp_path)
    asset = assets.register_path(media, "talk.mp4")
    transcribe.save(media, asset, document_from_words(asset.id, WORDS))
    timeline_service.create_project(store, "talk")
    timeline_service.add_clip(store, media, "talk", asset=asset.id)
    project, report = timeline_service.cut_words(store, media, "talk", [{"start": 3.0, "end": 3.7}])
    cut = report["cuts"][0]
    assert cut["snap_seconds"] == pytest.approx(0.03) and report["join_fade_seconds"] == 0.02
    join = cut["source_start"]  # nothing before the cut is removed, so the join is here in the output

    def render_to(name):
        timeline_service.run_render(project, media, name, width=320, height=180)
        with media.local_path(name) as path:
            return _samples(path)

    faded = render_to("faded.mp4")
    monkeypatch.setattr(render, "JOIN_FADE_SECONDS", 0.0)
    hard = render_to("hard.mp4")

    tone = _steepest_near(faded, 1.0)  # the tone's own steepest step, far from any cut
    assert tone > 0.01
    assert _steepest_near(hard, join) > 3 * tone, "the unfaded cut should jump"
    assert _steepest_near(faded, join) < 1.5 * tone, "the faded join should be as smooth as the tone itself"
    assert len(faded) == pytest.approx(len(hard), abs=RATE * 0.05)  # sync: the fade changes no duration
