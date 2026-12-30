"""FastAPI app for the browser-based split-point editor."""

from __future__ import annotations

import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from starlette.responses import RedirectResponse, Response

from split_video import project as split_project
from split_video.editor.account_routes import make_router as make_account_router
from split_video.editor.admin_routes import make_router as make_admin_router
from split_video.editor.auth import (
    PUBLIC_PATHS,
    SECURITY_DESCRIPTION,
    SECURITY_SCHEME,
    UNAUTHORIZED_RESPONSES,
    Authenticator,
    AuthMiddleware,
    Unauthorized,
    authenticator_from_env,
    current_principal,
    principal_dependency,
    unauthorized_response,
)
from split_video.editor.auth_routes import make_public_router as make_public_auth_router
from split_video.editor.auth_routes import make_router as make_auth_router
from split_video.editor.cache import ClassificationCache, SilenceCache, WaveformCache
from split_video.editor.camera_link import make_router as make_camera_link_router
from split_video.editor.caption_styles import make_router as make_caption_styles_router
from split_video.editor.classify import ClassificationRegion
from split_video.editor.cleanup import make_router as make_cleanup_router
from split_video.editor.clips import make_router as make_clips_router
from split_video.editor.compose import make_media_router as make_compose_media_router
from split_video.editor.compose import make_router as make_compose_router
from split_video.editor.condensed_plan import make_router as make_condensed_plan_router
from split_video.editor.contact_sheet import make_router as make_contact_sheet_router
from split_video.editor.context import RequestContext, make_context_dependency
from split_video.editor.dead_stretches import make_router as make_dead_stretches_router
from split_video.editor.describe import make_router as make_describe_router
from split_video.editor.downloads import make_router as make_downloads_router
from split_video.editor.errors import (
    ERROR_RESPONSE,
    ApiError,
    ApiErrorOut,
    api_error,
    api_error_handler,
    limit_error_handler,
    validation_error_handler,
)
from split_video.editor.events import EventBus, EventsConfig
from split_video.editor.events import make_router as make_events_router
from split_video.editor.frames import make_router as make_frames_router
from split_video.editor.highlights import make_router as make_highlights_router
from split_video.editor.highlights_video import make_router as make_highlights_video_router
from split_video.editor.identity_auth import HostedAuth, IdentityAuth
from split_video.editor.job_routes import cancel_job, job_of_kind
from split_video.editor.job_routes import make_router as make_jobs_router
from split_video.editor.library import make_router as make_library_router
from split_video.editor.media_report import make_router as make_media_report_router
from split_video.editor.media_response import media_response
from split_video.editor.not_speaker import make_router as make_not_speaker_router
from split_video.editor.ocr import make_router as make_ocr_router
from split_video.editor.ops import make_router as make_ops_router
from split_video.editor.plan import make_router as make_plan_router
from split_video.editor.presets import make_router as make_presets_router
from split_video.editor.preview import make_router as make_preview_router
from split_video.editor.preview_range import make_router as make_preview_range_router
from split_video.editor.proxies import make_router as make_proxies_router
from split_video.editor.publish_metadata import make_router as make_publish_metadata_router
from split_video.editor.queue_depth import make_router as make_queue_depth_router
from split_video.editor.reframe import make_router as make_reframe_router
from split_video.editor.report_routes import make_router as make_report_router
from split_video.editor.revisions import WRITE_RESPONSES, base_revision, conflict_response
from split_video.editor.scenes import make_router as make_scenes_router
from split_video.editor.schemas import (
    PROJECT_PATH_DESCRIPTION,
    AnalyzeStartResponse,
    AnalyzeStatusResponse,
    BrowseEntryOut,
    BrowseResponse,
    ClassificationRegionOut,
    ClassificationResponse,
    DetectRequest,
    DetectResponse,
    OpenRequest,
    ProjectSaveRequest,
    RethresholdRequest,
    SegmentOut,
    SegmentsRequest,
    SegmentsResponse,
    SessionResponse,
    SilenceIntervalOut,
    StateParams,
    StateResponse,
    WaveformResponse,
    WhoAmIOut,
)
from split_video.editor.search import make_router as make_search_router
from split_video.editor.secrets import make_router as make_secrets_router
from split_video.editor.sections import make_router as make_sections_router
from split_video.editor.share_routes import make_router as make_share_router
from split_video.editor.splits import make_router as make_splits_router
from split_video.editor.thumbnails import make_router as make_thumbnails_router
from split_video.editor.time_index import make_router as make_time_index_router
from split_video.editor.transcripts import make_router as make_transcripts_router
from split_video.editor.trash_routes import make_router as make_trash_router
from split_video.editor.uploads import make_router as make_uploads_router
from split_video.editor.usage import make_router as make_usage_router
from split_video.editor.video_timeline import make_router as make_video_timeline_router
from split_video.editor.waveform import make_router as make_waveform_router
from split_video.errors import RevisionConflictError
from split_video.identity import LOCAL_PRINCIPAL, Principal
from split_video.job_work import analysis_summary, analysis_work
from split_video.jobs import (
    ANALYSIS,
    DEFAULT_MAX_WORKERS,
    PREVIEW_RANGE,
    RENDER,
    InProcessJobQueue,
    JobInfo,
    JobQueue,
    check_render_concurrency,
    render_concurrency_from_env,
)
from split_video.limits import Governor, LimitError
from split_video.local_media_store import LocalMediaStore
from split_video.local_store import LocalProjectStore
from split_video.media_store import MediaNotFoundError, MediaOutsideRootError, MediaStore
from split_video.reports import ReportService
from split_video.segments import Segment, compute_segments
from split_video.silence import SilenceInterval
from split_video.store import ProjectStore, SavedSegment
from split_video.store_provider import SharedStoreProvider, StoreProvider

