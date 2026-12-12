"""Redactions in a real render (SPL-175, SPL-176): ffmpeg draws a blur or box over a region for a span of a recording
and silences or bleeps its sound, the rest of the picture and the sound are untouched, the preview frame shows the
same blur, and a recording used in a cut project is redacted where its content went."""

import shutil
import subprocess

import numpy as np
import pytest

from split_video import assets, edit_ops, preview, timeline_service
from split_video.local_media_store import LocalMediaStore
from split_video.local_store import LocalProjectStore

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")

RATE = 16000
LENGTH = 6
W, H = 640, 360
REGION = {"x": 0.25, "y": 0.25, "w": 0.5, "h": 0.25}  # pixels 160..480 x 90..180
LIMIT = 120


def _ffmpeg(*args):
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", *args], check=True, timeout=LIMIT)


@pytest.fixture(scope="module")
def source(tmp_path_factory):
    """A picture of fresh random noise on every frame (the most detail a picture can have, so a blur has to remove it)
    with a steady 440 Hz tone."""
    path = tmp_path_factory.mktemp("redact") / "talk.mp4"
    _ffmpeg(
        "-f", "lavfi", "-i", f"nullsrc=size={W}x{H}:rate=25:duration={LENGTH},geq=lum=random(1)*255:cb=128:cr=128",
        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate={RATE}:duration={LENGTH}",
        "-af", "volume=4", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest", str(path),
    )  # fmt: skip
    return path


@pytest.fixture
def stores(tmp_path, source):
    shutil.copy(source, tmp_path / "talk.mp4")
    media, store = LocalMediaStore(tmp_path), LocalProjectStore(tmp_path)
    asset = assets.register_path(media, "talk.mp4")
    timeline_service.create_project(store, "cut")
    timeline_service.add_clip(store, media, "cut", asset=asset.id)
    return tmp_path, media, store, asset.id


def _apply(store, media, *ops):
    result = edit_ops.apply_ops(media, store, {"schema_version": 1, "project": "cut", "ops": list(ops)})
    assert result["applied"] == len(ops), result
    return result


def _render(media, store, tmp_path, name):
    project = timeline_service.load_existing(store, "cut", media)
    timeline_service.run_render(project, media, f"{name}.mp4", width=W, height=H)
    return tmp_path / f"{name}.mp4"


def _frame(path, at):
    out = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{at}", "-i", str(path), "-frames:v", "1",
         "-vf", "format=gray", "-f", "rawvideo", "-"],
        capture_output=True, check=True, timeout=LIMIT,
    )  # fmt: skip
    return np.frombuffer(out.stdout, dtype=np.uint8).reshape(H, W).astype(float)


def _samples(path, at, width):
    out = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{at}", "-t", f"{width}", "-i", str(path),
         "-f", "s16le", "-ac", "1", "-ar", str(RATE), "-"],
        capture_output=True, check=True, timeout=LIMIT,
    )  # fmt: skip
    return np.frombuffer(out.stdout, dtype="<i2").astype(float) / 32768


def _rms(path, at, width=0.4):
    s = _samples(path, at, width)
    return float(np.sqrt((s**2).mean()))


def _region(frame):
    return frame[100:170, 170:470]  # inside REGION


def _detail(patch):
    """How much fine detail a patch has: the mean absolute horizontal and vertical neighbour difference."""
    return float(np.abs(np.diff(patch, axis=1)).mean() + np.abs(np.diff(patch, axis=0)).mean())


def test_a_blur_hides_the_region_for_the_span_and_nothing_else(stores):
    tmp_path, media, store, asset = stores
    plain = _render(media, store, tmp_path, "plain")
    _apply(
        store,
        media,
        {"op": "add_redaction", "asset": asset, "start": 2.0, "end": 4.0, "kind": "blur", "region": REGION},
    )
    redacted = _render(media, store, tmp_path, "redacted")

    inside, before, after = (_frame(redacted, t) for t in (3.0, 1.0, 5.0))
    original = _frame(plain, 3.0)
    changed = np.abs(_region(inside) - _region(original)).mean()
    assert changed > 30  # the region differs from the source
    assert _detail(_region(inside)) < 0.2 * _detail(_region(original))  # and no longer holds readable detail
    outside = np.ones((H, W), bool)
    outside[80:190, 150:490] = False  # the region plus a margin for the blur's edge
    assert (
        np.abs(inside[outside] - original[outside]).mean() < changed / 5
    )  # the rest is intact (re-encoding noise only)
    for t, frame in ((1.0, before), (5.0, after)):  # before and after the span nothing is hidden
        assert np.abs(frame - _frame(plain, t)).mean() < changed / 5, t


