"""HTTP API for the timeline ("compose") editor.

A separate router from the split editor's endpoints in `app.py`: it works on
timeline projects (`timeline.py`) stored in the browse root, not on the one
open video. Each request loads the project file, applies one operation from
`timeline_ops`, and saves it back, so the file on disk is always the truth
and the CLI/MCP can edit the same project.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict
from starlette.responses import Response

from split_video import (
    assets,
    captions,
    chapter_cards,
    chapters,
    export_modes,
    ocr,
    proxy,
    render_queue,
    scenes,
    timeline_ops,
    timeline_service,
    transcribe,
)
from split_video.editor.context import RequestContext, make_context_dependency
from split_video.editor.errors import ApiError, api_error
from split_video.editor.job_routes import cancel_job, job_of_kind
from split_video.editor.media_response import media_response
from split_video.editor.revisions import WRITE_RESPONSES, base_revision
from split_video.errors import RevisionConflictError
from split_video.ffmpeg import ProbeError
from split_video.history import HistoryState, Step
from split_video.job_work import RENDER_STEPS, render_work
from split_video.jobs import RENDER, JobInfo, JobQueue, UnknownJobError
from split_video.media_store import MediaError, MediaOutsideRootError, MediaStore
from split_video.store_provider import StoreProvider
from split_video.timeline import (
    AssetNotFoundError,
    OutputExistsError,
    OutsideRootError,
    Project,
    ProjectExistsError,
    ProjectNotFoundError,
    SourceNotFoundError,
    TimelineError,
)


class CropBox(BaseModel):
    """A crop rectangle as fractions of the source frame, origin at its top-left."""

    x: float
    y: float
    w: float
    h: float


class KeyframeOut(BaseModel):
    at: float  # seconds into the clip's source
    value: float


class ClipOut(BaseModel):
    index: int  # the clip's number in its track, from 1 (what CLI and MCP tools take)
    id: str
    asset: str  # the clip's asset id (see /assets); "" for a text clip or a media clip not yet linked
    source: str  # where the asset's file is now (last known path if it can't be found)
    in_point: float
    out_point: float
    start: float
    end: float
    duration: float
    source_duration: float | None  # None if the source file is missing
    gain: float
    muted: bool
    transition: str
    transition_duration: float
    fade_in: float = 0.0  # seconds the picture and sound ramp up from the clip's start
    fade_out: float = 0.0  # seconds they ramp down to its end
    speed: float = 1.0  # playback speed 0.25..4; `duration` is (out_point - in_point) / speed
    denoise: float = 0.0  # noise reduction strength 0..1 (0 = off)
    audio_tracks: list[int] = []  # 1-based audio stream numbers of the source the clip plays; [] = all of them
    duck: float = 0.0  # dB the clip's sound is lowered by while the main track is loud (speech); 0 = off
    x: float
    y: float
    scale: float
    opacity: float
    brightness: float
    contrast: float
    saturation: float
    crop: CropBox | None = None  # the part of the source frame shown; None = the full frame
    fit: str = "default"  # letterbox, crop, or default (the export's fit)
    kind: str
    text: str
    font_size: float
    color: str
    label: str = ""  # a main-track segment's name ("Song 2"); empty if it has none
    label_color: str | None = None  # the segment's band colour (`#rrggbb`) if it has one
    included: bool = True  # false: the segment is left out of an "each segment" export (the split flag)
    keyframes: dict[str, list[KeyframeOut]] = {}  # property -> keyframes (docs/edit-ops.md); empty: none
    link: str = ""  # id shared by the clips edited together (the picture and the detached sound); "" = not linked


class TrackOut(BaseModel):
    index: int  # the track's number, from 1
    id: str
    kind: str
    magnetic: bool
    clips: list[ClipOut]
    locked: bool = False  # the lane's lock toggle: no edit may touch its clips
    hidden: bool = False  # a hidden video track is not drawn in the preview or the export
    muted: bool = False  # a muted track is silent


class CanvasOut(BaseModel):
    ratio: str  # the project's output ratio: 16:9, 9:16 or 1:1 (16:9 until one is chosen)
    preset: str  # the export preset the ratio stands for
    needs_reframe: list[str]  # ids of main-track clips whose picture is not this shape (fit or crop them)


class ChapterOut(BaseModel):
    id: str
    title: str
    asset: str  # the recording the chapter is anchored to
    at: float  # seconds into that recording
    start: float | None  # seconds into the finished video; null when its moment was cut
    status: str  # "ok", or "removed" when no clip shows its moment (it returns if the cut is undone)


class MarkerOut(BaseModel):
    id: str
    name: str
    asset: str  # the recording the marker is anchored to
    at: float  # seconds into that recording
    start: float | None  # seconds into the finished video; null when its moment was cut
    status: str  # "ok", or "removed" when no clip shows its moment (it returns if the cut is undone)


class RegionOut(BaseModel):
    x: float
    y: float
    w: float
    h: float


class RedactionOut(BaseModel):
    id: str
    asset: str  # the recording the redaction is anchored to
    start: float  # seconds into that recording
    end: float
    kind: str  # blur, box, mute or bleep
    region: RegionOut | None  # fractions of the source frame; null for mute and bleep


class ChapterLineOut(BaseModel):
    id: str | None  # null for the chapter `intro_title` added
    start: float
    timestamp: str  # as pasted: m:ss, or h:mm:ss for a video of an hour or more
    title: str
    duration: float  # until the next chapter, or the end of the video


class ChapterProblemOut(BaseModel):
    code: str  # chapters.first_not_zero, chapters.too_few, chapters.too_short or chapters.same_second
    message: str
    chapter: str | None


class ChapterExportOut(BaseModel):
    ok: bool  # false while YouTube would ignore the list; `problems` says why
    text: str  # one "timestamp title" line per chapter, ready to paste into a description
    duration: float
    chapters: list[ChapterLineOut]
    problems: list[ChapterProblemOut]
    dropped: list[str]  # ids of chapters left out because their moment was cut


class HistoryOut(BaseModel):
    can_undo: bool
    can_redo: bool
    undo_label: str | None = None  # what the next undo reverts ("Split clip")
    redo_label: str | None = None


class ProjectOut(BaseModel):
    name: str
    # The project file's revision; send it back as the `If-Match` header on writes (see editor/revisions.py).
    revision: int = 0
    duration: float
    canvas: CanvasOut
    loudness: float | None = None  # LUFS the export is normalised to; null = levels as mixed
    chapters: list[ChapterOut] = []  # in order of time in the finished video; removed ones last
    markers: list[MarkerOut] = []  # in order of time in the finished video; removed ones last
    redactions: list[RedactionOut] = []  # hidden in every render and preview (docs/redactions.md)
    history: HistoryOut | None = None  # undo and redo (docs/revisions.md); null where it does not apply
    tracks: list[TrackOut]


class ProjectListOut(BaseModel):
    projects: list[str]


class CreateProjectRequest(BaseModel):
    name: str


class AudioTrackOut(BaseModel):
    index: int  # 1-based among the file's audio streams, the number a clip's `audio_tracks` uses
    codec: str | None = None
    channels: int | None = None
    language: str | None = None
    title: str | None = None


class AssetOut(BaseModel):
    id: str
    path: str  # the file's current location, relative to the browse root
    size: int
    mtime: float
    duration: float
    has_audio: bool
    audio_tracks: list[AudioTrackOut] | None = None  # null: not read yet (a file scanned before tracks were listed)
    has_video: bool
    width: int | None
    height: int | None
    fps: float | None
    copies: list[str]  # other paths known to hold the same bytes
    present: bool  # whether the file is at `path` with this content right now
    proxy: bool = False  # a current proxy exists (see /assets/{id}/proxy)
    thumbnails: bool = False  # a current thumbnail strip exists (see /assets/{id}/thumbnails)
    transcript: bool = False  # a current transcript exists (see /assets/{id}/transcript)
    scenes: bool = False  # current scene-change and activity signals exist (see /assets/{id}/scenes)
    ocr: bool = False  # current on-screen text exists (see /assets/{id}/ocr)


class AssetListOut(BaseModel):
    assets: list[AssetOut]


class RegisterAssetRequest(BaseModel):
    path: str  # relative to the browse root


class AddClipRequest(BaseModel):
    track_id: str | None = None  # defaults to the first video track
    path: str | None = None  # a file relative to the browse root; give exactly one of path and asset
    asset: str | None = None  # an asset id from /assets
    index: int | None = None  # position on the main track
    start: float | None = None  # seconds, on any other track
    in_point: float = 0.0
    out_point: float | None = None


class AddTrackRequest(BaseModel):
    kind: str


class MoveTrackRequest(BaseModel):
    to_index: int


class PlaceRequest(BaseModel):
    start: float | None = None
    track_id: str | None = None


class PropertiesRequest(BaseModel):
    """Any subset of a clip's gain/mute, overlay placement and colour adjustment."""

    gain: float | None = None
    muted: bool | None = None
    x: float | None = None
    y: float | None = None
    scale: float | None = None
    opacity: float | None = None
    brightness: float | None = None
    contrast: float | None = None
    saturation: float | None = None
    fade_in: float | None = None  # seconds, 0..10; fade_in + fade_out at most the clip's length
    fade_out: float | None = None
    speed: float | None = None  # 0.25..4, media clips only; the clip's length becomes (out - in) / speed
    denoise: float | None = None  # noise reduction strength 0..1; 0 = off
    # Audio streams of the source to play, mixed (1-based, see the asset's `audio_tracks`); `null` = all of them. Absent =
    # unchanged.
    audio_tracks: list[int] | None = None
    duck: float | None = None  # dB, 0..18; 0 turns ducking off
    # The part of the source frame to show; `null` removes the crop. Absent = unchanged.
    crop: CropBox | None = None
    fit: str | None = None  # letterbox, crop or default (the export's fit)