# Output of `npm run build` in frontend/ (gitignored; built by the Docker image and the release job). Served at
# /app/; `/` and the old page URLs redirect there (docs/adr/0004-frontend-stack-and-structure.md).
STATIC_APP_DIR = Path(__file__).parent / "static_app"
APP_PREFIX = "/app"
APP_ASSETS_PREFIX = f"{APP_PREFIX}/assets/"
APP_NOT_BUILT_HINT = "The new editor is not built. Run `npm ci && npm run build` in frontend/ (see docs/frontend.md)."

# Every JSON/media route lives under this prefix; it is the documented,
# versioned surface (see openapi.json at the repo root).
API_PREFIX = "/api/v1"


@dataclass
class _ProjectState:
    """Everything the editor holds in memory for one source video.

    One instance per resolved source path, owned by the app's project
    registry (see `create_app`); nothing here is shared between projects.
    """

    source: str  # the video's media id in the `MediaStore`
    # The project's id in the `ProjectStore`: the same id (the video's path relative to the browse root).
    project_id: str
    total_duration: float
    cache: SilenceCache
    waveform_cache: WaveformCache
    classification_cache: ClassificationCache
    # The saved segments and revision are not held here: the project file is the truth (the CLI and
    # MCP server edit it too), so every state response reads it afresh from the store.
    lock: threading.Lock = field(default_factory=threading.Lock)


def _build_project_state(source: str, project_id: str, media: MediaStore) -> _ProjectState:
    return _ProjectState(
        source=source,
        project_id=project_id,
        total_duration=media.probe(source).duration,
        cache=SilenceCache(media, source),
        waveform_cache=WaveformCache(media, source),
        classification_cache=ClassificationCache(media, source),
    )


def _legacy_status(info: JobInfo) -> str:
    """The `status` the per-kind polling endpoints have always reported: `queued` reads as `running`
    (the job has been accepted and is not finished); `cancelled` is the one new value."""
    return "running" if info.state == "queued" else info.state


def _legacy_error(info: JobInfo) -> str | None:
    return "cancelled" if info.state == "cancelled" else info.error


