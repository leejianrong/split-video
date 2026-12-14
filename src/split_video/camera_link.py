"""Link a separate camera file to a recording, synced by a start offset (SPL-170).

Recording tools can write the camera to its own file. Here the camera file is an asset linked to a PRIMARY recording
(the video whose own timeline is edited) with an `offset`: seconds the camera started after the primary (negative:
before it), so primary time `t` is camera time `t - offset`. The link lives in the recording's timeline project
(`timeline.CameraLink`, format version 12) and its camera clips are derived from the primary's clips on every save, so
cutting the main clip cuts the linked one; the rules are in `linked_tracks.py`.

The offset is given (`offset`) or estimated from the two files' sound (`estimate_offset`): the first
`WINDOW_SECONDS` of each, as mono audio at `SAMPLE_RATE`, cross-correlated with an FFT. The answer is `{offset,
confidence}`; `confidence` is 0 to 1, `1 - second_best / best` over the correlation peaks, so a clear shared sound is
near 1 and unrelated noise near 0. Below `MIN_CONFIDENCE` the estimate is refused when it would be used (`link_camera`
with `estimate=True`); `estimate_offset` always answers, so the caller can judge. Offsets beyond the window are not
found: give those by hand.

The document every surface returns (HTTP, CLI, MCP): `{"video", "revision", "links": [{"id", "primary", "camera",
"offset", "camera_duration", "track"}]}`.
"""

from __future__ import annotations

from typing import Any

import numpy as np

from split_video import assets, linked_tracks, project
from split_video.ffmpeg import ExtractError, ProbeError, decode_pcm_window
from split_video.media_store import MediaError, MediaStore
from split_video.store import ProjectStore
from split_video.timeline import Project, TimelineError, ms

SAMPLE_RATE = 4000
WINDOW_SECONDS = 600.0
MIN_CONFIDENCE = 0.3
PEAK_EXCLUSION_SECONDS = 0.1  # lags this close to the best one are the same peak, not a rival


class CameraLinkError(TimelineError):
    """The link or the estimate is refused (no audio, too uncertain, bad offset)."""


def correlate(primary: np.ndarray, camera: np.ndarray, rate: int) -> tuple[float, float]:
    """`(offset, confidence)` aligning `camera` to `primary` (both mono samples at `rate`): the lag, in seconds, at
    which the camera's first sample falls in the primary. Pure numpy, no files."""
    if len(primary) < rate or len(camera) < rate:
        raise CameraLinkError("each file needs at least a second of audio to be matched")
    a = primary - primary.mean()
    b = camera - camera.mean()
    if not a.any() or not b.any():
        raise CameraLinkError("one of the files is silent, so there is nothing to match")
    size = 1 << (len(a) + len(b) - 1).bit_length()
    corr = np.fft.irfft(np.fft.rfft(a, size) * np.conj(np.fft.rfft(b, size)), size)
    lags = np.concatenate([np.arange(0, len(a)), np.arange(-(len(b) - 1), 0)])
    valid = np.concatenate([corr[: len(a)], corr[size - (len(b) - 1) :]])
    best = int(np.argmax(valid))
    peak = float(valid[best])
    near = np.abs(lags - lags[best]) <= PEAK_EXCLUSION_SECONDS * rate
    rival = float(np.max(np.where(near, -np.inf, valid))) if not near.all() else 0.0
    confidence = 0.0 if peak <= 0 else min(1.0, max(0.0, 1.0 - max(rival, 0.0) / peak))
    return float(lags[best]) / rate, confidence


def estimate_offset(media: MediaStore, primary: str, camera: str) -> dict[str, Any]:
    """Estimate how long after the `primary` asset the `camera` asset started, from their sound:
    `{"primary", "camera", "offset", "confidence", "analysed_seconds"}`. `AssetNotFoundError` for an unknown id,
    `CameraLinkError` when a file has no sound to match."""
    first, second = assets.get_asset(media, primary), assets.get_asset(media, camera)
    for asset in (first, second):
        if not asset.has_audio:
            raise CameraLinkError(f"asset {asset.id} has no audio track, so the offset can't be estimated from sound")
    seconds = min(WINDOW_SECONDS, first.duration, second.duration)
    try:
        with media.local_path(first.path) as a_path, media.local_path(second.path) as b_path:
            a = decode_pcm_window(a_path, SAMPLE_RATE, seconds)
            b = decode_pcm_window(b_path, SAMPLE_RATE, seconds)
    except (ExtractError, ProbeError, MediaError) as exc:
        raise CameraLinkError(str(exc)) from None
    offset, confidence = correlate(a, b, SAMPLE_RATE)
    return {
        "primary": first.id,
        "camera": second.id,
        "offset": ms(offset),
        "confidence": round(confidence, 3),
        "analysed_seconds": ms(seconds),
    }