class AddTextRequest(BaseModel):
    text: str
    duration: float = 3.0
    start: float = 0.0
    font_size: float = 0.08
    color: str = "#ffffff"
    x: float = 0.5
    y: float = 0.85


class TextRequest(BaseModel):
    text: str | None = None
    font_size: float | None = None
    color: str | None = None


class TrimRequest(BaseModel):
    in_point: float | None = None
    out_point: float | None = None


class MoveRequest(BaseModel):
    to_index: int


class TransitionRequest(BaseModel):
    transition: str
    duration: float = 0.0


class CaptionRange(BaseModel):
    start: float
    end: float


class RenderRequest(BaseModel):
    output: str | None = None  # filename in the browse root; default "<name>-render.mp4"
    overwrite: bool = False
    # Output frame size in pixels (both or neither; even, 64..4096). Default: the first clip's size.
    width: int | None = None
    height: int | None = None
    # Export preset name (GET /presets): sets size, frame rate and encoder. An explicit width and height beat the
    # preset's size; precedence is explicit > preset > the first clip's size.
    preset: str | None = None
    # How a picture whose aspect differs from the frame is fitted: "letterbox" (default) or "crop".
    fit: str | None = None
    # Burned-in captions from the clips' transcripts: a style name (GET /caption-styles), true for the default
    # style, or false/null for none. The caption_* fields refine them (ignored without captions); captions are a
    # render option, not part of the timeline.
    captions: str | bool | None = None
    caption_range: CaptionRange | None = None  # timeline seconds; default the whole timeline
    caption_font_size: float | None = None  # fraction of the frame height, overrides the style's
    caption_highlight_color: str | None = None  # "#RRGGBB"
    caption_position: str | None = None  # top | middle | bottom
    caption_tracks: list[int] | None = None  # 1-based track numbers; default the main video track
    # A title card at each chapter start, with the chapter's title: "lower_third", "title_card", true (lower third) or
    # false/null for none. A render option, not part of the timeline; the preview frame takes the same option.
    chapter_cards: str | bool | None = None


