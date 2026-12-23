"""Detached audio renders in sync (SPL-201): a recording with a flash of picture and a beep of sound at the same
moment is detached, offset, J/L-cut and trimmed through the edit ops, rendered with real ffmpeg, and the render is
measured: where the picture flashes and where the beep sounds must differ by exactly the offset that was made.
Every ffmpeg call has `-nostdin` and a hard timeout."""

import subprocess

import pytest

from split_video import assets, edit_ops, preview_range, timeline_service
from split_video.local_media_store import LocalMediaStore
from split_video.local_store import LocalProjectStore

NAME = "sync"
FLASH_AT = 3.0  # in the source: the picture flashes white and a 1 kHz beep sounds, for 0.3 s
RATE = 16000
TIMEOUT = 120


def ffmpeg(*args):
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", *args]
    assert subprocess.run(cmd, capture_output=True, check=False, timeout=TIMEOUT).returncode == 0, cmd


@pytest.fixture(scope="module")
def source_dir(tmp_path_factory):
    d = tmp_path_factory.mktemp("sync_media")
    ffmpeg(
        "-f", "lavfi", "-i", f"color=c=black:s=64x48:r=25:d=6,drawbox=w=64:h=48:color=white:t=fill:enable='between(t,{FLASH_AT},{FLASH_AT + 0.3})'",
        "-f", "lavfi", "-i", f"aevalsrc='sin(2*PI*1000*t)*between(t,{FLASH_AT},{FLASH_AT + 0.3})':s={RATE}:d=6",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(d / "flash.mp4"),
    )  # fmt: skip
    return d


@pytest.fixture
def ws(source_dir, tmp_path):
    (tmp_path / "flash.mp4").write_bytes((source_dir / "flash.mp4").read_bytes())
    media, store = LocalMediaStore(tmp_path), LocalProjectStore(tmp_path)
    asset = assets.register_path(media, "flash.mp4").id
    timeline_service.create_project(store, NAME)
    timeline_service.add_clip(store, media, NAME, asset=asset, in_point=0, out_point=6)
    return media, store, tmp_path


def ops(ws, *items):
    media, store, _ = ws
    return edit_ops.apply_ops(media, store, {"schema_version": 1, "project": NAME, "ops": list(items)})


def clips(ws):
    return {c.id: c for t in ws[1].load_timeline(NAME).tracks for c in t.clips}


def render(ws):
    media, store, root = ws
    project, filename, out_id = timeline_service.plan_render(store, media, NAME, "out.mp4", True)
    timeline_service.run_render(project, media, out_id)
    return root / filename


def flash_time(path):
    """Seconds into the file where the picture first goes bright (25 fps, 16 x 16 gray frames)."""
    raw = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-an", "-vf", "fps=25,scale=16:16,format=gray", "-f", "rawvideo", "-"],
        capture_output=True, check=True, timeout=TIMEOUT,
    ).stdout  # fmt: skip
    frame = 16 * 16
    for n in range(len(raw) // frame):
        chunk = raw[n * frame : (n + 1) * frame]
        if sum(chunk) / frame > 128:
            return n / 25
    return None


def beep_time(path):
    """Seconds into the file where the sound first rises above a tenth of full scale (16 kHz mono)."""
    raw = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-vn", "-ac", "1", "-ar", str(RATE), "-f", "s16le", "-"],
        capture_output=True, check=True, timeout=TIMEOUT,
    ).stdout  # fmt: skip
    samples = memoryview(raw).cast("h")
    for n, v in enumerate(samples):
        if abs(v) > 3000:
            return n / RATE
    return None


def sync_error(path):
    flash, beep = flash_time(path), beep_time(path)
    assert flash is not None and beep is not None, (flash, beep)
    return beep - flash, flash


def test_a_whole_clip_is_in_sync(ws):
    drift, flash = sync_error(render(ws))
    assert flash == pytest.approx(FLASH_AT, abs=0.1) and abs(drift) < 0.06


