"""The work functions the job queue runs: audio analysis, timeline render, proxies, scans, transcription, scene analysis and on-screen text.

Each `*_work` builds a `Callable[[JobContext], Any]` for `JobQueue.submit`. They are thin: the
actual operations are `project.run_analysis` and
`timeline_service.run_render`, which the CLI and MCP server also call inline, so there is one
implementation. All that is added here is wiring the operation's progress callbacks to the job's
`JobContext` and turning its outcome into a JSON-safe result.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict
from typing import Any

from split_video import (
    assets,
    captions,
    describe,
    library,
    media_report,
    ocr,
    preview_range,
    project,
    proxy,
    scenes,
    timeline_service,
    transcribe,
    transcription_worker,
)
from split_video.editor import classify
from split_video.editor.cache import ClassificationCache, WaveformCache
from split_video.job_specs import SpecWork, WorkerEnv, register_handler
from split_video.jobs import PROXY, SPLIT, JobContext, JobQueue
from split_video.media_store import MediaStore
from split_video.store import ProjectStore
from split_video.timeline import Project, from_dict, to_dict

# A render reports a 0..1 fraction; as a job it counts thousandths of the output.
RENDER_STEPS = 1000
# A transcription reports seconds of audio done; as a job it counts thousandths of the audio.
TRANSCRIBE_STEPS = 1000
# A scene analysis reports seconds of video done; as a job it counts thousandths of the video.
SCENE_STEPS = 1000


def analysis_summary(cache: ClassificationCache) -> dict[str, Any]:
    """The result of an analysis job: `{regions, duration}` (classification regions found, seconds of audio)."""
    return {"regions": len(cache.get_regions()), "duration": round(cache.total_duration, 3)}


def analysis_work(media: MediaStore, source: str, cache: ClassificationCache, thresholds: dict[str, float]) -> SpecWork:
    """Classify `source`'s audio into `cache`. Progress counts model frames. The result is `{regions, duration}`
    (`analysis_summary`); read the regions themselves with `GET /classification`. A `SpecWork`: a worker rebuilds the
    cache from `source` (the cache is the sidecar next to it) and runs the same function."""

    def work(ctx: JobContext) -> dict[str, Any]:
        # An upfront estimate from the duration alone, so the progress bar isn't stuck at 0/0 during
        # the (possibly slow) PCM decode, which happens before the real per-frame count is known.
        estimate = max(1, int(media.probe(source).duration * classify.SAMPLE_RATE) // classify.HOP_SAMPLES)
        ctx.progress(0, total=estimate)
        project.run_analysis(media, source, cache, thresholds, ctx.progress, cancel=ctx)
        return analysis_summary(cache)

    return SpecWork("analysis", {"source": source, "thresholds": dict(thresholds)}, work)


@register_handler("analysis")
def _analysis_handler(env: WorkerEnv, payload: dict[str, Any]) -> Callable[[JobContext], dict[str, Any]]:
    cache = ClassificationCache(env.media, payload["source"])
    return analysis_work(env.media, payload["source"], cache, payload["thresholds"])


# A silence scan reports seconds of audio done; as a job it counts thousandths of the audio.
SPLIT_STEPS = 1000


def split_work(
    media: MediaStore,
    store: ProjectStore,
    source: str,
    *,
    silence_threshold: float = -35.0,
    min_silence_duration: float = 2.0,
    min_song_length: float = 30.0,
    padding: float = 0.15,
    label_prefix: str | None = None,
    base_revision: int | None = None,
) -> SpecWork:
    """Split the video at its silences and save the segments (`project.split_by_silence`). Progress counts
    thousandths of the audio; the result is `{video, segments, revision, labels}`. A cancelled job saves nothing."""

    def work(ctx: JobContext) -> dict[str, Any]:
        duration = max(media.probe(source).duration, 1e-9)

        def on_progress(seconds: float) -> None:
            ctx.progress(min(round(seconds / duration * SPLIT_STEPS), SPLIT_STEPS - 1), SPLIT_STEPS)

        ctx.progress(0, SPLIT_STEPS, "Listening for silence")
        return project.split_by_silence(
            store,
            media,
            source,
            silence_threshold=silence_threshold,
            min_silence_duration=min_silence_duration,
            min_song_length=min_song_length,
            padding=padding,
            label_prefix=label_prefix,
            base_revision=base_revision,
            cancel=ctx,
            on_progress=on_progress,
        )

    payload = {
        "source": source,
        "silence_threshold": silence_threshold,
        "min_silence_duration": min_silence_duration,
        "min_song_length": min_song_length,
        "padding": padding,
        "label_prefix": label_prefix,
        "base_revision": base_revision,
    }
    return SpecWork("split", payload, work)


@register_handler("split")
def _split_handler(env: WorkerEnv, payload: dict[str, Any]) -> Callable[[JobContext], dict[str, Any]]:
    return split_work(env.media, env.store, **payload)


def submit_split(jobs: JobQueue, media: MediaStore, store: ProjectStore, source: str, **options: Any) -> str:
    """Queue `split_work` as a `split` job and return its id: the one submission the HTTP route, the CLI and MCP share.
    A recording without audio is refused up front (`ProjectError`), not as a failed job. `owner` is the job's owner."""
    if not media.probe(source).has_audio:
        raise project.ProjectError(project.AUDIO_MISSING)
    owner = options.pop("owner", None)
    return jobs.submit(SPLIT, split_work(media, store, source, **options), label=source, owner=owner)