class RenderQueueItem(RenderRequest):
    """One render of a batch: the same options as `RenderRequest`, plus the timeline to render."""

    project: str  # the timeline's name (GET /compose/projects)


class RenderQueueRequest(BaseModel):
    renders: list[RenderQueueItem]  # at most 50; queued in this order


class RenderQueueErrorOut(BaseModel):
    code: str  # the error catalogue's code, e.g. timeline.not_found, render.output_exists, ffmpeg.failed
    message: str
    fix: str | None = None  # what to do next (docs/errors.md)


class RenderQueueJobOut(BaseModel):
    index: int  # 1-based position in the batch
    job_id: str  # also usable with GET /jobs/{id}, GET /compose/render/{id} and POST /jobs/{id}/cancel
    output: str | None  # the file this render writes
    state: str  # queued | running | done | failed | cancelled
    progress: float  # 0.0..1.0
    error: RenderQueueErrorOut | None = None  # set when state is failed
    result: dict[str, Any] | None = None  # when done: name, output, duration, preset, fit, width, height, fps, captions
    started_at: float | None = None
    finished_at: float | None = None


class RenderQueueCounts(BaseModel):
    queued: int
    running: int
    done: int
    failed: int
    cancelled: int


class ExportClip(BaseModel):
    """One short of `POST /compose/export` mode `clips`: a span of the video and what names its file (`title`, else
    the first words of `text` or `excerpt`, else `clip-N`). Other keys, such as those `find_clips` returns, are ignored."""

    model_config = ConfigDict(extra="ignore")

    start: float
    end: float
    title: str | None = None
    text: str | None = None
    excerpt: str | None = None


class ExportCamera(BaseModel):
    """The camera tile of a screen recording, for mode clips: its region (all of x, y, w, h: fractions of the frame) or a
    hint for the detection (`corner`, `width`: its width as a share of the frame). Empty means detect it."""

    model_config = ConfigDict(extra="forbid")

    x: float | None = None
    y: float | None = None
    w: float | None = None
    h: float | None = None
    corner: str | None = None
    width: float | None = None


class ExportRequest(RenderRequest):
    """`POST /compose/export`: one export operation with a mode. The render options are those of a single render
    (`RenderRequest`); `output` applies to mode timeline."""

    mode: str  # segments | timeline | highlights | clips
    video: str | None = None  # segments, and timeline of the recording's own timeline: a path in the root
    project: str | None = None  # timeline: the timeline project's name
    timelines: list[str] | None = None  # highlights: the accepted highlights' timeline names
    # clips: spans of `video` to render as shorts; the `clips` of GET /assets/{id}/clips work as they are (extra keys ignored)
    clips: list[ExportClip] | None = None
    # clips: the camera tile (stacked layout); default: detect it; "none": centre crop, no detection, no warning
    camera: ExportCamera | Literal["none"] | None = None
    only: list[int] | None = None  # segments: segment numbers to write (overrides the include flags)
    output_dir: str | None = None  # a folder in the root; default <video>_split for segments, else beside the video
    precise: bool = False  # segments without render options: re-encode for frame-accurate cuts
    output_format: str | None = None  # segments without render options: force a container/codec
    manifest: bool = False  # segments: also write manifest.json beside the files


