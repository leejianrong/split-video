"""Spoken-word cleanup (SPL-144..146), end to end with real ffmpeg: a short generated clip with a real silence, a fake
transcript holding a filler and a repeat, the reviewed cleanup applied in one call, rendered, and the file is shorter by
exactly what the report says was saved. One undo brings the full length back."""

import shutil
import subprocess

import pytest
from fake_transcript import document_from_words

from split_video import assets, speech_cleanup, timeline_service, transcribe
from split_video.editor.cache import SilenceCache
from split_video.ffmpeg import probe_duration
from split_video.local_media_store import LocalMediaStore
from split_video.local_store import LocalProjectStore

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")

NAME = "talk"
# Speech 0..4 and 8..12 with a real silence from 4 s to 8 s; words one per second, 0.6 s long, none inside the silence.
WORDS = [
    (float(i), i + 0.6, w)
    for i, w in zip([0, 1, 2, 3, 8, 9, 10, 11], ["so", "um", "the", "the", "plan", "is", "clear", "enough"])
]


def _render(project, media, name):
    timeline_service.run_render(project, media, name, width=320, height=180)
    with media.local_path(name) as path:
        return probe_duration(path)


def test_cleanup_makes_the_rendered_video_shorter_by_the_saved_seconds(tmp_path):
    source = tmp_path / "talk.mp4"
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=12",
            "-f", "lavfi", "-i", "aevalsrc=if(between(t\\,4\\,8)\\,0\\,0.5*sin(2*PI*300*t)):s=44100:d=12",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(source),
        ],
        check=True,
        timeout=120,
    )  # fmt: skip
    media = LocalMediaStore(tmp_path)
    store = LocalProjectStore(tmp_path)
    asset = assets.register_path(media, "talk.mp4")
    transcribe.save(media, asset, document_from_words(asset.id, WORDS))
    SilenceCache(media, asset.path).get_raw_silences(-35.0)  # the real scan, stored for cut_silences
    timeline_service.create_project(store, NAME)
    timeline_service.add_clip(store, media, NAME, asset=asset.id)

    found = speech_cleanup.find_candidates(media, asset.id)
    assert [(c["kind"], c["text"]) for c in found["candidates"]] == [("filler", "um"), ("repeat", "the")]
    before = _render(store.load_timeline(NAME), media, "before.mp4")

    silences = {"min_silence": 1.0, "keep": 0.25}
    dry = speech_cleanup.apply_cleanup(media, store, NAME, found["candidates"], silences, dry_run=True)
    done = speech_cleanup.apply_cleanup(media, store, NAME, found["candidates"], silences)
    saved = done["cleanup"]["output_seconds_saved"]
    assert dry["cleanup"]["output_seconds_saved"] == saved
    assert done["cleanup"]["silences"]["removed_silences"] == 1
    assert saved > 3.5 + 1.0  # about 3.5 s of silence, and "um the" with their pads

    after = _render(store.load_timeline(NAME), media, "after.mp4")
    assert before == pytest.approx(12.0, abs=0.2)
    assert before - after == pytest.approx(saved, abs=0.2)  # frame rounding of the joined pieces

    store.step_history("timeline", NAME, "undo")  # one step undoes words and silences together
    assert _render(store.load_timeline(NAME), media, "undone.mp4") == pytest.approx(before, abs=0.1)