def report_prepare_work(media: MediaStore, asset_id: str) -> SpecWork:
    """Make the asset's missing cheap signals (`media_report.prepare_signals`: loudness, silence scan, audio
    classification). Progress is `media_report.PREPARE_STEPS` thousandths of the work; the result is `{asset,
    prepared, already, skipped}`. A cancelled job stores no half-made signal."""

    def work(ctx: JobContext) -> dict[str, Any]:
        ctx.progress(0, media_report.PREPARE_STEPS)
        return media_report.prepare_signals(media, asset_id, on_progress=ctx.progress, cancel=ctx)

    return SpecWork("report_prepare", {"asset_id": asset_id}, work)


@register_handler("report_prepare")
def _report_prepare_handler(env: WorkerEnv, payload: dict[str, Any]) -> Callable[[JobContext], dict[str, Any]]:
    return report_prepare_work(env.media, payload["asset_id"])


def _captions_to_json(request: captions.CaptionRequest | None) -> dict[str, Any] | None:
    if request is None:
        return None
    data = asdict(request)
    data["range"] = list(request.range) if request.range else None
    data["tracks"] = list(request.tracks) if request.tracks else None
    return data


def _captions_from_json(data: dict[str, Any] | None) -> captions.CaptionRequest | None:
    if data is None:
        return None
    return captions.CaptionRequest(
        **{
            **data,
            "range": tuple(data["range"]) if data.get("range") else None,
            "tracks": tuple(data["tracks"]) if data.get("tracks") else None,
        }
    )


def render_work(
    timeline: Project,
    media: MediaStore,
    out_id: str,
    filename: str,
    width: int | None = None,
    height: int | None = None,
    preset: str | None = None,
    fit: str | None = None,
    name: str | None = None,
    caption_request: captions.CaptionRequest | None = None,
) -> SpecWork:
    """Render the timeline to `out_id`. Progress is `RENDER_STEPS` thousandths; the result is
    `timeline_service.render_result` (name, output, duration and the preset, fit, size, fps and captions report).
    The work is a `SpecWork`: the local queue calls it like a function, and the durable queue stores its payload (a
    snapshot of the timeline and the options) for a worker's `render` handler to rebuild with its own `media`."""

    def work(ctx: JobContext) -> dict[str, Any]:
        def on_progress(fraction: float) -> None:
            ctx.progress(round(fraction * RENDER_STEPS), RENDER_STEPS)

        used = timeline_service.run_render(
            timeline, media, out_id, on_progress, cancel=ctx, width=width, height=height, preset=preset, fit=fit,
            caption_request=caption_request,
        )  # fmt: skip
        return timeline_service.render_result(name or filename, filename, timeline, used)

    payload = {
        "timeline": to_dict(timeline),
        "out_id": out_id,
        "filename": filename,
        "width": width,
        "height": height,
        "preset": preset,
        "fit": fit,
        "name": name,
        "captions": _captions_to_json(caption_request),
    }
    return SpecWork("render", payload, work)


@register_handler("render")
def _render_handler(env: WorkerEnv, payload: dict[str, Any]) -> Callable[[JobContext], dict[str, Any]]:
    return render_work(
        from_dict(payload["timeline"]),
        env.media,
        payload["out_id"],
        payload["filename"],
        payload.get("width"),
        payload.get("height"),
        payload.get("preset"),
        payload.get("fit"),
        payload.get("name"),
        _captions_from_json(payload.get("captions")),
    )


def proxy_work(media: MediaStore, asset_id: str, *, force: bool = False) -> SpecWork:
    """Make the asset's proxy and thumbnail strip (`proxy.prepare`). Progress is `proxy.STEPS` steps; the
    result is `prepare`'s `{asset, proxy, thumbnails, made}`."""

    def work(ctx: JobContext) -> dict[str, Any]:
        def on_progress(done: float, total: int) -> None:
            ctx.progress(done, total)

        ctx.progress(0, proxy.STEPS)
        return proxy.prepare(media, asset_id, force=force, on_progress=on_progress, cancel=ctx)

    return SpecWork("proxy", {"asset_id": asset_id, "force": force}, work)