class RenderQueueOut(BaseModel):
    mode: str | None = None  # set by POST /compose/export: the export mode
    batch_id: str | None  # null for the whole queue (GET /compose/render-queue)
    concurrency: int  # renders that run at once; the rest wait as queued
    total: int
    counts: RenderQueueCounts
    finished: bool  # nothing is queued or running any more
    jobs: list[RenderQueueJobOut]  # in request order


class ExportWarning(BaseModel):
    code: str
    message: str
    fix: str | None = None


class ExportOut(RenderQueueOut):
    """`POST /compose/export`: the batch plus what the export decided (mode clips: stacked or centre-crop layout)."""

    layout: str | None = None  # clips: "stacked" (screen above camera) or "crop" (centre crop); null for other modes
    camera: dict[str, float] | None = None  # clips: the camera region used
    warnings: list[ExportWarning] = []


class RenderStartOut(BaseModel):
    job_id: str


class RenderStatusOut(BaseModel):
    status: str
    progress: float
    output: str | None = None
    error: str | None = None
    # What was used, once the render has finished (the same JSON as the CLI and MCP).
    name: str | None = None
    duration: float | None = None
    preset: str | None = None
    fit: str | None = None
    width: int | None = None
    height: int | None = None
    fps: int | None = None
    # Caption report once finished (null when no captions were asked for): style, clips_with_transcript,
    # clips_without (clip ids), words, lines, events.
    captions: dict[str, Any] | None = None
    # Loudness report of a finished render with a loudness target: `{target, measured, true_peak}` in LUFS / dBTP
    # (measured is the mix before normalising; null when it was silent).
    loudness: dict[str, Any] | None = None
    # Warnings of a finished render (absent when none): `{code, message, ...}`, e.g. `preset.over_length`.
    warnings: list[dict[str, Any]] | None = None


def project_out(media: MediaStore, name: str, project: Project, history: HistoryState | None = None) -> ProjectOut:
    return ProjectOut.model_validate(timeline_service.describe(media, name, project, history=history))


def asset_out(book: assets.AssetBook, a: assets.Asset) -> AssetOut:
    """One asset row as the API shows it, with which derived data exists."""
    return AssetOut(
        **a.summary(book.present(a)),
        **proxy.flags(book.media, a),
        transcript=transcribe.has_transcript(book.media, a),
        scenes=scenes.has_scenes(book.media, a),
        ocr=ocr.has_ocr(book.media, a),
    )


def _http(exc: TimelineError) -> ApiError:
    """The HTTP status that best matches a timeline failure."""
    if isinstance(exc, ProjectNotFoundError | SourceNotFoundError | AssetNotFoundError):
        status = 404
    elif isinstance(exc, ProjectExistsError | OutputExistsError):
        status = 409
    elif isinstance(exc, OutsideRootError):
        status = 400
    else:
        status = 422
    return api_error(status, exc)


