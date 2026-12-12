"""Edit by transcript (SPL-87), end to end with real ffmpeg: a short generated clip with a fake transcript, words cut with
`cut_words`, rendered, and the file is shorter by exactly what the report says was saved."""

import shutil
import subprocess

import pytest
from fake_transcript import document_from_words

from split_video import assets, edit_ops, timeline_service, transcribe
from split_video.ffmpeg import probe_duration
from split_video.local_media_store import LocalMediaStore
from split_video.local_store import LocalProjectStore

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")

NAME = "talk"
# 12 "words", one per second, 0.7 s long each.
WORDS = [(float(i), i + 0.7, f"w{i}") for i in range(12)]


def _render(project, media, name):
    timeline_service.run_render(project, media, name, width=320, height=180)
    with media.local_path(name) as path:
        return probe_duration(path)


def test_cut_words_makes_the_rendered_video_shorter_by_the_saved_seconds(tmp_path):
    source = tmp_path / "talk.mp4"
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=12",
            "-f", "lavfi", "-i", "sine=frequency=300:sample_rate=44100:duration=12",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(source),
        ],
        check=True,
        timeout=120,
    )  # fmt: skip
    media = LocalMediaStore(tmp_path)
    store = LocalProjectStore(tmp_path)
    asset = assets.register_path(media, "talk.mp4")
    transcribe.save(media, asset, document_from_words(asset.id, WORDS))
    timeline_service.create_project(store, NAME)
    timeline_service.add_clip(store, media, NAME, asset=asset.id)

    before = _render(store.load_timeline(NAME), media, "before.mp4")
    ops = {
        "schema_version": 1,
        "project": NAME,
        "ops": [{"op": "cut_words", "spans": [{"start": 3.0, "end": 3.7}, {"first_word": 7, "last_word": 8}]}],
    }
    dry = edit_ops.apply_ops(media, store, ops, dry_run=True)
    result = edit_ops.apply_ops(media, store, ops)
    saved = result["results"][0]["detail"]["output_seconds_saved"]
    assert dry["results"][0]["detail"] == result["results"][0]["detail"]
    assert saved == pytest.approx(0.76 + 1.76, abs=0.005)

    after = _render(store.load_timeline(NAME), media, "after.mp4")
    assert before == pytest.approx(12.0, abs=0.2)
    assert before - after == pytest.approx(saved, abs=0.15)  # frame rounding of three joined pieces

    store.step_history("timeline", NAME, "undo")
    assert _render(store.load_timeline(NAME), media, "undone.mp4") == pytest.approx(before, abs=0.1)