@register_handler("proxy")
def _proxy_handler(env: WorkerEnv, payload: dict[str, Any]) -> Callable[[JobContext], dict[str, Any]]:
    return proxy_work(env.media, payload["asset_id"], force=bool(payload.get("force")))


def waveform_work(media: MediaStore, asset_id: str) -> SpecWork:
    """Decode the asset's audio once (streamed, never all in memory) and store its peak envelope and loudness curve
    in the waveform cache next to the file (`WaveformCache`), which the timeline draws. Cancel stops ffmpeg and
    stores nothing. The result is `{asset, buckets, loudness_windows}`."""

    def work(ctx: JobContext) -> dict[str, Any]:
        asset = assets.get_asset(media, asset_id)
        cache = WaveformCache(media, asset.path)
        ctx.progress(0, 1)
        peaks = cache.get_peaks(ctx)
        loudness = cache.get_loudness(ctx)
        ctx.progress(1, 1)
        return {"asset": asset.id, "buckets": len(peaks.buckets), "loudness_windows": len(loudness.db)}

    return SpecWork("waveform", {"asset_id": asset_id}, work)


@register_handler("waveform")
def _waveform_handler(env: WorkerEnv, payload: dict[str, Any]) -> Callable[[JobContext], dict[str, Any]]:
    return waveform_work(env.media, payload["asset_id"])


def transcribe_work(
    media: MediaStore,
    asset_id: str,
    *,
    model: str | None = None,
    language: str | None = None,
    vocabulary: list[str] | None = None,
    force: bool = False,
    worker: bool = False,
) -> SpecWork:
    """Transcribe the asset (`transcribe.transcribe`). Progress counts thousandths of the audio; the result is the
    transcript's info `{asset, model, language, duration, segments, words, made}` (the transcript itself is
    `GET /assets/{id}/transcript`). `worker=True` (the handler's call) runs with the worker's own model settings
    (`transcription_worker`: model name, model folder, device, no download unless allowed)."""

    def work(ctx: JobContext) -> dict[str, Any]:
        def on_progress(done: float, total: float) -> None:
            ctx.progress(round(done / max(total, 1e-9) * TRANSCRIBE_STEPS), TRANSCRIBE_STEPS)

        ctx.progress(0, TRANSCRIBE_STEPS)
        extra = transcription_worker.transcribe_options() if worker else {}
        return transcribe.transcribe(
            media,
            asset_id,
            model=model,
            language=language,
            vocabulary=vocabulary,
            force=force,
            on_progress=on_progress,
            cancel=ctx,
            **extra,
        )

    payload = {"asset_id": asset_id, "model": model, "language": language, "vocabulary": vocabulary, "force": force}
    return SpecWork("transcription", payload, work)


@register_handler("transcription")
def _transcription_handler(env: WorkerEnv, payload: dict[str, Any]) -> Callable[[JobContext], dict[str, Any]]:
    asset_id = payload["asset_id"]
    return transcribe_work(
        env.media,
        asset_id,
        model=payload.get("model"),
        language=payload.get("language"),
        vocabulary=payload.get("vocabulary"),
        force=bool(payload.get("force")),
        worker=True,
    )


def scene_work(
    media: MediaStore,
    asset_id: str,
    *,
    threshold: float = scenes.DEFAULT_THRESHOLD,
    min_gap: float = scenes.DEFAULT_MIN_GAP,
    screen_threshold: float = scenes.DEFAULT_SCREEN_THRESHOLD,
    force: bool = False,
) -> SpecWork:
    """Find the asset's scene changes and activity curve (`scenes.analyze`). Progress counts thousandths of the
    video; the result is the stored document's info `{asset, source, duration, threshold, min_gap,
    screen_threshold, scenes, activity_buckets, made}` (the signals themselves are `GET /assets/{id}/scenes`)."""

    def work(ctx: JobContext) -> dict[str, Any]:
        def on_progress(done: float, total: float) -> None:
            ctx.progress(round(done / max(total, 1e-9) * SCENE_STEPS), SCENE_STEPS)

        ctx.progress(0, SCENE_STEPS)
        return scenes.analyze(
            media,
            asset_id,
            threshold=threshold,
            min_gap=min_gap,
            screen_threshold=screen_threshold,
            force=force,
            on_progress=on_progress,
            cancel=ctx,
        )

    payload = {
        "asset_id": asset_id,
        "threshold": threshold,
        "min_gap": min_gap,
        "screen_threshold": screen_threshold,
        "force": force,
    }
    return SpecWork("scene_analysis", payload, work)


@register_handler("scene_analysis")
def _scene_handler(env: WorkerEnv, payload: dict[str, Any]) -> Callable[[JobContext], dict[str, Any]]:
    return scene_work(env.media, **payload)