def make_router(provider: StoreProvider, jobs: JobQueue) -> APIRouter:
    router = APIRouter()
    ctx_dep = Depends(make_context_dependency(provider))

    def respond(ctx: RequestContext, name: str, action: Callable[[], Project]) -> ProjectOut:
        try:
            project = action()
            return project_out(ctx.media, name, project, ctx.store.history_state("timeline", name))
        except RevisionConflictError:
            raise  # the app's handler answers it: 409 with the current revision
        except TimelineError as exc:
            raise _http(exc) from None

    def asset_error(exc: Exception) -> HTTPException:
        if isinstance(exc, MediaOutsideRootError):
            return HTTPException(status_code=400, detail="path escapes the browse root")
        if isinstance(exc, ProbeError):
            return api_error(422, exc)
        return api_error(404, exc)

    @router.get("/assets", response_model=AssetListOut)
    def list_assets(ctx: RequestContext = ctx_dep) -> AssetListOut:
        """The workspace's asset table: every media file a timeline clip has used, by content-derived id."""
        with assets.open_book(ctx.media) as book:
            return AssetListOut(assets=[asset_out(book, a) for a in book.list()])

    @router.post("/assets/register", response_model=AssetOut)
    def register_asset(request: RegisterAssetRequest, ctx: RequestContext = ctx_dep) -> AssetOut:
        """Add the file at `path` to the asset table (idempotent; the same bytes at another path are the same asset)."""
        try:
            with assets.open_book(ctx.media) as book:
                return asset_out(book, book.register(request.path))
        except (TimelineError, MediaError, ProbeError) as exc:
            raise asset_error(exc) from None

    @router.get("/assets/{asset_id}/reframe", response_model=CropBox)
    def reframe_asset(
        asset_id: str,
        aspect: str = "9:16",
        center_x: float = 0.5,
        center_y: float = 0.5,
        zoom: float = 1.0,
        ctx: RequestContext = ctx_dep,
    ) -> CropBox:
        """The crop rectangle (fractions of the frame) of the largest `aspect` region of the asset's picture,
        centred on (`center_x`, `center_y`) and zoomed in by `zoom`: what to pass as a clip's `crop`."""
        try:
            with assets.open_book(ctx.media) as book:
                row = book.require(asset_id)
        except TimelineError as exc:
            raise asset_error(exc) from None
        try:
            if not row.width or not row.height:
                raise TimelineError(f"asset {asset_id} has no picture to crop")
            aspect_w, aspect_h = timeline_ops.parse_aspect(aspect)
            return CropBox(
                **timeline_ops.crop_for_aspect(row.width, row.height, aspect_w, aspect_h, center_x, center_y, zoom)
            )
        except TimelineError as exc:
            raise _http(exc) from None

    @router.get("/assets/{asset_id}", response_model=AssetOut)
    def get_asset(asset_id: str, ctx: RequestContext = ctx_dep) -> AssetOut:
        """One asset; if its file was renamed or moved it is found again and the table updated."""
        try:
            with assets.open_book(ctx.media) as book:
                book.require(asset_id)
                try:
                    row = book.locate(asset_id)
                except SourceNotFoundError:
                    row = book.require(asset_id)  # missing: still describe it, with present=false
                return asset_out(book, row)
        except TimelineError as exc:
            raise asset_error(exc) from None

    @router.get("/compose/projects", response_model=ProjectListOut)
    def list_projects(ctx: RequestContext = ctx_dep) -> ProjectListOut:
        return ProjectListOut(projects=ctx.store.list_timelines())

    @router.post("/compose/projects", response_model=ProjectOut)
    def create_project(request: CreateProjectRequest, ctx: RequestContext = ctx_dep) -> ProjectOut:
        return respond(ctx, request.name, lambda: timeline_service.create_project(ctx.store, request.name))

    @router.get("/compose/projects/{name}", response_model=ProjectOut)
    def get_project(name: str, ctx: RequestContext = ctx_dep) -> ProjectOut:
        return respond(ctx, name, lambda: timeline_service.load_existing(ctx.store, name, ctx.media))

    @router.get("/compose/projects/{name}/chapters/export", response_model=ChapterExportOut)
    def export_chapters(name: str, intro_title: str | None = None, ctx: RequestContext = ctx_dep) -> dict[str, Any]:
        """The chapters as a paste-ready YouTube list, checked against YouTube's rules (see `chapters.export`)."""
        try:
            return chapters.export(timeline_service.load_existing(ctx.store, name, ctx.media), intro_title)
        except TimelineError as exc:
            raise _http(exc) from None

    @router.post("/compose/projects/{name}/clips", response_model=ProjectOut, responses=WRITE_RESPONSES)
    def add_clip(
        name: str, request: AddClipRequest, base: int | None = Depends(base_revision), ctx: RequestContext = ctx_dep
    ) -> ProjectOut:
        return respond(
            ctx,
            name,
            lambda: timeline_service.add_clip(
                ctx.store,
                ctx.media,
                name,
                request.path,
                asset=request.asset,
                track_id=request.track_id,
                index=request.index,
                start=request.start,
                in_point=request.in_point,
                out_point=request.out_point,
                base_revision=base,
            ),
        )

    @router.patch("/compose/projects/{name}/clips/{clip_id}", response_model=ProjectOut, responses=WRITE_RESPONSES)
    def trim_clip(
        name: str,
        clip_id: str,
        request: TrimRequest,
        base: int | None = Depends(base_revision),
        ctx: RequestContext = ctx_dep,
    ) -> ProjectOut:
        return respond(
            ctx,
            name,
            lambda: timeline_service.trim_clip(
                ctx.store,
                ctx.media,
                name,
                clip_id,
                in_point=request.in_point,
                out_point=request.out_point,
                base_revision=base,
            ),
        )

    @router.post("/compose/projects/{name}/tracks", response_model=ProjectOut, responses=WRITE_RESPONSES)
    def add_track(
        name: str, request: AddTrackRequest, base: int | None = Depends(base_revision), ctx: RequestContext = ctx_dep
    ) -> ProjectOut:
        return respond(
            ctx, name, lambda: timeline_service.add_track(ctx.store, name, request.kind, ctx.media, base_revision=base)
        )

    @router.delete("/compose/projects/{name}/tracks/{track_id}", response_model=ProjectOut, responses=WRITE_RESPONSES)
    def remove_track(
        name: str, track_id: str, base: int | None = Depends(base_revision), ctx: RequestContext = ctx_dep
    ) -> ProjectOut:
        return respond(
            ctx, name, lambda: timeline_service.remove_track(ctx.store, name, track_id, ctx.media, base_revision=base)
        )

    @router.post(
        "/compose/projects/{name}/tracks/{track_id}/move", response_model=ProjectOut, responses=WRITE_RESPONSES
    )
    def move_track(
        name: str,
        track_id: str,
        request: MoveTrackRequest,
        base: int | None = Depends(base_revision),
        ctx: RequestContext = ctx_dep,
    ) -> ProjectOut:
        return respond(
            ctx,
            name,
            lambda: timeline_service.move_track(
                ctx.store, name, track_id, request.to_index, ctx.media, base_revision=base
            ),
        )

    @router.patch(
        "/compose/projects/{name}/clips/{clip_id}/properties", response_model=ProjectOut, responses=WRITE_RESPONSES
    )
    def set_properties(
        name: str,
        clip_id: str,
        request: PropertiesRequest,
        base: int | None = Depends(base_revision),
        ctx: RequestContext = ctx_dep,
    ) -> ProjectOut:
        changes = request.model_dump(exclude_none=True, exclude={"crop"})
        if "crop" in request.model_fields_set:  # an explicit null removes the crop
            changes["crop"] = None if request.crop is None else request.crop.model_dump()
        if "audio_tracks" in request.model_fields_set:  # an explicit null goes back to every audio stream
            changes["audio_tracks"] = request.audio_tracks
        return respond(
            ctx,
            name,
            lambda: timeline_service.set_clip_properties(
                ctx.store, name, clip_id, media=ctx.media, base_revision=base, **changes
            ),
        )

    @router.post(
        "/compose/projects/{name}/tracks/{track_id}/text", response_model=ProjectOut, responses=WRITE_RESPONSES
    )
    def add_text(
        name: str,
        track_id: str,
        request: AddTextRequest,
        base: int | None = Depends(base_revision),
        ctx: RequestContext = ctx_dep,
    ) -> ProjectOut:
        options = request.model_dump(exclude={"text", "duration"})
        return respond(
            ctx,
            name,
            lambda: timeline_service.add_text_clip(
                ctx.store,
                name,
                track_id,
                request.text,
                request.duration,
                media=ctx.media,
                base_revision=base,
                **options,
            ),
        )

    @router.patch("/compose/projects/{name}/clips/{clip_id}/text", response_model=ProjectOut, responses=WRITE_RESPONSES)
    def set_text(
        name: str,
        clip_id: str,
        request: TextRequest,
        base: int | None = Depends(base_revision),
        ctx: RequestContext = ctx_dep,
    ) -> ProjectOut:
        changes = request.model_dump(exclude_none=True, exclude={"crop"})
        if "crop" in request.model_fields_set:  # an explicit null removes the crop
            changes["crop"] = None if request.crop is None else request.crop.model_dump()
        return respond(
            ctx,
            name,
            lambda: timeline_service.set_text_properties(
                ctx.store, name, clip_id, media=ctx.media, base_revision=base, **changes
            ),
        )

    @router.post("/compose/projects/{name}/clips/{clip_id}/place", response_model=ProjectOut, responses=WRITE_RESPONSES)
    def place_clip(
        name: str,
        clip_id: str,
        request: PlaceRequest,
        base: int | None = Depends(base_revision),
        ctx: RequestContext = ctx_dep,
    ) -> ProjectOut:
        return respond(
            ctx,
            name,
            lambda: timeline_service.place_clip(
                ctx.store,
                name,
                clip_id,
                start=request.start,
                track_id=request.track_id,
                media=ctx.media,
                base_revision=base,
            ),
        )

    @router.post("/compose/projects/{name}/clips/{clip_id}/move", response_model=ProjectOut, responses=WRITE_RESPONSES)
    def move_clip(
        name: str,
        clip_id: str,
        request: MoveRequest,
        base: int | None = Depends(base_revision),
        ctx: RequestContext = ctx_dep,
    ) -> ProjectOut:
        return respond(
            ctx,
            name,
            lambda: timeline_service.move_clip(
                ctx.store, name, clip_id, request.to_index, ctx.media, base_revision=base
            ),
        )

    @router.delete("/compose/projects/{name}/clips/{clip_id}", response_model=ProjectOut, responses=WRITE_RESPONSES)
    def remove_clip(
        name: str, clip_id: str, base: int | None = Depends(base_revision), ctx: RequestContext = ctx_dep
    ) -> ProjectOut:
        return respond(
            ctx, name, lambda: timeline_service.remove_clip(ctx.store, name, clip_id, ctx.media, base_revision=base)
        )

    @router.put(
        "/compose/projects/{name}/clips/{clip_id}/transition", response_model=ProjectOut, responses=WRITE_RESPONSES
    )
    def set_transition(
        name: str,
        clip_id: str,
        request: TransitionRequest,
        base: int | None = Depends(base_revision),
        ctx: RequestContext = ctx_dep,
    ) -> ProjectOut:
        return respond(
            ctx,
            name,
            lambda: timeline_service.set_transition(
                ctx.store, name, clip_id, request.transition, request.duration, ctx.media, base_revision=base
            ),
        )

    def step(name: str, direction: Step, base: int | None, ctx: RequestContext) -> ProjectOut:
        return respond(ctx, name, lambda: ctx.store.step_history("timeline", name, direction, base))

    @router.post("/compose/projects/{name}/undo", response_model=ProjectOut, responses=WRITE_RESPONSES)
    def undo(name: str, base: int | None = Depends(base_revision), ctx: RequestContext = ctx_dep) -> ProjectOut:
        """Undo the latest edit (any writer's) by saving the state before it as a new revision. 422 `history.empty`
        when there is nothing to undo; `history` on the project says in advance."""
        return step(name, "undo", base, ctx)

    @router.post("/compose/projects/{name}/redo", response_model=ProjectOut, responses=WRITE_RESPONSES)
    def redo(name: str, base: int | None = Depends(base_revision), ctx: RequestContext = ctx_dep) -> ProjectOut:
        """Redo the edit the last undo reverted, as a new revision. 422 `history.empty` when there is none."""
        return step(name, "redo", base, ctx)

    @router.post("/compose/projects/{name}/render", response_model=RenderStartOut)
    def start_render(name: str, request: RenderRequest, ctx: RequestContext = ctx_dep) -> RenderStartOut:
        try:
            caption_request = captions.request(
                request.captions,
                request.caption_range.model_dump() if request.caption_range else None,
                request.caption_font_size,
                request.caption_highlight_color,
                request.caption_position,
                request.caption_tracks,
            )
            cards = chapter_cards.request(request.chapter_cards)
            project, filename, out_id = timeline_service.plan_render(
                ctx.store,
                ctx.media,
                name,
                request.output,
                request.overwrite,
                request.width,
                request.height,
                request.preset,
                request.fit,
                caption_request,
                cards,
            )
        except TimelineError as exc:
            raise _http(exc) from None

        work = render_work(
            project, ctx.media, out_id, filename, request.width, request.height, request.preset, request.fit, name,
            caption_request,
        )  # fmt: skip
        job_id = jobs.submit(RENDER, work, label=filename, total=RENDER_STEPS, owner=ctx.principal.id)
        return RenderStartOut(job_id=job_id)

    def queue_http(exc: Exception) -> ApiError:
        if isinstance(exc, render_queue.UnknownBatchError | UnknownJobError):
            return api_error(404, exc)
        return api_error(422, exc)

    @router.post("/compose/render-queue", response_model=RenderQueueOut)
    def queue_renders(request: RenderQueueRequest, ctx: RequestContext = ctx_dep) -> RenderQueueOut:
        """Queue several renders at once (the timelines in `renders`, each with the options of a single render) and
        return the batch: one job per render, in order. At most `concurrency` run at the same time; the rest wait.
        A render that cannot start (unknown timeline, bad preset, output exists) comes back already `failed` and does
        not affect the others, and neither does one that fails later. Poll the batch with
        `GET /compose/render-queue/{batch_id}`."""
        items = [r.model_dump(exclude_unset=True) for r in request.renders]
        try:
            return RenderQueueOut(
                **render_queue.submit_batch(jobs, ctx.store, ctx.media, items, principal=ctx.principal)
            )
        except render_queue.RenderQueueError as exc:
            raise queue_http(exc) from None

    @router.post("/compose/export", response_model=ExportOut)
    def export_modes_route(request: ExportRequest, ctx: RequestContext = ctx_dep) -> ExportOut:
        """Export with one of three modes and return the render queue's batch (poll and cancel it with
        `/compose/render-queue/{batch_id}`): `segments` writes each included segment of `video` as its own file,
        `timeline` renders the whole timeline as one `<project>.mp4`, `highlights` renders each timeline in
        `timelines` (the accepted highlights) as a vertical short, `clips` renders each `{start, end, title}` span of
        `video` (for instance the `clips` of `GET /assets/{id}/clips`) as a vertical short named after its title. A file that cannot be written comes back already
        `failed` with code, message and fix and does not stop the others."""
        media = ctx.media
        try:
            video = None
            if request.video is not None:
                video = media.resolve_user_path(request.video)
                if not media.is_file(video):
                    raise SourceNotFoundError(f"video not found: {request.video}")
            options = export_modes.RenderOptions(
                width=request.width,
                height=request.height,
                preset=request.preset,
                fit=request.fit,
                captions=request.captions,
                caption_range=None if request.caption_range is None else request.caption_range.model_dump(),
                caption_font_size=request.caption_font_size,
                caption_highlight_color=request.caption_highlight_color,
                caption_position=request.caption_position,
                caption_tracks=request.caption_tracks,
            )
            return ExportOut(
                **export_modes.submit_export(
                    jobs,
                    ctx.store,
                    media,
                    request.mode,
                    video=video,
                    project_name=request.project,
                    timelines=request.timelines,
                    clips=None if request.clips is None else [c.model_dump(exclude_none=True) for c in request.clips],
                    camera=request.camera
                    if request.camera is None or isinstance(request.camera, str)
                    else request.camera.model_dump(exclude_none=True),
                    only=request.only,
                    output=request.output,
                    output_dir=request.output_dir,
                    overwrite=request.overwrite,
                    precise=request.precise,
                    output_format=request.output_format,
                    manifest=request.manifest,
                    options=options,
                    principal=ctx.principal,
                )
            )
        except MediaOutsideRootError as exc:
            raise api_error(403, exc) from None
        except (TimelineError, ValueError) as exc:
            raise _http(exc) from None

    @router.get("/compose/render-queue", response_model=RenderQueueOut)
    def render_queue_overview(ctx: RequestContext = ctx_dep) -> RenderQueueOut:
        """Every render this server still remembers (all batches and single renders), in the order queued."""
        return RenderQueueOut(**render_queue.queue_status(jobs, ctx.principal))

    @router.get("/compose/render-queue/{batch_id}", response_model=RenderQueueOut)
    def render_queue_batch(batch_id: str, ctx: RequestContext = ctx_dep) -> RenderQueueOut:
        try:
            return RenderQueueOut(**render_queue.batch_status(jobs, batch_id, ctx.principal))
        except render_queue.RenderQueueError as exc:
            raise queue_http(exc) from None

    @router.post("/compose/render-queue/{batch_id}/cancel", response_model=RenderQueueOut)
    def render_queue_cancel(batch_id: str, ctx: RequestContext = ctx_dep) -> RenderQueueOut:
        """Cancel every render of the batch that has not finished: queued ones never start, running ones have ffmpeg
        terminated and their partial output deleted. Idempotent. Cancel just one with `POST /jobs/{job_id}/cancel`."""
        try:
            return RenderQueueOut(**render_queue.cancel_renders(jobs, batch_id=batch_id, viewer=ctx.principal))
        except render_queue.RenderQueueError as exc:
            raise queue_http(exc) from None

    def render_out(job: JobInfo) -> RenderStatusOut:
        summary = job.result or {}
        return RenderStatusOut(
            # The polling shape predates queued/cancelled: queued reads as running, and a cancelled
            # render reports status "cancelled" with error "cancelled".
            status="running" if job.state == "queued" else job.state,
            progress=job.fraction,
            output=summary.get("output"),
            name=summary.get("name"),
            duration=summary.get("duration"),
            preset=summary.get("preset"),
            fit=summary.get("fit"),
            width=summary.get("width"),
            height=summary.get("height"),
            fps=summary.get("fps"),
            captions=summary.get("captions"),
            loudness=summary.get("loudness"),
            warnings=summary.get("warnings"),
            error="cancelled" if job.state == "cancelled" else job.error,
        )

    @router.get("/compose/render/{job_id}", response_model=RenderStatusOut)
    def render_status(job_id: str, ctx: RequestContext = ctx_dep) -> RenderStatusOut:
        return render_out(job_of_kind(jobs, job_id, RENDER, ctx.principal))

    @router.post("/compose/render/{job_id}/cancel", response_model=RenderStatusOut)
    def render_cancel(job_id: str, ctx: RequestContext = ctx_dep) -> RenderStatusOut:
        """Stop a render: ffmpeg is terminated and the partial output file deleted (the same as
        `POST /jobs/{job_id}/cancel`, answering in the polling shape)."""
        return render_out(cancel_job(jobs, job_id, RENDER, ctx.principal))

    return router


def make_media_router(provider: StoreProvider) -> APIRouter:
    router = APIRouter()
    ctx_dep = Depends(make_context_dependency(provider))

    @router.get("/media/file")
    def media_file(path: str, request: Request, ctx: RequestContext = ctx_dep) -> Response:
        """A video under the browse root, for the compose page's preview player."""
        try:
            media_id = ctx.media.resolve(path)
        except MediaOutsideRootError:
            raise HTTPException(status_code=400, detail="path escapes the browse root") from None
        if not ctx.media.is_file(media_id):
            raise HTTPException(status_code=404, detail="file not found")
        return media_response(ctx.media, media_id, request)

    @router.get("/media/asset/{asset_id}")
    def media_asset(asset_id: str, request: Request, ctx: RequestContext = ctx_dep) -> Response:
        """The file of an asset (see /assets), found by id even if it was renamed since."""
        try:
            media_id = assets.media_id_of(ctx.media, asset_id)
        except (TimelineError, MediaError) as exc:
            raise api_error(404, exc) from None
        return media_response(ctx.media, media_id, request)

    return router