def estimate_video_offset(media: MediaStore, video: str, camera: str) -> dict[str, Any]:
    """`estimate_offset` with the recording given by its media id (the primary is that file's asset)."""
    return estimate_offset(media, assets.register_path(media, video).id, camera)


def _document(video: str, project_: Project) -> dict[str, Any]:
    return {
        "video": video,
        "revision": project_.revision,
        "links": [
            {
                "id": link.id,
                "primary": link.primary,
                "camera": link.camera,
                "offset": ms(link.offset),
                "camera_duration": ms(link.camera_duration),
                "track": linked_tracks.track_id(link),
            }
            for link in project_.links
        ],
    }


def list_links(store: ProjectStore, media: MediaStore, video: str) -> dict[str, Any]:
    """The camera links of the recording `video` (a media id) with the revision writes are based on."""
    return _document(video, project.video_timeline_with_revision(store, media, video))


def _edit(
    store: ProjectStore, media: MediaStore, video: str, change: Any, base_revision: int | None, label: str
) -> dict[str, Any]:
    target = project.video_ops_target(store, media, video)
    return _document(video, target.update(change, base_revision, label))


def link_camera(
    store: ProjectStore,
    media: MediaStore,
    video: str,
    camera: str,
    *,
    offset: float | None = None,
    estimate: bool = False,
    base_revision: int | None = None,
) -> dict[str, Any]:
    """Link the camera asset `camera` to the recording `video` and add its track. Give the `offset` (seconds), or
    `estimate=True` to measure it from the sound (refused below `MIN_CONFIDENCE`); with neither it is 0. Returns the
    document with `link` (the new link's row) and, when estimated, `estimate`. `CameraLinkError`, `RuleViolation`
    (already linked, primary not in the timeline), `AssetNotFoundError`, `RevisionConflictError`."""
    if estimate and offset is not None:
        raise CameraLinkError("give an offset or ask for an estimate, not both")
    primary = assets.register_path(media, video)
    cam = assets.get_asset(media, camera)
    found: dict[str, Any] | None = None
    if estimate:
        found = estimate_offset(media, primary.id, cam.id)
        if found["confidence"] < MIN_CONFIDENCE:
            raise CameraLinkError(
                f"the sound of the two files barely matches (confidence {found['confidence']:g}, offset "
                f"{found['offset']:g}s); give the offset by hand or check they were recorded together"
            )
        offset = found["offset"]
    value = _number(0.0 if offset is None else offset)
    link = linked_tracks.new_link(primary.id, cam.id, cam.path, value, cam.duration)
    doc = _edit(store, media, video, lambda p: linked_tracks.add_link(p, link), base_revision, "Link camera")
    doc["link"] = next(row for row in doc["links"] if row["id"] == link.id)
    if found is not None:
        doc["estimate"] = found
    return doc


def _number(value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not abs(value) <= 86400:
        raise CameraLinkError("offset must be a number of seconds (within a day)")
    return float(value)


def set_link_offset(
    store: ProjectStore, media: MediaStore, video: str, link_id: str, offset: float, *, base_revision: int | None = None
) -> dict[str, Any]:
    """Change a link's offset; its camera clips are re-synced. `RuleViolation` for an unknown link."""
    value = _number(offset)
    return _edit(
        store, media, video, lambda p: linked_tracks.set_offset(p, link_id, value), base_revision, "Set camera offset"
    )


def unlink_camera(
    store: ProjectStore, media: MediaStore, video: str, link_id: str, *, base_revision: int | None = None
) -> dict[str, Any]:
    """Remove the link and its camera track. `RuleViolation` for an unknown link."""
    return _edit(store, media, video, lambda p: linked_tracks.remove_link(p, link_id), base_revision, "Unlink camera")