def ocr_work(
    media: MediaStore,
    asset_id: str,
    *,
    interval: float = ocr.DEFAULT_INTERVAL,
    max_frames: int = ocr.DEFAULT_MAX_FRAMES,
    force: bool = False,
) -> SpecWork:
    """Read the asset's on-screen text (`ocr.recognize`). Progress counts frames (the total is known once the frames
    are chosen); the result is the stored document's counts `{asset, engine, duration, interval, max_frames,
    scenes_used, frames, scene_frames, ocr_frames, skipped_unchanged, capped, frames_before_cap, failed_frames,
    note, made}` (the text itself is `GET /assets/{id}/ocr`)."""

    def work(ctx: JobContext) -> dict[str, Any]:
        def on_progress(done: int, total: int) -> None:
            ctx.progress(done, total)

        return ocr.recognize(
            media, asset_id, interval=interval, max_frames=max_frames, force=force, on_progress=on_progress, cancel=ctx
        )

    payload = {"asset_id": asset_id, "interval": interval, "max_frames": max_frames, "force": force}
    return SpecWork("ocr", payload, work)


@register_handler("ocr")
def _ocr_handler(env: WorkerEnv, payload: dict[str, Any]) -> Callable[[JobContext], dict[str, Any]]:
    return ocr_work(env.media, **payload)


def describe_work(
    media: MediaStore,
    asset_id: str,
    *,
    interval: float = describe.DEFAULT_INTERVAL,
    max_frames: int = describe.DEFAULT_MAX_FRAMES,
    model: str | None = None,
    force: bool = False,
) -> SpecWork:
    """Describe the asset's sampled frames (`describe.describe`). Progress counts frames; the result is the stored
    document without the descriptions `{asset, model, duration, interval, max_frames, scenes_used, capped,
    frames_before_cap, descriptions, scene_frames, made}` (the text is `GET /assets/{id}/describe`)."""

    def work(ctx: JobContext) -> dict[str, Any]:
        return describe.describe(
            media,
            asset_id,
            interval=interval,
            max_frames=max_frames,
            model=model,
            force=force,
            on_progress=ctx.progress,
            cancel=ctx,
        )

    payload = {"asset_id": asset_id, "interval": interval, "max_frames": max_frames, "model": model, "force": force}
    return SpecWork("describe", payload, work)


@register_handler("describe")
def _describe_handler(env: WorkerEnv, payload: dict[str, Any]) -> Callable[[JobContext], dict[str, Any]]:
    return describe_work(env.media, **payload)


def library_scan_work(
    media: MediaStore,
    folder: str,
    *,
    jobs: JobQueue | None = None,
    owner: str | None = None,
    store: ProjectStore | None = None,
) -> SpecWork:
    """Scan `folder` into the asset table. Progress counts files, the message is the file just handled;
    the result is `ScanReport.to_dict()`. With `jobs`, a `proxy` job is queued for each newly added video
    asset once the scan is done, and the result gains `proxy_jobs`: `[{asset, job_id}]`. With `store`, the container
    chapters of each new video are imported as markers (`markers` in the result, only when there were any)."""

    def work(ctx: JobContext) -> dict[str, Any]:
        def on_progress(done: int, total: int, path: str) -> None:
            ctx.progress(done, total, message=path)

        report = library.scan(media, folder, on_progress=on_progress, cancel=ctx, store=store)
        result = report.to_dict()
        if jobs is not None:
            result["proxy_jobs"] = [
                {"asset": a.id, "job_id": jobs.submit(PROXY, proxy_work(media, a.id), label=a.path, owner=owner)}
                for a in report.added
                if a.has_video
            ]
        return result

    payload = {"folder": folder, "proxies": jobs is not None, "owner": owner}
    return SpecWork("library_scan", payload, work)


@register_handler("library_scan")
def _library_scan_handler(env: WorkerEnv, payload: dict[str, Any]) -> Callable[[JobContext], dict[str, Any]]:
    jobs = env.jobs if payload.get("proxies") else None
    return library_scan_work(env.media, payload["folder"], jobs=jobs, owner=payload.get("owner"), store=env.store)


def preview_range_work(media: MediaStore, plan: preview_range.RangePlan) -> Callable[[JobContext], dict[str, Any]]:
    """Render the preview chunk `plan` (`preview_range.render_range`; a chunk that is already cached just
    answers). Progress is `RENDER_STEPS` thousandths of the chunk; the result is the chunk's description
    `{project, revision, key, media, path, mime, start, end, duration, width, height, fps, source, bytes, cached}`.
    A cancelled job leaves no file."""

    def work(ctx: JobContext) -> dict[str, Any]:
        def on_progress(fraction: float) -> None:
            ctx.progress(round(fraction * RENDER_STEPS), RENDER_STEPS)

        return preview_range.render_range(media, plan, on_progress, ctx)

    return work