def create_app(
    root: Path,
    defaults: StateParams,
    store: ProjectStore | None = None,
    media: MediaStore | None = None,
    jobs: JobQueue | None = None,
    events: EventsConfig | None = None,
    provider: StoreProvider | None = None,
    authenticator: Authenticator | None = None,
    render_concurrency: int | None = None,
    identity: HostedAuth | None = None,
    governor: Governor | None = None,
    reports: ReportService | None = None,
) -> FastAPI:
    """`root` is either a video file to open immediately (the historical
    `split-video edit <file>` behavior, unchanged) or a directory to pick a
    video from via the in-browser file picker. Projects are read and written
    through `store` and media (sources, outputs, caches) through `media`; by default
    both are local-disk stores rooted at the browse root. Export, analysis and render run as jobs on
    `jobs`, by default an in-process thread-pool queue owned (and shut down) by the app. `events` tunes the
    `/api/v1/events` stream (poll, keepalive and throttle intervals); the bus is `app.state.events`.

    Every request is made by a `Principal`, decided by `authenticator` (default: from the environment, see
    `editor/auth.py`: local single-user mode with no checks unless `SPLIT_VIDEO_TOKEN` is set). Routes get
    their stores from `provider` for that principal; `store`/`media` are the shorthand for a provider that
    returns the same two stores to everyone (give one or the other, not both). `render_concurrency` caps the renders
    that run at once on the default queue (default: `SPLIT_VIDEO_RENDER_CONCURRENCY`, else 2; ignored with `jobs`).
    `governor` (hosted) rate-limits and counts requests (`limits.py`). `identity` turns on hosted sign-in (`editor/identity_auth.py`): requests are then made by signed-in users and the
    default authenticator is `IdentityAuth`; without it the `/auth/*` routes answer 501."""
    # `version` is the API version, not the package version, so the committed
    # openapi.json only changes when the API does.
    own_jobs = jobs is None
    projects: dict[tuple[str, str], _ProjectState] = {}  # (principal id, source media id)
    projects_lock = threading.Lock()
    if jobs is None:
        # Renders are capped (SPLIT_VIDEO_RENDER_CONCURRENCY, default 2), preview chunks run one at a time, and the pool
        # has one worker more than both, so a full queue of renders never keeps a proxy or an analysis from starting.
        renders = (
            render_concurrency_from_env()
            if render_concurrency is None
            else check_render_concurrency(render_concurrency)
        )
        jobs = InProcessJobQueue(
            max_workers=max(DEFAULT_MAX_WORKERS, renders + 2), kind_limits={RENDER: renders, PREVIEW_RANGE: 1}
        )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        bus.close()  # end open event streams (the server's own shutdown hook does this earlier, see serve.py)
        if own_jobs and isinstance(jobs, InProcessJobQueue):
            jobs.shutdown()  # stop running ffmpeg processes with the server

    app = FastAPI(
        title="split-video editor",
        version="1",
        description=(
            "The split-video editor API. Whole timelines are built from one JSON edit plan with "
            "`PUT /api/v1/compose/projects/{name}/plan`; its JSON Schema is served at `GET /api/v1/schemas/edit-plan` "
            "and documented in docs/edit-plan.md. Incremental edits are batched, atomically and with dry-run, with "
            "`POST /api/v1/compose/projects/{name}/ops` (schema at `GET /api/v1/schemas/edit-ops`, docs/edit-ops.md)."
        ),
        lifespan=lifespan,
        responses={
            404: {"model": ApiErrorOut, "description": ERROR_RESPONSE},
            501: {"model": ApiErrorOut, "description": ERROR_RESPONSE},
        },
    )
    if authenticator is None:
        authenticator = IdentityAuth(identity) if identity is not None else authenticator_from_env()
    app.state.authenticator = authenticator
    app.state.governor = governor

    @app.exception_handler(Unauthorized)
    async def unauthorized(request: Request, exc: Unauthorized) -> Response:
        return unauthorized_response()

    # Under /api/ nothing is routed before the caller is authenticated (a no-op in local mode).
    app.add_middleware(AuthMiddleware, authenticator=authenticator, governor=governor)

    app.add_exception_handler(ApiError, api_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(LimitError, limit_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, validation_error_handler)  # type: ignore[arg-type]

    @app.exception_handler(PermissionError)
    async def not_writable(request: Request, exc: PermissionError) -> Response:
        return await api_error_handler(request, api_error(403, exc))

    @app.exception_handler(RevisionConflictError)
    async def revision_conflict(request: Request, exc: RevisionConflictError) -> Response:
        return conflict_response(exc)

    # Routes are declared on these two routers (no prefix) and mounted under /api/v1 below.
    api = APIRouter()
    media_routes = APIRouter()

    # index.html is the only unhashed file of the built app and names the hashed assets, so a stale copy would
    # reach for assets that no longer exist: it is never cached. Hashed files under /app/assets/ are immutable.
    @app.middleware("http")
    async def no_store_for_static_assets(request: Request, call_next):
        response = await call_next(request)
        path = request.url.path
        if path.startswith(APP_ASSETS_PREFIX) and response.status_code == 200:
            # Vite content-hashes everything under /app/assets/, so these are safe to cache forever. index.html
            # (the only file naming the hashes) falls through to no-store below.
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        elif not path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    browse_root = root.parent if root.is_file() else root
    if provider is not None and (store is not None or media is not None):
        raise ValueError("give either provider or store/media, not both")
    if provider is None:
        provider = SharedStoreProvider(
            store if store is not None else LocalProjectStore(browse_root.resolve()),
            media if media is not None else LocalMediaStore(browse_root.resolve()),
        )
    app.state.stores = provider
    request_context = make_context_dependency(provider)
    context_dependency = Depends(request_context)
    # Registry of per-project state, keyed by canonical source media id and built
    # lazily on first use. The project id a client sends is the video's path
    # relative to the browse root; there is no "currently open" file.
    default_project_id = root.name if root.is_file() else None

    def _open_project_ids() -> list[str]:
        with projects_lock:
            return [p.project_id for p in projects.values()]

    # The bus watches one store: the local principal's. Project events of a per-principal provider's other
    # stores are not reported (a documented limitation; project events carry no owner either).
    bus = EventBus(jobs, provider.project_store(LOCAL_PRINCIPAL), _open_project_ids, events)
    app.state.events = bus

    def _segments_out(segments: list[SavedSegment]) -> list[SegmentOut]:
        return [
            SegmentOut(
                index=i + 1,
                start=s.start,
                end=s.end,
                duration=s.end - s.start,
                label=s.label,
                color=s.color,
                included=s.included,
                export_name=s.export_name,
            )
            for i, s in enumerate(segments)
        ]

    def _to_saved(segments: list[Segment]) -> list[SavedSegment]:
        """Bare core `Segment`s (e.g. fresh silence detection) as
        `SavedSegment`s with default (unset) editor metadata."""
        return [SavedSegment(start=s.start, end=s.end) for s in segments]

    def _silences_out(silences: list[SilenceInterval]) -> list[SilenceIntervalOut]:
        return [SilenceIntervalOut(start=s.start, end=s.end) for s in silences]

    def _resolve(media: MediaStore, path: str) -> str:
        try:
            media_id = media.resolve(path)
        except MediaOutsideRootError:
            raise HTTPException(status_code=400, detail="path escapes the browse root")
        if not media.is_file(media_id):
            raise HTTPException(status_code=404, detail="file not found")
        return media_id

    def _get_project(ctx: RequestContext, path: str) -> _ProjectState:
        """The state for project `path`, built on first use (probing and the caches)."""
        media = ctx.media
        source = _resolve(media, path)
        key = (ctx.principal.id, source)
        with projects_lock:
            project = projects.get(key)
        if project is None:
            # The id is the canonical (symlink-resolved) source id,
            # so a symlinked video keeps its project beside the real file.
            built = _build_project_state(source, source, media)  # outside the lock: probes with ffmpeg
            with projects_lock:
                project = projects.setdefault(key, built)
        return project

    def project_dep(
        path: str = Query(..., description=PROJECT_PATH_DESCRIPTION), ctx: RequestContext = context_dependency
    ) -> _ProjectState:
        return _get_project(ctx, path)

    project_dependency = Depends(project_dep)

    def _state_response(ctx: RequestContext, project: _ProjectState, path: str) -> StateResponse:
        store, media = ctx.store, ctx.media
        # A never-saved project has no segments: the frontend's onboarding step proposes them (#16).
        saved = split_project.load_saved(store, project.project_id)
        return StateResponse(
            filename=media.name(project.source),
            duration=project.total_duration,
            video_url=f"{API_PREFIX}/media/source?path={quote(path, safe='/')}",
            params=defaults,
            silences=[],
            segments=_segments_out(saved.value or []),
            resumed=saved.value is not None,
            revision=saved.revision,
        )

    @api.get("/session", response_model=SessionResponse)
    def get_session() -> SessionResponse:
        # No per-server "open file": this only tells the frontend which file
        # (if any) the server was started on, so it can open it directly.
        return SessionResponse(
            file_open=default_project_id is not None,
            filename=default_project_id,
            path=default_project_id,
        )

    @api.get("/browse", response_model=BrowseResponse)
    def browse(path: str = "", ctx: RequestContext = context_dependency) -> BrowseResponse:
        try:
            listing = ctx.media.list_dir(path)
        except MediaOutsideRootError:
            raise HTTPException(status_code=400, detail="path escapes the browse root")
        except MediaNotFoundError:
            raise HTTPException(status_code=404, detail="directory not found")
        return BrowseResponse(
            cwd=listing.cwd,
            parent=listing.parent,
            entries=[BrowseEntryOut(name=e.name, path=e.path, is_dir=e.is_dir) for e in listing.entries],
        )

    @api.post("/open", response_model=StateResponse)
    def open_file(request: OpenRequest, ctx: RequestContext = context_dependency) -> StateResponse:
        return _state_response(ctx, _get_project(ctx, request.path), request.path)

    @api.get("/state", response_model=StateResponse)
    def get_state(
        path: str = Query(..., description=PROJECT_PATH_DESCRIPTION), ctx: RequestContext = context_dependency
    ) -> StateResponse:
        return _state_response(ctx, _get_project(ctx, path), path)

    @api.post("/project", response_model=StateResponse, responses=WRITE_RESPONSES)
    def save_current_project(
        request: ProjectSaveRequest,
        path: str = Query(..., description=PROJECT_PATH_DESCRIPTION),
        base: int | None = Depends(base_revision),
        ctx: RequestContext = context_dependency,
    ) -> StateResponse:
        """Replace the project's segments. Send `If-Match` with the revision they were edited from;
        409 `revision_conflict` if the project changed since (the response says its current revision)."""
        project = _get_project(ctx, path)
        segments = [
            SavedSegment(
                start=s.start,
                end=s.end,
                label=s.label,
                color=s.color,
                included=s.included,
                export_name=s.export_name,
            )
            for s in request.segments
        ]
        split_project.save_segments(ctx.store, project.project_id, segments, base, media=ctx.media)
        return _state_response(ctx, project, path)

    @media_routes.get("/media/source")
    def get_media(
        request: Request, project: _ProjectState = project_dependency, ctx: RequestContext = context_dependency
    ) -> Response:
        return media_response(ctx.media, project.source, request)

    @api.post("/detect", response_model=DetectResponse)
    def detect(request: DetectRequest, project: _ProjectState = project_dependency) -> DetectResponse:
        silences = project.cache.get_raw_silences(request.silence_threshold)
        return DetectResponse(silences=_silences_out(silences))

    @api.get("/waveform", response_model=WaveformResponse)
    def waveform(project: _ProjectState = project_dependency) -> WaveformResponse:
        peaks = project.waveform_cache.get_peaks()
        return WaveformResponse(buckets=peaks.buckets)

    def _region_out(region: ClassificationRegion) -> ClassificationRegionOut:
        return ClassificationRegionOut(
            start=region.start,
            end=region.end,
            bucket=region.bucket,
            score=region.score,
            secondary=region.secondary,
            scores=region.bucket_scores,
        )

    def _classification_out(cache: ClassificationCache, analyzed: bool) -> ClassificationResponse:
        return ClassificationResponse(
            analyzed=analyzed,
            regions=[_region_out(r) for r in cache.get_regions()],
            lanes={bucket: [_region_out(r) for r in regions] for bucket, regions in cache.get_lanes().items()},
            thresholds=cache.get_thresholds(),
        )

    @api.post("/analyze", response_model=AnalyzeStartResponse)
    def analyze(
        project: _ProjectState = project_dependency, ctx: RequestContext = context_dependency
    ) -> AnalyzeStartResponse:
        media, owner = ctx.media, ctx.principal.id
        cache = project.classification_cache
        if cache.is_analyzed:
            # Already have a result — this session, or loaded from a
            # sidecar cache on disk. Report a job that's already "done"
            # instead of re-decoding audio and rerunning inference.
            return AnalyzeStartResponse(
                job_id=jobs.record_done(
                    ANALYSIS, result=analysis_summary(cache), label=media.name(project.source), owner=owner
                )
            )
        work = analysis_work(media, project.source, cache, cache.get_thresholds())
        return AnalyzeStartResponse(job_id=jobs.submit(ANALYSIS, work, label=media.name(project.source), owner=owner))

    @api.get("/analyze/{job_id}", response_model=AnalyzeStatusResponse)
    def analyze_status(job_id: str, ctx: RequestContext = context_dependency) -> AnalyzeStatusResponse:
        job = job_of_kind(jobs, job_id, ANALYSIS, ctx.principal)
        return AnalyzeStatusResponse(
            status=_legacy_status(job), completed=int(job.completed), total=int(job.total), error=_legacy_error(job)
        )

    @api.post("/analyze/{job_id}/cancel", response_model=AnalyzeStatusResponse)
    def analyze_cancel(job_id: str, ctx: RequestContext = context_dependency) -> AnalyzeStatusResponse:
        """Stop an analysis job (the same as `POST /jobs/{job_id}/cancel`, answering in the polling shape)."""
        job = cancel_job(jobs, job_id, ANALYSIS, ctx.principal)
        return AnalyzeStatusResponse(
            status=_legacy_status(job), completed=int(job.completed), total=int(job.total), error=_legacy_error(job)
        )

    @api.get("/classification", response_model=ClassificationResponse)
    def classification(project: _ProjectState = project_dependency) -> ClassificationResponse:
        cache = project.classification_cache
        return _classification_out(cache, cache.is_analyzed)

    @api.post("/classification/thresholds", response_model=ClassificationResponse)
    def rethreshold_classification(
        request: RethresholdRequest, project: _ProjectState = project_dependency
    ) -> ClassificationResponse:
        cache = project.classification_cache
        try:
            cache.rethreshold(request.thresholds)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        return _classification_out(cache, True)

    @api.post("/segments", response_model=SegmentsResponse)
    def segments_endpoint(request: SegmentsRequest) -> SegmentsResponse:
        silences = [SilenceInterval(start=s.start, end=s.end) for s in request.silences]
        computed = compute_segments(
            silences,
            request.duration,
            request.min_silence_duration,
            request.min_song_length,
            request.padding,
        )
        return SegmentsResponse(segments=_segments_out(_to_saved(computed)))

    api.include_router(make_jobs_router(jobs))
    api.include_router(make_compose_router(provider, jobs))
    media_routes.include_router(make_compose_media_router(provider))

    @api.get("/whoami", response_model=WhoAmIOut)
    def whoami(principal: Principal = principal_dependency) -> WhoAmIOut:
        """The principal this request is made as; use it to check that a token works."""
        return WhoAmIOut(
            id=principal.id, name=principal.name, kind=principal.kind, auth_required=authenticator.required
        )

    # Every router goes in with the principal dependency (belt and braces with `AuthMiddleware`) and the
    # documented 401, so a route added to any of them is protected without doing anything.
    guard: dict = {"dependencies": [Depends(current_principal)], "responses": UNAUTHORIZED_RESPONSES}
    app.include_router(api, prefix=API_PREFIX, **guard)
    app.include_router(media_routes, prefix=API_PREFIX, **guard)
    app.include_router(make_public_auth_router(identity), prefix=API_PREFIX)  # sign-in itself: no credentials yet
    app.include_router(make_auth_router(identity), prefix=API_PREFIX, **guard)
    app.include_router(make_admin_router(identity), prefix=API_PREFIX, **guard)
    app.include_router(make_account_router(provider, identity), prefix=API_PREFIX, **guard)
    app.include_router(make_report_router(provider, reports), prefix=API_PREFIX, **guard)
    app.include_router(make_trash_router(provider), prefix=API_PREFIX, **guard)
    app.include_router(make_share_router(provider, identity), prefix=API_PREFIX, **guard)
    app.include_router(make_events_router(bus), prefix=API_PREFIX, **guard)
    app.include_router(make_library_router(provider, jobs), prefix=API_PREFIX, **guard)
    app.include_router(make_uploads_router(provider, hosted=identity is not None), prefix=API_PREFIX, **guard)
    app.include_router(make_downloads_router(provider, jobs), prefix=API_PREFIX, **guard)
    app.include_router(
        make_usage_router(
            identity.service if identity else None,
            governor.meter if governor else None,
            (lambda principal: governor.quota.report(provider.media_store(principal)))
            if governor is not None and governor.quota is not None
            else None,
        ),
        prefix=API_PREFIX,
        **guard,
    )
    app.include_router(make_queue_depth_router(jobs), prefix=API_PREFIX, **guard)
    app.include_router(make_splits_router(provider, jobs), prefix=API_PREFIX, **guard)
    app.include_router(make_video_timeline_router(provider), prefix=API_PREFIX, **guard)
    app.include_router(make_proxies_router(provider, jobs), prefix=API_PREFIX, **guard)
    app.include_router(make_transcripts_router(provider, jobs), prefix=API_PREFIX, **guard)
    app.include_router(make_scenes_router(provider, jobs), prefix=API_PREFIX, **guard)
    app.include_router(make_ocr_router(provider, jobs), prefix=API_PREFIX, **guard)
    app.include_router(make_describe_router(provider, jobs), prefix=API_PREFIX, **guard)
    app.include_router(make_search_router(provider), prefix=API_PREFIX, **guard)
    app.include_router(make_time_index_router(provider), prefix=API_PREFIX, **guard)
    app.include_router(make_media_report_router(provider, jobs), prefix=API_PREFIX, **guard)
    app.include_router(make_highlights_router(provider), prefix=API_PREFIX, **guard)
    app.include_router(make_dead_stretches_router(provider), prefix=API_PREFIX, **guard)
    app.include_router(make_sections_router(provider), prefix=API_PREFIX, **guard)
    app.include_router(make_publish_metadata_router(provider), prefix=API_PREFIX, **guard)
    app.include_router(make_not_speaker_router(provider), prefix=API_PREFIX, **guard)
    app.include_router(make_camera_link_router(provider), prefix=API_PREFIX, **guard)
    app.include_router(make_secrets_router(provider), prefix=API_PREFIX, **guard)
    app.include_router(make_clips_router(provider), prefix=API_PREFIX, **guard)
    app.include_router(make_condensed_plan_router(provider), prefix=API_PREFIX, **guard)
    app.include_router(make_highlights_video_router(provider, jobs), prefix=API_PREFIX, **guard)
    app.include_router(make_frames_router(provider), prefix=API_PREFIX, **guard)
    app.include_router(make_preview_router(provider), prefix=API_PREFIX, **guard)
    app.include_router(make_preview_range_router(provider, jobs), prefix=API_PREFIX, **guard)
    app.include_router(make_thumbnails_router(provider), prefix=API_PREFIX, **guard)
    app.include_router(make_waveform_router(provider, jobs), prefix=API_PREFIX, **guard)
    app.include_router(make_contact_sheet_router(provider), prefix=API_PREFIX, **guard)
    app.include_router(make_plan_router(provider), prefix=API_PREFIX, **guard)
    app.include_router(make_ops_router(provider), prefix=API_PREFIX, **guard)
    app.include_router(make_cleanup_router(provider), prefix=API_PREFIX, **guard)
    app.include_router(make_presets_router(), prefix=API_PREFIX, **guard)
    app.include_router(make_reframe_router(provider), prefix=API_PREFIX, **guard)
    app.include_router(make_caption_styles_router(), prefix=API_PREFIX, **guard)
    default_openapi = app.openapi

    def openapi() -> dict:
        if app.openapi_schema is None:
            schema = default_openapi()
            schema.setdefault("components", {}).setdefault("securitySchemes", {})[SECURITY_SCHEME] = {
                "type": "http",
                "scheme": "bearer",
                "description": SECURITY_DESCRIPTION,
            }
            schema["security"] = [{SECURITY_SCHEME: []}]
            for public in PUBLIC_PATHS:
                for operation in schema["paths"].get(public, {}).values():
                    operation["security"] = []  # sign-in is reachable without credentials
        return app.openapi_schema

    app.openapi = openapi  # type: ignore[method-assign]

    async def to_app(request: Request) -> Response:
        return RedirectResponse(f"{APP_PREFIX}/", status_code=307)

    # The built Svelte app. No build means no mount (and nothing written into the directory): /app/ answers 404
    # with the hint instead.
    if (STATIC_APP_DIR / "index.html").is_file():
        app.add_route(APP_PREFIX, to_app, include_in_schema=False)
        app.mount(APP_PREFIX, StaticFiles(directory=STATIC_APP_DIR, html=True), name="static_app")
    else:

        async def app_not_built(request: Request) -> Response:
            return Response(APP_NOT_BUILT_HINT + "\n", status_code=404, media_type="text/plain")

        app.add_route(APP_PREFIX, app_not_built, include_in_schema=False)
        app.add_route(f"{APP_PREFIX}/{{path:path}}", app_not_built, include_in_schema=False)

    # The old editor pages are gone; their URLs lead to the app.
    for old_path in ("/", "/index.html", "/compose.html"):
        app.add_route(old_path, to_app, include_in_schema=False)

    return app