def test_detached_audio_renders_in_sync_and_the_picture_is_silent(ws):
    first = next(iter(clips(ws)))
    ops(ws, {"op": "detach_audio", "id": "snd", "clip": first})
    got = clips(ws)
    assert got[first].gain == 0.0 and got["snd"].link == got[first].link
    out = render(ws)
    drift, flash = sync_error(out)
    assert flash == pytest.approx(FLASH_AT, abs=0.1) and abs(drift) < 0.06


def test_the_picture_alone_has_no_sound(ws):
    first = next(iter(clips(ws)))
    ops(ws, {"op": "detach_audio", "id": "snd", "clip": first}, {"op": "remove_clip", "clip": "snd", "linked": False})
    assert beep_time(render(ws)) is None  # the picture went silent: nothing else plays


@pytest.mark.parametrize("offset", [0.5, 1.25])
def test_sound_placed_later_sounds_later_by_exactly_that(ws, offset):
    first = next(iter(clips(ws)))
    ops(ws, {"op": "detach_audio", "id": "snd", "clip": first})
    ops(ws, {"op": "place_clip", "clip": "snd", "start": offset})
    drift, flash = sync_error(render(ws))
    assert flash == pytest.approx(FLASH_AT, abs=0.1) and drift == pytest.approx(offset, abs=0.06)


def test_an_l_cut_the_sound_runs_on_past_the_picture_cut(ws):
    first = next(iter(clips(ws)))
    ops(ws, {"op": "detach_audio", "id": "snd", "clip": first})
    # the picture ends at 3.2 s (after the flash), the sound alone is left to run to the end of the recording
    ops(ws, {"op": "trim_clip", "clip": first, "out": FLASH_AT + 0.3, "linked": False})
    got = clips(ws)
    assert got["snd"].out_point == 6.0 and got[first].out_point == pytest.approx(FLASH_AT + 0.3)
    out = render(ws)
    drift, flash = sync_error(out)
    assert flash == pytest.approx(FLASH_AT, abs=0.1) and abs(drift) < 0.06


def test_a_j_cut_the_sound_comes_in_before_its_picture(ws):
    first = next(iter(clips(ws)))
    ops(ws, {"op": "detach_audio", "id": "snd", "clip": first})
    ops(ws, {"op": "split_clip", "clip": first, "at": 2.0, "id": "right"})  # the sound is cut with the picture
    right_sound = next(c.id for c in clips(ws).values() if c.start == 2.0 and c.id != "right")
    ops(  # the second half's sound starts a second before its picture does
        ws,
        {"op": "trim_clip", "clip": "snd", "out": 1.0, "linked": False},
        {"op": "trim_clip", "clip": right_sound, "in": 1.0, "linked": False},
    )
    got = clips(ws)
    assert got[right_sound].start == pytest.approx(1.0) and got["right"].start == pytest.approx(2.0)
    drift, flash = sync_error(render(ws))
    assert flash == pytest.approx(FLASH_AT, abs=0.1) and abs(drift) < 0.06


def test_a_linked_trim_and_a_cut_keep_the_sync(ws):
    first = next(iter(clips(ws)))
    ops(ws, {"op": "detach_audio", "id": "snd", "clip": first})
    ops(ws, {"op": "trim_clip", "clip": first, "in": 1.0})  # the sound loses its first second with the picture
    ops(ws, {"op": "delete_range", "start": 0.5, "end": 1.0})  # and half a second more, both tracks
    drift, flash = sync_error(render(ws))
    assert flash == pytest.approx(FLASH_AT - 1.5, abs=0.1) and abs(drift) < 0.06


def test_a_preview_range_plays_the_detached_and_offset_sound_like_the_export(ws):
    media, store, root = ws
    first = next(iter(clips(ws)))
    ops(ws, {"op": "detach_audio", "id": "snd", "clip": first})
    ops(ws, {"op": "place_clip", "clip": "snd", "start": 0.5})
    project = timeline_service.load_existing(store, NAME, media)
    plan = preview_range.plan_range(
        project, media, preview_range.anchor_of_project(NAME), 2.0, 5.0, name=NAME, height=90, source="original"
    )
    chunk = root / preview_range.render_range(media, plan)["path"]
    drift, flash = sync_error(chunk)
    assert flash == pytest.approx(FLASH_AT - 2.0, abs=0.1) and drift == pytest.approx(0.5, abs=0.06)