def test_a_box_covers_the_region(stores):
    tmp_path, media, store, asset = stores
    _apply(
        store, media, {"op": "add_redaction", "asset": asset, "start": 1.0, "end": 2.0, "kind": "box", "region": REGION}
    )
    out = _render(media, store, tmp_path, "boxed")
    assert _region(_frame(out, 1.5)).max() < 20  # solid black
    assert _region(_frame(out, 3.0)).max() > 100


def test_a_mute_silences_the_span_and_the_rest_is_intact(stores):
    tmp_path, media, store, asset = stores
    plain = _render(media, store, tmp_path, "plain")
    _apply(store, media, {"op": "add_redaction", "asset": asset, "start": 2.0, "end": 4.0, "kind": "mute"})
    out = _render(media, store, tmp_path, "muted")
    assert _rms(out, 2.3, 1.4) < 0.002  # silent inside
    for t in (0.5, 4.5):
        assert _rms(out, t) > 0.8 * _rms(plain, t) > 0.05, t  # untouched outside
    assert (
        np.abs(_frame(out, 3.0) - _frame(plain, 3.0)).mean() < 8
    )  # a mute leaves the picture alone (noise: re-encoding)


def test_a_bleep_replaces_the_span_with_a_tone(stores):
    tmp_path, media, store, asset = stores
    _apply(store, media, {"op": "add_redaction", "asset": asset, "start": 2.0, "end": 4.0, "kind": "bleep"})
    out = _render(media, store, tmp_path, "bleeped")
    inside = _samples(out, 2.3, 1.4)
    spectrum = np.abs(np.fft.rfft(inside * np.hanning(len(inside))))
    peak = np.fft.rfftfreq(len(inside), 1 / RATE)[spectrum.argmax()]
    assert 950 < peak < 1050, peak  # the 1 kHz bleep, not the 440 Hz original
    assert 0.08 < _rms(out, 2.3, 1.4) < 0.4
    spectrum = np.abs(np.fft.rfft(_samples(out, 0.5, 0.8)))
    assert 400 < np.fft.rfftfreq(int(0.8 * RATE), 1 / RATE)[spectrum.argmax()] < 480  # outside: the original tone


def test_a_redaction_follows_its_content_through_a_cut(stores):
    tmp_path, media, store, asset = stores
    # keep only 3.0..6.0 of the recording, then hide 4.0..4.5 of it: that is 1.0..1.5 of the finished video
    timeline_service.trim_clip(store, media, "cut", store.load_timeline("cut").tracks[0].clips[0].id, in_point=3.0)
    _apply(store, media, {"op": "add_redaction", "asset": asset, "start": 4.0, "end": 4.5, "kind": "mute"})
    out = _render(media, store, tmp_path, "followed")
    assert _rms(out, 1.05, 0.4) < 0.002
    assert _rms(out, 0.2, 0.4) > 0.05 and _rms(out, 2.0, 0.4) > 0.05


def test_the_preview_frame_shows_the_same_blur(stores):
    tmp_path, media, store, asset = stores
    plain_project = timeline_service.load_existing(store, "cut", media)
    _apply(
        store,
        media,
        {"op": "add_redaction", "asset": asset, "start": 2.0, "end": 4.0, "kind": "blur", "region": REGION},
    )
    project = timeline_service.load_existing(store, "cut", media)

    def grab(p, t):
        shot = preview.preview_frame(p, media, t, width=W, source="original", format="png")
        out = tmp_path / f"shot-{t}-{len(p.redactions)}.png"
        out.write_bytes(shot.data)
        return _frame(out, 0)

    blurred, clear = grab(project, 3.0), grab(plain_project, 3.0)
    assert _detail(_region(blurred)) < 0.2 * _detail(_region(clear))
    assert np.abs(grab(project, 1.0) - grab(plain_project, 1.0)).mean() < 1  # same pipeline, no span: identical
