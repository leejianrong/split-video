"""MCP server: lets an agent drive split-video's project file directly.

A thin adapter over `split_video.project` — the same functions the browser
editor and the CLI subcommands call — so there is no running `edit` server
to start or keep in sync. Every tool reads and writes the video's
`<video>.split-video-timeline.json` sidecar (the video's timeline project; an old
`.split-video-project.json` is migrated into it on the first edit); whatever an agent does here is
what the editor shows the next time it opens that video, and vice versa.

Run it over stdio with `split-video mcp [--root DIR]`. Tools only touch
files under `--root` (default: the current directory); a path that resolves
outside it is refused. Segment and split numbers are 1-based, as in the
editor's segment table (split 1 is the cut between segments 1 and 2).

Revisions: every project (split or timeline) has a revision number, shown as
`revision` in every result and incremented by each save. Editing tools take an
optional `base_revision`. If you pass it and the project has changed since (a
human in the editor, another agent), the tool fails with a JSON error
`{"error": "revision_conflict", "current_revision": N, "base_revision": M,
"message": ...}` and writes nothing: re-read the project, re-apply your change
and retry with base_revision=N. If you omit it the edit is applied to the
latest version (atomically, so it never loses another writer's change, but it
isn't checked against what you last saw).
"""

from __future__ import annotations

import functools
import inspect
import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, Protocol

import anyio.to_thread
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import ValidationError

from split_video import (
    agent_guide,
    assets,
    camera_link,
    chapters,
    contact_sheet,
    dead_stretches,
    describe,
    downloads,
    edit_ops,
    edit_plan,
    export_modes,
    frames,
    highlight_review,
    highlights,
    library,
    media_report,
    not_speaker,
    ocr,
    presets,
    preview,
    project,
    proxy,
    publish_metadata,
    queue_depth,
    redact_secrets,
    reframe,
    render_queue,
    resumable_upload,
    scenes,
    search,
    secret_scan,
    sections,
    speech_cleanup,
    thumbnails,
    time_index,
    timeline,
    timeline_service,
    transcribe,
    transcript_digest,
    transcript_search,
)
from split_video import captions as captions_module
from split_video import chapter_cards as chapter_cards_module
from split_video import clips as clips_engine
from split_video import condensed_plan as condensed_engine
from split_video import highlights_video as highlights_video_engine
from split_video import preview_range as preview_range_module
from split_video import project as project_module
from split_video import trash as trash_module
from split_video.editor.cache import ClassificationCache
from split_video.editor.job_routes import CANCEL_WAIT_SECONDS, job_out, wait_for_job
from split_video.error_catalogue import ErrorInfo, argument_error, error_dict
from split_video.history import Step
from split_video.identity import LOCAL_PRINCIPAL, Principal
from split_video.identity_service import IdentityError
from split_video.job_work import (
    analysis_work,
    describe_work,
    ocr_work,
    proxy_work,
    scene_work,
    submit_split,
    transcribe_work,
)
from split_video.jobs import (
    ANALYSIS,
    DESCRIBE,
    OCR,
    PROXY,
    RENDER,
    SCENE_ANALYSIS,
    TRANSCRIPTION,
    InProcessJobQueue,
    JobQueue,
    check_render_concurrency,
    render_concurrency_from_env,
)
from split_video.local_media_store import LocalMediaStore
from split_video.local_store import LocalProjectStore
from split_video.media_store import MediaNotFoundError, MediaOutsideRootError, MediaStore
from split_video.reports import ReportService
from split_video.shares import DEFAULT_SHARE_DAYS, ShareService
from split_video.store import HistoryKind, ProjectStore
from split_video.timeline import OutsideRootError, SourceNotFoundError, TimelineError

_READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
_EDITS_PROJECT = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
_REPLACES_PROJECT = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)

INSTRUCTIONS = """\
Split a long recording of back-to-back songs into one file per song.

New to this server? Read the resource guide://agent (or use the prompts highlights_workflow, vertical_short,
recover_from_error): the order of calls that works for highlights and vertical shorts, with limits and costs.

Typical flow: list_videos -> propose_splits (apply=true saves them) ->
list_segments to review -> add_split / move_split / remove_split /
label_segment to fix them -> export. analyze_audio adds a music/speech/
applause classification (slow on long recordings) to help judge boundaries.

Videos are paths relative to the server's root directory. Segments and
splits are numbered from 1; split N is the cut between segments N and N+1.
Times are seconds. Edits are saved immediately to the video's
.split-video-timeline.json file (migrating an old .split-video-project.json), which the visual editor also reads.

Every project has a `revision` (in each result). Pass it back as `base_revision`
on an edit to be sure nobody changed the project since you read it: on a
revision_conflict error, re-read, re-apply your change and retry with the
current_revision from the error. Without base_revision an edit applies to the
latest version.

Separately, timeline projects combine clips from several videos into one:
list_timelines / create_timeline -> add_clip_to_timeline (video paths as
for list_videos) -> trim_timeline_clip / move_timeline_clip /
remove_timeline_clip / set_timeline_transition -> show_timeline to review ->
render_timeline (`captions` burns in word-highlighted captions from the clips' transcripts: transcribe_asset
first, styles in list_caption_styles). Clips are numbered from 1 in track order.
For several renders at once (a highlight reel plus shorts), queue_renders runs them in the background a few at a
time; check them with render_queue_status and stop them with cancel_renders.

Clips reference media by asset id (a_ plus 16 hex digits), not path: list_assets shows
the ids, paths and stream info of every file in the library (scan_library adds a folder's
media; a timeline clip's file is added too), and
add_clip_to_timeline takes either a video path or an asset id. Timeline results show
each clip's asset id and its file's current path, so a renamed file is found again.

For overlays, titles and audio, add_timeline_track makes extra tracks (numbered as
in show_timeline; track 1 is the main video track); add_clip_to_timeline with
track/start places clips on them, place_timeline_clip moves them,
set_timeline_clip sets volume, position, opacity and colour, and
add_timeline_text puts titles over the picture. Later video tracks draw on top.

undo and redo step through a project's edit history (show_timeline reports `history`); each is a new revision.
"""


def error_text(exc: BaseException) -> str:
    """The tool error for any failure: the error catalogue's payload (docs/errors.md) as JSON, so an agent reads
    `code` and `fix` instead of parsing prose. A stale write also keeps the `error`, `current_revision` and
    `base_revision` keys it always had."""
    return json.dumps(error_dict(exc))


def structured_errors(fn):
    """`fn` as a tool whose every failure is a `ToolError` carrying `error_text`. A `ToolError` the tool raised itself
    (a bad combination of arguments) is a `request.invalid` error with its message."""

    def fail(exc: Exception) -> ToolError:
        if isinstance(exc, ToolError):
            text = str(exc)
            if text.startswith("{") and '"code"' in text:
                return exc
            exc = ValueError(text)
        return ToolError(error_text(exc))

    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            try:
                return await fn(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001 - every failure becomes a structured tool error
                raise fail(exc) from None

    else:

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001 - every failure becomes a structured tool error
                raise fail(exc) from None

    return wrapper


def invalid_arguments(tool: str, exc: ValidationError) -> ErrorInfo:
    """`request.invalid` for arguments that did not match the tool's input schema (the engine never ran)."""
    problems = []
    for item in exc.errors():
        name = ".".join(str(part) for part in item["loc"]) or "arguments"
        got = item.get("input")
        shown = "" if item["type"] == "missing" else f" (got {type(got).__name__})"
        problems.append({"argument": name, "problem": f"{item['msg']}{shown}", "type": item["type"]})
    return argument_error(f"{tool}", problems)


class RenderUsesQueueError(Exception):
    error_code = "render.use_queue"


class ToolPolicy(Protocol):
    """Who may use which tool (hosted mode, `mcp_hosted.py`): `check` raises a `ToolError` for a refused call and
    `visible` hides tools the caller could not call from `tools/list`. Local mode has no policy."""

    def check(self, name: str) -> None: ...

    def visible(self, name: str) -> bool: ...


class _StructuredServer(MCPServer):
    """An `MCPServer` whose argument-validation failures carry the error catalogue's payload too, not pydantic's dump
    (a tool's own failures are handled by `structured_errors`; the arguments are checked before the tool runs)."""

    policy: ToolPolicy | None = None
    read_only: frozenset[str] = frozenset()  # filled while the tools are registered (`create_server`)

    async def list_tools(self):  # type: ignore[no-untyped-def,override]
        tools = await super().list_tools()
        policy = self.policy
        return tools if policy is None else [t for t in tools if policy.visible(t.name)]

    async def call_tool(self, name, arguments, context=None):  # type: ignore[no-untyped-def,override]
        if self.policy is not None:
            self.policy.check(name)
        try:
            return await super().call_tool(name, arguments, context)
        except ToolError as exc:
            if isinstance(exc.__cause__, ValidationError):
                text = json.dumps(invalid_arguments(name, exc.__cause__).to_dict())
                raise ToolError(f"Error executing tool {name}: {text}") from None
            raise


def create_server(
    root: Path,
    store: ProjectStore | None = None,
    media: MediaStore | None = None,
    jobs: JobQueue | None = None,
    render_concurrency: int | None = None,
    policy: ToolPolicy | None = None,
    instructions: str = INSTRUCTIONS,
    inline_render: bool = True,
    caller: Callable[[], Principal] | None = None,
    usage: Callable[[int, str | None], dict[str, Any]] | None = None,
    reports: ReportService | None = None,
    shares: ShareService | None = None,
    depth: Callable[[], dict[str, Any]] | None = None,
) -> MCPServer:
    """`store` and `media` default to local-disk stores under `root` (sidecar
    files next to the videos); tests pass in-memory ones. Queued renders (`queue_renders`) run on `jobs`, by
    default an in-process queue for the life of the server that runs `render_concurrency` of them at once
    (default: `SPLIT_VIDEO_RENDER_CONCURRENCY`, else 2). The hosted process passes stores, a job queue and a `policy`
    that answer for whoever is calling (`mcp_hosted.py`); `root` is then unused. `inline_render=False` (hosted: no ffmpeg
    inside the API process) makes `render_timeline` refuse and point at `queue_renders`, which runs on the job queue.
    `caller` answers who is calling (hosted); without it jobs have no owner and everything is the local user's. `usage`
    (hosted) builds the report `get_usage` returns; `reports` (hosted) takes what `report_content` files; `shares` (hosted) keeps the links `create_share` makes. `depth` builds
    the report `get_queue_depth` returns (default: this server's own `jobs`). With `inline_render=False` the heavy tools
    (transcribe_asset, analyze_audio, analyze_scenes, ocr_asset, describe_asset, prepare_asset) queue a job for a worker instead."""
    root = root.resolve()
    if jobs is None:
        limit = (
            render_concurrency_from_env()
            if render_concurrency is None
            else check_render_concurrency(render_concurrency)
        )
        jobs = InProcessJobQueue(max_workers=limit, kind_limits={RENDER: limit})
    store = store if store is not None else LocalProjectStore(root)
    media = media if media is not None else LocalMediaStore(root)

    def principal() -> Principal | None:
        """The caller to record as a job's owner (None locally: jobs have no owner, as ever)."""
        return None if caller is None else caller()

    def viewer() -> Principal:
        return principal() or LOCAL_PRINCIPAL

    def queued(kind: str, work: Any, label: str) -> dict[str, Any]:
        """Hosted: the heavy tools hand their work to the job queue (a worker runs it, never this process) and answer
        `{job_id, kind, queued}` like `split_by_silence`; follow it with get_job, stop it with cancel_job."""
        return {"job_id": jobs.submit(kind, work, label=label), "kind": kind, "queued": True}

    server = _StructuredServer("split-video", instructions=instructions)
    server.policy = policy
    register_tool = server.tool

    def tool(*args: Any, **kwargs: Any):
        """`server.tool`, with every failure of the tool turned into the structured error (see `error_text`)."""
        decorate = register_tool(*args, **kwargs)
        annotations = kwargs.get("annotations")

        def register(fn):
            if annotations is not None and annotations.read_only_hint:
                server.read_only |= {kwargs.get("name") or fn.__name__}
            return decorate(structured_errors(fn))

        return register

    server.tool = tool  # type: ignore[method-assign]

    @server.resource(agent_guide.GUIDE_URI, name="agent_guide", mime_type="text/markdown")
    def agent_guide_resource() -> str:
        """The agent guide (SKILL.md): the order of tool calls that works, limits, costs, errors, what not to do."""
        return agent_guide.guide_text()

    server.prompt(name="highlights_workflow")(agent_guide.highlights_workflow)
    server.prompt(name="vertical_short")(agent_guide.vertical_short)
    server.prompt(name="recover_from_error")(agent_guide.recover_from_error)

    def resolve(video: str) -> str:
        """A video's canonical media id (also its id in the project store)."""
        try:
            media_id = media.resolve_user_path(video)
        except MediaOutsideRootError:
            raise OutsideRootError(f"{video} is outside the allowed root directory") from None
        if not media.is_file(media_id):
            raise SourceNotFoundError(f"video not found: {video}")
        return media_id

    def current_segments(source: str) -> list:
        return project.current_segments(store, media, source)

    def edit(source: str, change, base_revision: int | None):
        """Apply `change` to the saved segments atomically; returns them and the new revision."""
        saved = project.edit_segments(store, media, source, change, base_revision)
        return saved.value, saved.revision

    async def run(fn, *args, **kwargs):
        """Run blocking work (ffmpeg, YAMNet) off the event loop, turning the
        anticipated failures into a tool error the model can read."""
        return await anyio.to_thread.run_sync(lambda: fn(*args, **kwargs))

    def result(source: str, segments: list, revision: int, **extra: Any) -> dict[str, Any]:
        return {
            "video": source,
            "revision": revision,
            **extra,
            "segments": project.describe_segments(segments),
        }

    @server.tool(annotations=_READ_ONLY)
    async def list_videos(directory: str = "") -> dict[str, Any]:
        """List the videos and folders under `directory` (relative to the root; empty = the root),
        noting which videos already have saved splits."""
        try:
            listing = await anyio.to_thread.run_sync(media.list_dir, directory)
        except MediaOutsideRootError:
            raise OutsideRootError(f"{directory} is outside the allowed root directory") from None
        except MediaNotFoundError:
            raise SourceNotFoundError(f"directory not found: {directory}") from None
        return {
            "directory": listing.cwd,
            "entries": [
                {
                    "path": e.path,
                    "type": "directory" if e.is_dir else "video",
                    **({} if e.is_dir else {"has_project": project.has_project(store, e.path)}),
                }
                for e in listing.entries
            ],
        }

    @server.tool(annotations=_READ_ONLY)
    async def list_segments(video: str) -> dict[str, Any]:
        """Show a video's saved segments (start/end/label/color/included/export_name), or the whole
        recording as one segment with saved=false if nothing has been saved yet."""
        source = resolve(video)
        saved = project.has_project(store, source)
        loaded = await run(project.load_versioned, store, media, source)
        return result(source, loaded.value, loaded.revision, saved=saved)

    @server.tool(annotations=_REPLACES_PROJECT)
    async def propose_splits(
        video: str,
        silence_threshold: float = -35.0,
        min_silence_duration: float = 2.0,
        min_song_length: float = 30.0,
        padding: float = 0.15,
        label_prefix: str | None = None,
        apply: bool = False,
        base_revision: int | None = None,
    ) -> dict[str, Any]:
        """Propose splits by detecting silent gaps between songs. With apply=false (default) this only
        returns the proposal; apply=true saves it as the project, REPLACING any saved splits, labels and
        exclusions. silence_threshold is in dB; the other numbers are seconds. If it finds too few or too
        many songs, adjust silence_threshold (try -30 to -40) or min_song_length and call again. `label_prefix`
        (for example "Song") labels the pieces "Song 1", "Song 2" and so on. With apply=true,
        `base_revision` (optional) makes the save fail with revision_conflict if the project changed since."""
        source = resolve(video)
        segments = await run(
            project.propose_segments,
            media,
            source,
            silence_threshold=silence_threshold,
            min_silence_duration=min_silence_duration,
            min_song_length=min_song_length,
            padding=padding,
            label_prefix=label_prefix,
        )
        if apply:
            revision = await run(project.save_segments, store, source, segments, base_revision, media)
        else:
            revision = await run(project.current_revision, store, source)
        return result(source, segments, revision, applied=apply)

    @server.tool(annotations=_REPLACES_PROJECT)
    async def split_by_silence(
        video: str,
        silence_threshold: float = -35.0,
        min_silence_duration: float = 2.0,
        min_song_length: float = 30.0,
        padding: float = 0.15,
        label_prefix: str | None = None,
        base_revision: int | None = None,
    ) -> dict[str, Any]:
        """Split `video` at its silent gaps and SAVE the pieces as its segments, REPLACING any saved splits, labels
        and exclusions. Like `POST /assets/{id}/split` it queues a `split` job and returns `{job_id}` at once; follow
        it with get_job (the job's `result` is `{video, segments (count), revision, labels}`), stop it with
        cancel_job (nothing is saved). `base_revision` (optional): the job fails with revision.conflict if the
        project changed since. A recording without audio is refused up front."""
        source = resolve(video)
        job_id = await run(
            submit_split,
            jobs,
            media,
            store,
            source,
            silence_threshold=silence_threshold,
            min_silence_duration=min_silence_duration,
            min_song_length=min_song_length,
            padding=padding,
            label_prefix=label_prefix,
            base_revision=base_revision,
        )
        return {"job_id": job_id}

    @server.tool(annotations=_READ_ONLY)
    async def get_job(job_id: str, wait_seconds: float = 0) -> dict[str, Any]:
        """One job by id (from split_by_silence), the shape of `GET /jobs/{id}`: `state` (queued, running, done, error,
        cancelled), `fraction` 0..1, `message`, `result` once done, `error_info {code, message, fix}` when it failed.
        Poll it until `state` is done, error or cancelled; it stays available until the server restarts. With
        `wait_seconds` (up to 30) the call returns as soon as the job has finished, or after that long with its current
        state: one call of 25 seconds replaces a polling loop (`GET /jobs/{id}?wait=25`)."""
        return job_out(await run(wait_for_job, jobs, job_id, wait_seconds)).model_dump()

    @server.tool(annotations=_REPLACES_PROJECT)
    async def cancel_job(job_id: str) -> dict[str, Any]:
        """Stop a job (from split_by_silence): a queued one never starts, a running one stops and saves nothing. Waits
        a few seconds for it to end and returns it as get_job does. Idempotent; a finished job is returned unchanged."""

        def cancel() -> Any:
            info = jobs.cancel(job_id)
            return info if info.finished else jobs.wait(job_id, CANCEL_WAIT_SECONDS)

        return job_out(await run(cancel)).model_dump()

    @server.tool(annotations=_EDITS_PROJECT)
    async def add_asset_to_video(
        video: str, asset: str, position: int | None = None, base_revision: int | None = None
    ) -> dict[str, Any]:
        """Add the library asset `asset` (an id from list_assets) as a clip on `video`'s own main video track, the
        timeline the editor shows (`POST /project/clips`). `position` (from 1) inserts it there, default the end.
        An audio-only asset is refused (media.audio_only). `base_revision` (optional, from show_timeline with the same
        `video`): fail with revision_conflict instead of editing if the timeline changed since. Returns the timeline
        like show_timeline."""
        source = resolve(video)
        saved = await run(
            project.add_asset_clip,
            store,
            media,
            source,
            asset,
            index=None if position is None else position - 1,
            base_revision=base_revision,
        )
        return timeline_result(source, saved, "split")

    @server.tool(annotations=_EDITS_PROJECT)
    async def add_split(video: str, at: float, base_revision: int | None = None) -> dict[str, Any]:
        """Cut the segment containing time `at` (seconds) in two. Both halves keep the label, color and
        include flag. Returns the new split's number. `base_revision` (optional): fail with
        revision_conflict instead of editing if the project has changed since that revision."""
        source = resolve(video)
        found: dict[str, int] = {}

        def change(segments: list) -> list:
            new, found["split"] = project.add_split(segments, at)
            return new

        segments, revision = await run(edit, source, change, base_revision)
        return result(source, segments, revision, split=found["split"])

    @server.tool(annotations=_EDITS_PROJECT)
    async def move_split(video: str, split: int, to: float, base_revision: int | None = None) -> dict[str, Any]:
        """Move split number `split` to time `to` (seconds). It stops short of its neighbors instead of
        crossing them; `applied_to` is where it actually landed. `base_revision` (optional): fail with
        revision_conflict instead of editing if the project has changed since that revision."""
        source = resolve(video)
        found: dict[str, float] = {}

        def change(segments: list) -> list:
            new, found["applied"] = project.move_split(segments, split, to)
            return new

        segments, revision = await run(edit, source, change, base_revision)
        return result(source, segments, revision, split=split, applied_to=found["applied"])

    @server.tool(annotations=_REPLACES_PROJECT)
    async def remove_split(video: str, split: int, base_revision: int | None = None) -> dict[str, Any]:
        """Remove split number `split`, merging segments `split` and `split`+1 (the earlier one's label,
        color and name win). `base_revision` (optional): fail with revision_conflict instead of editing
        if the project has changed since that revision."""
        source = resolve(video)
        segments, revision = await run(
            edit, source, lambda current: project.remove_split(current, split), base_revision
        )
        return result(source, segments, revision, split=split)

    @server.tool(annotations=_EDITS_PROJECT)
    async def label_segment(
        video: str,
        segment: int,
        label: str | None = None,
        color: str | None = None,
        included: bool | None = None,
        export_name: str | None = None,
        base_revision: int | None = None,
    ) -> dict[str, Any]:
        """Set a segment's metadata. Only the fields you pass change. `label` is display text; `color` is
        '#rrggbb'; `included` says whether export writes it; `export_name` is the output filename without
        extension. Pass an empty string for `color` or `export_name` to clear it. `base_revision` (optional):
        fail with revision_conflict instead of editing if the project has changed since that revision."""
        if label is None and color is None and included is None and export_name is None:
            raise ToolError("pass at least one of label, color, included, export_name")
        source = resolve(video)

        def change(current: list) -> list:
            return project.update_segment(
                current,
                segment,
                label=label,
                color=project.UNSET if color is None else color,
                included=included,
                export_name=project.UNSET if export_name is None else export_name,
            )

        segments, revision = await run(edit, source, change, base_revision)
        return result(source, segments, revision, segment=segment)

    @server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False))
    async def analyze_audio(
        video: str, force: bool = False, limit: int | None = None, cursor: str | None = None
    ) -> dict[str, Any]:
        """Classify the audio (music, singing, speech, applause, laughter, silence/noise) with YAMNet and
        cache the result next to the video. Returns seconds per bucket and the labeled time regions, which
        help judge whether a proposed split falls between songs or inside one. Can take minutes on a long
        recording; a cached result returns instantly unless force=true. Needs the YAMNet model.
        The result is bounded (under 64 KB): `seconds_by_bucket`, `regions_by_bucket`, `total_seconds` and
        `total_regions` cover the whole recording, and `regions` is one page of at most `limit` (default 200, at
        most 500). While `next_cursor` is not null (`truncated` says so, `notices` explains) call again with
        `cursor` to continue; every region appears exactly once."""
        source = resolve(video)
        if not inline_render and (force or not ClassificationCache(media, source).is_analyzed):
            cache = ClassificationCache(media, source)
            return await run(queued, ANALYSIS, analysis_work(media, source, cache, cache.get_thresholds()), source)

        def work() -> dict[str, Any]:
            cache = ClassificationCache(media, source)
            if force or not cache.is_analyzed:
                project.run_analysis(media, source, cache, cache.get_thresholds())
            return project.page_classification(cache, limit, cursor)

        summary = await run(work)
        return {"video": source, **summary}

    # --- timeline (multi-clip) projects ---------------------------------------

    def timeline_result(
        name: str, project_: timeline.Project, kind: HistoryKind = "timeline", **extra: Any
    ) -> dict[str, Any]:
        history = store.history_state(kind, name)
        return {**extra, **timeline_service.describe(media, name, project_, history=history)}

    # Clip and track numbers are resolved against the version the caller saw: with a base_revision that has
    # since been superseded the lookup itself fails with a conflict, since the number could mean another clip.
    def timeline_clip(name: str, clip: int, track: int | None = None, base_revision: int | None = None) -> str:
        loaded = timeline_service.load_existing(store, name, media, base_revision=base_revision)
        return timeline_service.clip_id_at(loaded, clip, track)

    def timeline_track(name: str, track: int | None, base_revision: int | None = None) -> str:
        loaded = timeline_service.load_existing(store, name, media, base_revision=base_revision)
        return timeline_service.track_at(loaded, track).id

    @server.tool(annotations=_READ_ONLY)
    async def list_timelines() -> dict[str, Any]:
        """List the timeline projects (multi-clip compositions) in the root."""
        return {"projects": await run(store.list_timelines)}

    @server.tool(annotations=_REPLACES_PROJECT)
    async def delete_project(name: str) -> dict[str, Any]:
        """Move the timeline project `name` to the trash (hosted only). It is hidden from list_timelines and can be
        brought back with restore_trash_item for 7 days, then it is removed for good. Returns the trash item (`id`,
        `kind`, `name`, `deleted_at`, `expires_at`, `size`). Same JSON as `DELETE /api/v1/compose/projects/{name}`."""
        return await run(trash_module.delete_project, store, name)

    @server.tool(annotations=_REPLACES_PROJECT)
    async def delete_asset(asset_id: str) -> dict[str, Any]:
        """Move an asset's file to the trash and drop it from the library (hosted only). Timelines that use it keep
        their clips, unlinked, until restore_trash_item brings it back (within 7 days). Its bytes still count against
        your storage until then. Returns the trash item. Same JSON as `DELETE /api/v1/assets/{asset_id}`."""
        return await run(trash_module.delete_asset, store, media, asset_id)

    @server.tool(annotations=_READ_ONLY)
    async def list_trash() -> dict[str, Any]:
        """What was deleted in the last 7 days: `items` (`id`, `kind` project or asset, `name`, `deleted_at`,
        `expires_at`, `size`) and `retention_days`. Same JSON as `GET /api/v1/trash`. Hosted only."""
        return await run(trash_module.list_trash, store)

    @server.tool(annotations=_EDITS_PROJECT)
    async def restore_trash_item(item_id: str) -> dict[str, Any]:
        """Bring a deleted project or asset back (an id from list_trash). A project whose name is taken now is the
        error trash.name_taken. Returns `item` and `restored` (`kind`, and `name` or `asset` and `media_id`). Same JSON
        as `POST /api/v1/trash/{id}/restore`. There is no tool to empty the trash: that is a person's decision."""
        return await run(trash_module.restore, store, media, item_id)

    def share_service() -> ShareService:
        if shares is None:
            raise IdentityError("share links exist only on a hosted server", "auth.not_configured")
        return shares

    @server.tool(annotations=_EDITS_PROJECT)
    async def create_share(name: str, role: str = "view", expires_in_days: int = DEFAULT_SHARE_DAYS) -> dict[str, Any]:
        """Make a link to the timeline project `name` for people without an account (hosted only). `role` is `view` or
        `edit` (the project's revisioned writes, but not `add_clip`); `expires_in_days` is 1 to 90. The answer holds the
        `token` once: tell the person to open `/app/#/s/<token>` on the server. Same JSON as
        `POST /api/v1/compose/projects/{name}/shares`."""
        service, who = share_service(), viewer()
        return await run(lambda: service.create(who.id, store, name, role, expires_in_days))

    @server.tool(annotations=_READ_ONLY)
    async def list_shares(name: str) -> dict[str, Any]:
        """The share links of project `name`, newest first (`id`, `role`, `status`, `expires_at`; never the token).
        Same JSON as `GET /api/v1/compose/projects/{name}/shares`. Hosted only."""
        service, who = share_service(), viewer()
        return await run(lambda: service.list(who.id, store, name))

    @server.tool(annotations=_EDITS_PROJECT)
    async def revoke_share(name: str, share_id: str) -> dict[str, Any]:
        """Stop a share link working now (an id from list_shares). Same JSON as
        `DELETE /api/v1/compose/projects/{name}/shares/{share_id}`. Hosted only."""
        service, who = share_service(), viewer()
        return await run(lambda: service.revoke(who.id, store, name, share_id))

    @server.tool(annotations=_EDITS_PROJECT)
    async def create_timeline(name: str) -> dict[str, Any]:
        """Create an empty timeline project called `name` (no extension)."""
        return timeline_result(name, await run(timeline_service.create_project, store, name))

    @server.tool(annotations=_READ_ONLY)
    async def export_chapters(name: str, intro_title: str | None = None) -> dict[str, Any]:
        """The timeline project `name`'s chapters as a paste-ready YouTube list: `text` (one "m:ss title" line per
        chapter), `chapters` (start, timestamp, title, duration) and `problems`. `ok` is false while YouTube would
        ignore the list: first chapter not at 0:00, fewer than 3, one under 10 s or two in the same second; each
        problem says which chapter. `intro_title` adds a chapter at 0:00 with that title if the first starts later.
        A chapter whose moment was cut moves to the next kept moment; one with nothing after it is left out and listed in `dropped`. Add and move chapters with apply_ops
        (add_chapter, set_chapter, remove_chapter). Nothing is uploaded."""
        project_ = await run(timeline_service.load_existing, store, name, media)
        return chapters.export(project_, intro_title)

    @server.tool(annotations=_READ_ONLY)
    async def show_timeline(name: str | None = None, video: str | None = None) -> dict[str, Any]:
        """The timeline's tracks and clips: sources, in/out points, where each starts, transitions. Give the
        project's `name`, or `video` (a recording in the workspace) for that recording's own timeline, the one the
        editor shows: its clip ids and `revision` are what apply_ops (with the same `video`) edits."""
        if (name is None) == (video is None):
            raise ValueError("give exactly one of name (a timeline project) and video (a recording)")

        def load() -> tuple[str, Any]:
            if name is not None:
                return name, timeline_service.load_existing(store, name, media)
            source = resolve(video or "")
            return source, replace(
                project.video_timeline(store, media, source), revision=project.current_revision(store, source)
            )

        label, project_ = await run(load)
        return timeline_result(label, project_, "timeline" if name is not None else "split")

    async def step_timeline(
        step: Step, name: str | None, video: str | None, base_revision: int | None
    ) -> dict[str, Any]:
        if (name is None) == (video is None):
            raise ValueError("give exactly one of name (a timeline project) and video (a recording)")
        kind: HistoryKind = "timeline" if name is not None else "split"
        target = name if name is not None else resolve(video or "")
        return timeline_result(target, await run(store.step_history, kind, target, step, base_revision), kind)

    @server.tool(annotations=_EDITS_PROJECT)
    async def undo(
        name: str | None = None, video: str | None = None, base_revision: int | None = None
    ) -> dict[str, Any]:
        """Undo the latest edit of the timeline project `name`, or of `video`'s own timeline (the one the editor shows),
        whoever made it (the editor, the CLI, you). It is saved as a NEW revision whose content is the state before that
        edit, so revisions only go up. show_timeline's `history` says in advance: `can_undo`, `can_redo` and `undo_label`
        (what the next undo reverts, e.g. "Split clip"). `base_revision` (optional): fail with revision_conflict instead
        of undoing if someone edited since that revision. Nothing to undo is the error history.empty. Returns the
        timeline like show_timeline."""
        return await step_timeline("undo", name, video, base_revision)

    @server.tool(annotations=_EDITS_PROJECT)
    async def redo(
        name: str | None = None, video: str | None = None, base_revision: int | None = None
    ) -> dict[str, Any]:
        """Redo the edit the last undo reverted, as a new revision. Any new edit clears what could be redone. Same
        arguments and result as undo; nothing to redo is the error history.empty."""
        return await step_timeline("redo", name, video, base_revision)

    @server.tool(annotations=_READ_ONLY)
    async def list_assets() -> dict[str, Any]:
        """List the library: every media file scanned or used by a timeline, with its asset id (stable, derived
        from the file's content, so it survives renames), current path, duration, size and stream
        info (width, height, fps, has_audio). `present` is false if the file is missing."""

        return {"assets": await run(library.listing, media)}

    @server.tool(annotations=_EDITS_PROJECT)
    async def scan_library(folder: str = "", proxies: bool = False) -> dict[str, Any]:
        """Scan `folder` (default: the whole workspace, recursively) and record every media file as
        an asset, so list_assets shows it with duration, size and stream info. Incremental: files
        already recorded and unchanged are not probed again. Returns the counts, the newly `added`
        assets (id and path), `copies` (paths whose bytes are already in the library) and `skipped`
        files that could not be read as media, each with a short reason, a `code` (media.unreadable) and a `fix`. A new
        video's container chapters are imported as markers on its timeline; `markers` lists those files (`imported`
        count, or `error`) and is absent when none had chapters. With `proxies` true, each newly added
        video also gets its proxy and thumbnail strip made before this returns (slow: minutes per hour of
        video; see prepare_asset), listed under `proxies` (one prepare_asset result per video; the HTTP API
        queues these as jobs instead and returns their ids)."""
        try:
            report = (await run(lambda: library.scan(media, folder, store=store))).to_dict()
        except MediaOutsideRootError:
            raise OutsideRootError(f"{folder} is outside the allowed root directory") from None
        except MediaNotFoundError:
            raise SourceNotFoundError(f"folder not found: {folder}") from None
        if proxies:
            ids = [a["id"] for a in report["added"] if (await run(assets.get_asset, media, a["id"])).has_video]
            if not inline_render:  # hosted: a worker makes them
                report["proxy_jobs"] = [await run(queued, PROXY, proxy_work(media, i), i) for i in ids]
            else:
                report["proxies"] = [await run(proxy.prepare, media, asset_id) for asset_id in ids]
        return report

    @server.tool(annotations=_EDITS_PROJECT)
    async def prepare_asset(asset: str, force: bool = False) -> dict[str, Any]:
        """Make the proxy and thumbnail strip of the library asset with id `asset` (from list_assets), if they
        are missing or stale (`force` rebuilds). The proxy is a small H.264 copy (640 px wide, 15 fps) that
        seeks instantly and stands in for the original in visual work; the strip is one JPEG of evenly
        spaced frames. Slow for a long recording (minutes per hour of video) and runs before this returns;
        the original is never changed and audio analysis still reads it. Returns `proxy` and `thumbnails`
        metadata (tile size, columns, rows, count and seconds per tile for the strip) and `made`, what this
        call produced (empty when everything was current). An audio-only asset has neither (`skipped`).
        list_assets shows `proxy` and `thumbnails` per asset. On a hosted server this queues a `proxy` job and returns
        `{job_id}` (follow it with get_job)."""
        if not inline_render:
            return await run(queued, PROXY, proxy_work(media, asset, force=force), asset)
        return await run(proxy.prepare, media, asset, force=force)

    @server.tool(annotations=_EDITS_PROJECT)
    async def transcribe_asset(
        asset: str,
        model: str | None = None,
        language: str | None = None,
        vocabulary: list[str] | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Transcribe the speech of the library asset with id `asset` (from list_assets) into words with start and end
        times, stored with the asset; read them with transcript_range and
        transcript_search (or get_transcript for the whole of a short one). Runs locally (faster-whisper on the CPU) and
        before this returns: about 10 minutes per hour of audio on a 16-core CPU with the default `model` "small.en" (English;
        "base.en" is 5 times faster and less careful on technical words; "base" or "small" handle other languages, with
        `language` a code like "fr", or unset to detect it). The first use downloads the model (464 MB for small.en)
        into the workspace. Pass `vocabulary`, the names and terms the speaker uses (project, product and people
        names, e.g. ["Kokoro", "OpenRouter"]): without it such words come out as near-misses. If a current
        transcript exists nothing is redone unless `force`, or a `model` or a different `vocabulary` is given. Returns `model`, `language`,
        `duration`, `segments` and `words` (counts) and `made` (false when the stored one was current). Without the
        optional faster-whisper package a transcript that needs making is a tool error saying how to install it (a current stored one is returned, `made` false).
        On a hosted server a transcript that needs making is queued on a transcription worker (`base.en` unless `model` is
        given) and this returns `{job_id}` at once: follow it with get_job, stop it with cancel_job."""
        if not inline_render:

            def plan() -> dict[str, Any]:
                found = assets.get_asset(media, asset)
                current = transcribe.reusable(
                    media, found, model=model, language=language, vocabulary=vocabulary, force=force
                )
                if current is not None:
                    return {**current, "made": False}
                return queued(
                    TRANSCRIPTION,
                    transcribe_work(
                        media, found.id, model=model, language=language, vocabulary=vocabulary, force=force
                    ),
                    found.path,
                )

            return await run(plan)
        return await run(
            transcribe.transcribe, media, asset, model=model, language=language, vocabulary=vocabulary, force=force
        )

    @server.tool(annotations=_READ_ONLY)
    async def get_transcript(
        asset: str,
        start: float | None = None,
        end: float | None = None,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """The stored transcript of the library asset `asset`: `model`, `language`, `duration` and `segments`, each
        with `start`, `end`, `text` and `words` (`start`, `end`, `word`, `probability`), all in seconds from the
        start of the asset's audio. With `start` and/or `end` only the words overlapping that span (a cut segment
        keeps only those words). One page is returned, under 64 KB: at most `limit` segments (default 100, at most 500)
        and about 28 KB of them. `total_segments`, `total_words`, `first_start` and `last_end` describe the whole
        range; while `next_cursor` is not null (`truncated` says so, `notices` explains) call again with the same
        arguments plus `cursor` to continue, or narrow with `start`/`end`; every segment appears exactly once.
        For a long recording transcript_range (smaller pages) and transcript_search are usually better. Run transcribe_asset first: without a transcript this is a tool error. list_assets
        shows `transcript` per asset."""
        return await run(transcript_search.transcript_page, media, asset, start, end, limit=limit, cursor=cursor)

    @server.tool(annotations=_READ_ONLY)
    async def transcript_range(
        asset: str,
        start: float | None = None,
        end: float | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        granularity: str = "segment",
        max_chars: int | None = None,
    ) -> dict[str, Any]:
        """Read the transcript of the library asset `asset` between `start` and `end` seconds (either may be left
        out), one page at a time, so a long recording never has to be loaded whole. Returns `items`: segments
        (`index`, `start`, `end`, `text`), or with `granularity` "word" words (`index`, `segment`, `start`, `end`,
        `word`, `probability`), those overlapping the range (a segment that starts before `start` but runs past it
        is included, whole). A page holds at most `limit` items (default 50 segments or 200 words; at most 500) and,
        with `max_chars`, stops before the item that would exceed that many characters. Also `total_in_range`,
        `covered` (first start and last end on this page), `range` and `next_cursor`: while it is not null, call
        again with the same arguments plus `cursor` to continue; every item appears exactly once. To find where
        something was said use transcript_search. Without a transcript this is a tool error: run transcribe_asset."""
        return await run(
            transcript_search.transcript_range,
            media,
            asset,
            start,
            end,
            limit=limit,
            cursor=cursor,
            granularity=granularity,
            max_chars=max_chars,
        )

    @server.tool(name="transcript_digest", annotations=_READ_ONLY)
    async def digest_transcript(
        asset: str,
        start: float | None = None,
        end: float | None = None,
        chunk_seconds: float | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        text_chars: int | None = None,
    ) -> dict[str, Any]:
        """Skim the whole transcript of the library asset `asset` in a few calls: fixed time windows (`chunk_seconds`,
        default 60, 10 to 3600), each with `start`, `end`, `words`, `words_per_minute`, `silence_share` (0..1) and
        `activity` (mean screen activity 0..1; both null when never computed, see `signals` and `notices`), the first
        `text_chars` characters said (default 160) and `key_terms`. A page holds at most `limit` chunks (default 60,
        max 200, about 28 KB): a 2 hour recording is two pages. While `next_cursor` is not null call again with the
        same arguments plus `cursor`. It does not judge or summarise: read a chunk you care about with
        transcript_range(start, end). Without a transcript this is a tool error: run transcribe_asset."""
        return await run(
            transcript_digest.transcript_digest,
            media,
            asset,
            start,
            end,
            chunk_seconds=chunk_seconds,
            limit=limit,
            cursor=cursor,
            text_chars=text_chars,
        )

    @server.tool(name="transcript_search", annotations=_READ_ONLY)
    async def search_transcript(
        asset: str,
        query: str,
        start: float | None = None,
        end: float | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        context: int | None = None,
        case_sensitive: bool = False,
    ) -> dict[str, Any]:
        """Find where a word or phrase is said in the transcript of the library asset `asset`. Case-insensitive
        match on whole words, ignoring punctuation, also across segment boundaries (no regex, no fuzzy or semantic
        matching; at most 500 characters). Returns `hits` in time order, each with `time` (seconds, where the
        first matched word starts), `end`, `text` (as transcribed), `context_before` and `context_after` (`context`
        words each, default 8, at most 50), `segment` and `word` indices, plus `total_matches` and `next_cursor`
        (pass it back as `cursor` for the next page of at most `limit` hits, default 20, at most 200). `start` and
        `end` keep only hits whose first word overlaps that span. Read around a hit with transcript_range. Without
        a transcript this is a tool error: run transcribe_asset."""
        return await run(
            transcript_search.transcript_search,
            media,
            asset,
            query,
            start=start,
            end=end,
            limit=limit,
            cursor=cursor,
            context=context,
            case_sensitive=case_sensitive,
        )

    @server.tool(annotations=_READ_ONLY)
    async def get_frame(
        asset: str,
        time: float,
        width: int | None = None,
        height: int | None = None,
        format: str = "jpeg",
        source: str = "auto",
    ) -> list[Image | str]:
        """Look at the library asset `asset` (from list_assets) at `time` seconds: returns the picture as an image
        plus a short text block with `time` (the frame actually shown), `width`, `height`, `source` and `duration`.
        `width` and/or `height` (pixels, at most 4096) scale it keeping the aspect ratio, never beyond the source's
        size: a small image is cheaper to look at (try width 640). `format` is "jpeg" (default) or "png". `source`
        "auto" reads the asset's proxy when it has one (at most 640 px wide and 15 frames per second, so the frame is
        within 1/15 s of `time`); "original" reads the file itself, for fine detail such as small text. A time past
        the end of the asset, or an audio-only asset, is a tool error that says so."""
        try:
            frame = await run(
                frames.extract_frame, media, asset, time, width=width, height=height, format=format, source=source
            )
        except frames.FrameError as exc:
            raise ToolError(str(exc)) from None
        info = {k: v for k, v in frame.info().items() if k != "bytes"}
        return [Image(data=frame.data, format=frame.format), json.dumps(info)]

    @server.tool(annotations=_READ_ONLY)
    async def find_overlay_region(
        asset: str,
        start: float | None = None,
        end: float | None = None,
        samples: int = reframe.SAMPLES,
        hint_corner: str | None = None,
        hint_width: float | None = None,
    ) -> dict[str, Any]:
        """Propose where a webcam (or other overlay) is baked into the screen recording `asset`: looks at `samples`
        frames (2..12) between `start` and `end` seconds (default: the middle 90 %) for a bordered box that stays put
        in one corner. Returns `found`, `corner`, `confidence` (0..1), `overlay` (the box) and `screen_region` (the
        recording without it), both as crops `{x,y,w,h}` (fractions of the source frame) you can pass to
        set_clip_crop or the stack_layout edit op, plus `evidence` (a score per corner) and `times`. It only
        proposes: confirm with get_frame (source "original") before applying it. `found: false` is a normal answer;
        then look at a frame and give the region yourself. A camera tile with a margin or no border is found by its
        motion (`method: "activity"`); if nothing is found, look at a frame and retry with `hint_corner`
        (top-left, top-right, bottom-left, bottom-right) and `hint_width` (the tile's width as a share of the frame,
        0.05..0.6, e.g. 0.2), which limit the search to that corner and size."""
        try:
            return await run(
                reframe.find_overlay_region, media, asset, start=start, end=end, samples=samples,
                hint_corner=hint_corner, hint_width=hint_width,
            )  # fmt: skip
        except (reframe.RegionError, frames.FrameError) as exc:
            raise ToolError(str(exc)) from None

    @server.tool(annotations=_READ_ONLY)
    async def preview_frame(
        time: float,
        name: str | None = None,
        video: str | None = None,
        width: int = preview.DEFAULT_WIDTH,
        preset: str | None = None,
        fit: str | None = None,
        format: str = "jpeg",
        source: str = "auto",
        chapter_cards: str | bool | None = None,
    ) -> list[Image | str]:
        """Look at the edited result of timeline project `name` (or, with `video`, that recording's own timeline, the
        one the editor shows) at `time` seconds: returns the picture as an image plus
        a short text block with `project`, `revision` (of the timeline it was rendered from), `time` (the frame shown,
        on the output's frame grid), `width`, `height`, `source` and `duration`. It is the export's own render of one
        instant: main track, overlays, titles, colour and crop, but no captions or sound. `width` (pixels, default 640,
        at most 1280 here because the image is inlined, never above the export's) scales it; the height follows the
        export's aspect ratio. `preset` and `fit` are the export's (see render_timeline), so a vertical preset previews
        the vertical frame. `format` is "jpeg" (default) or "png". `source` "auto" reads proxies where there are any
        (within 1/15 s of `time`), "original" reads the files like the export. `chapter_cards` ("lower_third",
        "title_card" or true; off by default) draws each published chapter's title card as render_timeline with the
        same option does: look at a time just after a chapter starts to check it. Takes well under a second. A time past
        the end of the timeline, or a timeline with no clips, is a tool error that says so."""
        if (name is None) == (video is None):
            raise ToolError("give exactly one of name (a timeline project) and video (a recording)")
        try:
            if name is not None:
                project_ = await run(timeline_service.load_existing, store, name, media)
            else:
                name = resolve(video or "")
                project_ = await run(project.video_timeline_with_revision, store, media, name)
            frame = await run(
                preview.preview_frame, project_, media, time, name=name, width=min(width, 1280), preset=preset,
                fit=fit, format=format, source=source, chapter_cards=chapter_cards,
            )  # fmt: skip
        except frames.FrameError as exc:
            raise ToolError(str(exc)) from None
        info = {k: v for k, v in frame.info().items() if k != "bytes"}
        return [Image(data=frame.data, format=frame.format), json.dumps(info)]

    @server.tool(annotations=_READ_ONLY)
    async def suggest_thumbnails(
        asset: str | None = None,
        name: str | None = None,
        video: str | None = None,
        start: float = 0.0,
        end: float | None = None,
        count: int = thumbnails.DEFAULT_COUNT,
        width: int = 640,
        preset: str | None = None,
        fit: str | None = None,
        format: str = "jpeg",
        source: str = "auto",
    ) -> list[Image | str]:
        """Find frames worth using as a thumbnail: give exactly one of `asset` (a library asset from list_assets),
        `name` (a timeline project: its final cut, as the export draws it) and `video` (that recording's own
        timeline). Looks at a few dozen frames of `start`..`end` seconds (default all), drops blurry, flat and
        transition frames (near a cut, a crossfade or a fade), and returns up to `count` (1..12, default 5) of
        the sharpest ones where something is changing, at least a few seconds apart: one image per candidate, best
        first, then a JSON text block with `candidates` (`rank`, `time`, `score` 0..1, `sharpness`, `change`,
        `width`, `height`, in the order of the images), `samples`, `rejected` (counts by reason), `source` and
        `duration`. `width` is pixels (default 640, at most 1280 here because the images are inlined); `preset` and
        `fit` are the export's, for a timeline. `time` is asset seconds, or timeline seconds for a timeline: ask
        get_frame or preview_frame for a bigger still there. There is no face detection: look at the stills and
        pick. Takes a few seconds. An empty list is a normal answer (everything was blurry or a transition)."""
        if sum(x is not None for x in (asset, name, video)) != 1:
            raise ToolError("give exactly one of asset, name (a timeline project) and video (a recording)")
        shown = min(width, 1280)
        try:
            if asset is not None:
                result = await run(
                    thumbnails.suggest_from_asset, media, asset, start=start, end=end, count=count, width=shown,
                    format=format, source=source,
                )  # fmt: skip
            else:
                if name is not None:
                    project_ = await run(timeline_service.load_existing, store, name, media)
                else:
                    name = resolve(video or "")
                    project_ = await run(project.video_timeline_with_revision, store, media, name)
                result = await run(
                    thumbnails.suggest_from_project, project_, media, name=name, start=start, end=end, count=count,
                    width=shown, format=format, source=source, preset=preset, fit=fit,
                )  # fmt: skip
        except frames.FrameError as exc:
            raise ToolError(str(exc)) from None
        info = result.info()
        return [*(Image(data=c.data, format=result.format) for c in result.candidates), json.dumps(info)]

    @server.tool(annotations=_EDITS_PROJECT)
    async def preview_range(
        start: float,
        end: float,
        name: str | None = None,
        video: str | None = None,
        height: int = preview_range_module.DEFAULT_HEIGHT,
        preset: str | None = None,
        fit: str | None = None,
        source: str = "auto",
    ) -> dict[str, Any]:
        """Render a low-resolution mp4 of timeline project `name` (or, with `video`, that recording's own timeline) from
        `start` to `end` seconds, to watch transitions and pacing: all tracks drawn by the export's own filter graph
        and all audio mixed (no captions). At most 30 s (longer is error `preview.range_too_long`: ask for consecutive
        ranges); an `end` past the timeline's end is cut to it. `height` is pixels (default 480, at most 720, never
        above the export's), the width follows the export's aspect ratio; `preset` and `fit` are the export's.
        `source` "auto" reads proxies where there are any, "original" the files. Returns a reference, never the video:
        `{project, revision, key, media, path, mime, start, end, duration, width, height, fps, source, bytes, cached}`;
        `path` is where the mp4 is (in the video's `.split-video-cache/` folder). The chunk is cached by the timeline's
        revision: the same range again before an edit returns at once with `cached` true, an edit makes a new one.
        Takes a few seconds."""
        if (name is None) == (video is None):
            raise ToolError("give exactly one of name (a timeline project) and video (a recording)")

        def work() -> dict[str, Any]:
            if name is not None:
                project_ = timeline_service.load_existing(store, name, media)
                anchor, label = preview_range_module.anchor_of_project(name), name
            else:
                label = anchor = resolve(video or "")
                project_ = project.video_timeline_with_revision(store, media, anchor)
            plan = preview_range_module.plan_range(
                project_, media, anchor, start, end, name=label, height=height, preset=preset, fit=fit, source=source
            )
            return preview_range_module.render_range(media, plan)

        try:
            return await run(work)
        except frames.FrameError as exc:
            raise ToolError(str(exc)) from None

    @server.tool(annotations=_READ_ONLY)
    async def get_contact_sheet(
        asset: str,
        start: float = 0.0,
        end: float | None = None,
        count: int = 12,
        columns: int | None = None,
        tile_width: int = 320,
        format: str = "jpeg",
        source: str = "auto",
    ) -> list[Image | str]:
        """Skim a stretch of the library asset `asset` (from list_assets) in one picture: `count` frames (1..64,
        default 12) evenly spread over `start`..`end` seconds (`end` defaults to the asset's end; each tile is the
        centre of one of `count` equal slices), in a grid, each stamped in its top-left corner with its time
        (H:MM:SS, or M:SS.s when the tiles are under 10 s apart). Returns the image plus a compact text block:
        JSON with `columns`, `rows`, `tile_width`, `tile_height`, `width`, `height`, `source`, `duration` and
        `times` (tile times in seconds, row-major: tile i is column i % columns, row i // columns). Spot something
        in a tile, then get_frame at its time (source "original") for detail, or call again with a narrower
        start/end to zoom in. `columns` defaults to near-square (12 -> 4x3); the image is at most 2560 px wide, so
        `columns` x `tile_width` must fit. `source` "auto" reads the proxy when there is one, "original" the file.
        A bad range (the message says how long the asset is) or an audio-only asset is a tool error."""
        try:
            sheet = await run(
                contact_sheet.make_sheet,
                media,
                asset,
                start,
                end,
                count=count,
                columns=columns,
                tile_width=tile_width,
                format=format,
                source=source,
            )
        except frames.FrameError as exc:
            raise ToolError(str(exc)) from None
        lay = sheet.layout
        info = {k: v for k, v in sheet.info().items() if k not in ("tiles", "bytes", "mime", "asset")}
        info["times"] = [t.time for t in lay.tiles]
        return [Image(data=sheet.data, format=sheet.format), json.dumps(info, separators=(",", ":"))]

    @server.tool(annotations=_EDITS_PROJECT)
    async def analyze_scenes(
        asset: str,
        threshold: float = scenes.DEFAULT_THRESHOLD,
        min_gap: float = scenes.DEFAULT_MIN_GAP,
        screen_threshold: float = scenes.DEFAULT_SCREEN_THRESHOLD,
        force: bool = False,
    ) -> dict[str, Any]:
        """Find the scene changes and the screen-activity curve of the library asset with id `asset` (from
        list_assets), stored with the asset; read them with get_scenes. One cheap ffmpeg pass over the asset's proxy
        if it has a current one (else the original), at 5 frames per second and 160 px wide: minutes for a
        multi-hour file, before this returns. A cut is a frame whose change score (0..1) reaches `threshold`
        (default 0.15; lower finds subtler switches, higher only hard cuts); cuts closer than `min_gap` seconds
        (default 1) count as one. A second rule finds text-only changes on a same-background screen (a pane swapped for
        another): a frame where at least `screen_threshold` (default 0.02, 0 turns it off) of the picture changed,
        once, not scrolling or typing; each scene has `kind` ("cut" or "screen"), `score` and `changed`. Activity is one 0..1 value per second: how much the picture changed (typing in a
        still editor reads low, a window switch spikes). Returns `source` ("proxy" or "original"), `duration`,
        counts of `scenes` and `activity_buckets`, and `made` (false when current signals existed unless `force`).
        An audio-only asset returns `skipped`. list_assets shows `scenes` per asset. On a hosted server this queues a
        `scene_analysis` job and returns `{job_id}` (follow it with get_job)."""
        if not inline_render:
            return await run(
                queued,
                SCENE_ANALYSIS,
                scene_work(
                    media, asset, threshold=threshold, min_gap=min_gap, screen_threshold=screen_threshold, force=force
                ),
                asset,
            )
        try:
            return await run(
                scenes.analyze,
                media,
                asset,
                threshold=threshold,
                min_gap=min_gap,
                screen_threshold=screen_threshold,
                force=force,
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from None

    @server.tool(annotations=_READ_ONLY)
    async def get_scenes(asset: str, start: float | None = None, end: float | None = None) -> dict[str, Any]:
        """The stored scene changes and activity curve of the library asset `asset`: `scenes` (`time` in seconds from
        the start, `score` 0..1, `kind` "cut" or "screen", `changed` the share of the picture that changed), `activity` (one 0..1 value per `activity_interval` seconds; `activity[k]` covers
        `[k * interval, (k + 1) * interval)`), plus `source`, `duration`, `threshold` and `min_gap`. With `start`
        and/or `end` (seconds) only the cuts in that span and the activity values overlapping it (`activity_start` is
        the second the first value covers). Run analyze_scenes first: without signals this is a tool error."""
        found = await run(scenes.load, media, asset)
        if found is None:
            raise search.SearchNotFoundError(f"asset {asset} has no scene signals yet: run analyze_scenes first")
        return scenes.excerpt(found, start, end)

    @server.tool(annotations=_EDITS_PROJECT)
    async def ocr_asset(
        asset: str,
        interval: float = ocr.DEFAULT_INTERVAL,
        max_frames: int = ocr.DEFAULT_MAX_FRAMES,
        force: bool = False,
    ) -> dict[str, Any]:
        """Read the text on the screen of the library asset with id `asset` (a screen recording, from list_assets) and
        store it with the asset: file names, error messages, terminal output. Search it with ocr_search and read it
        with get_ocr. Frames are read from the ORIGINAL (the proxy is too small to read code) with Tesseract, at each
        scene change (run analyze_scenes first for these; without scene data only the regular frames are read) and
        every `interval` seconds (default 30, at least 1), at most `max_frames` (default 2000); a frame that looks
        like the last one read is skipped. Slow and before this returns: about 1 to 2 seconds per frame read, 4 at a
        time. If current text made with these settings exists nothing is redone unless `force`. Returns `engine`,
        `duration`, `frames`, `scene_frames`, `ocr_frames`, `skipped_unchanged`, `capped`, `note` (a remark when the
        schedule was capped or there were no scenes) and `made`. An audio-only asset returns `skipped`. Without the
        tesseract program this is a tool error saying how to install it. list_assets shows `ocr` per asset. On a hosted
        server this queues an `ocr` job and returns `{job_id}` (follow it with get_job)."""
        if not inline_render:
            work = ocr_work(media, asset, interval=interval, max_frames=max_frames, force=force)
            return await run(queued, OCR, work, asset)
        try:
            ocr.require_available()  # before any frame is decoded
            return await run(ocr.recognize, media, asset, interval=interval, max_frames=max_frames, force=force)
        except ValueError as exc:
            raise ToolError(str(exc)) from None
        except ocr.OcrUnavailableError as exc:
            raise ToolError(str(exc)) from None

    @server.tool(annotations=_EDITS_PROJECT)
    async def describe_asset(
        asset: str,
        interval: float = describe.DEFAULT_INTERVAL,
        max_frames: int = describe.DEFAULT_MAX_FRAMES,
        model: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Describe, in plain language, what is on screen in the library asset `asset` (from list_assets) with a local
        vision-language model, and store the descriptions with the asset. Read them with get_descriptions. A frame is
        described at each scene change (run analyze_scenes first for these; without scene data only the regular frames)
        and every `interval` seconds (default 30, at least 1), from the proxy when there is one, at most `max_frames`
        (default 300, at most 2000). Slow and before this returns: a few seconds per frame on a CPU. `model` is a
        Hugging Face model id (default: the built-in proposal or SPLIT_VIDEO_DESCRIBE_MODEL). If current descriptions
        made with these settings exist nothing is redone unless `force`. Returns `model`, `duration`, `descriptions`
        (the count), `scene_frames`, `capped` and `made`. An audio-only asset returns `skipped`. Without the optional
        packages this is a tool error with the install hint (`pip install 'split-video[describe]'`); the model's
        weights are only downloaded when SPLIT_VIDEO_DESCRIBE_ALLOW_DOWNLOAD=1. On a hosted server this queues a
        `describe` job and returns `{job_id}` (follow it with get_job)."""
        if not inline_render:
            work = describe_work(media, asset, interval=interval, max_frames=max_frames, model=model, force=force)
            return await run(queued, DESCRIBE, work, asset)
        try:
            describe.require_available()  # before any frame is decoded
            return await run(
                describe.describe, media, asset, interval=interval, max_frames=max_frames, model=model, force=force
            )
        except (ValueError, describe.DescribeUnavailableError) as exc:
            raise ToolError(str(exc)) from None

    @server.tool(annotations=_READ_ONLY)
    async def get_descriptions(
        asset: str, start: float | None = None, end: float | None = None, limit: int | None = None
    ) -> dict[str, Any]:
        """Read the stored frame descriptions of the library asset `asset` with `start <= time < end` seconds (either
        may be left out), one page at a time. Returns `items`, each `{time, text, source_scene}`: what the frame at
        `time` showed. A page holds at most `limit` items (default 50, at most 100). Also `total_in_range` and
        `next_start`: while it is not null, call again with it as `start` to continue. Without stored descriptions
        this is a tool error: run describe_asset."""
        return await run(describe.descriptions, media, asset, start, end, limit=limit)

    @server.tool(annotations=_READ_ONLY)
    async def get_ocr(
        asset: str,
        start: float | None = None,
        end: float | None = None,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """Read the stored on-screen text of the library asset `asset` between `start` and `end` seconds (either may
        be left out), one page at a time. Returns `items`, each `{time, until, text, lines, source_scene}`: the text
        read at `time` that stayed up until `until` (when other text replaced it); a state that began before `start`
        but is still up is included. A page holds at most `limit` states (default 20, at most 200). Also
        `total_in_range`, `range` and `next_cursor`: while it is not null, call again with the same arguments plus
        `cursor` to continue; every state appears exactly once. To find where some text was on screen use
        ocr_search. Without stored text this is a tool error: run ocr_asset."""
        return await run(ocr.ocr_range, media, asset, start, end, limit=limit, cursor=cursor)

    @server.tool(name="ocr_search", annotations=_READ_ONLY)
    async def search_ocr(
        asset: str,
        query: str,
        start: float | None = None,
        end: float | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        context: int | None = None,
    ) -> dict[str, Any]:
        """Find where some text was on the screen of the library asset `asset`. Fuzzy and token-based, because OCR is
        imperfect: case-insensitive, split on anything that is not a letter or digit (`test_cut_burst` also finds
        `test cut burst`), and every word of the query must be in the same frame, allowing a glued or slightly
        misread word (at most 500 characters). Returns `hits` best first, each `{source: "ocr", time, end, score
        (0..1), text (the line that matched best), context_before, context_after (`context` lines, default 1, at most
        10), matched_tokens, frame}`: `time` is when the text first showed (seconds), `end` when it was replaced.
        Also `total_matches` and `next_cursor` (pass it back as `cursor` for the next page of at most `limit` hits,
        default 20, at most 200). `start` and `end` keep only text that was up in that span. Read the whole screen
        around a hit with get_ocr. Without stored text this is a tool error: run ocr_asset."""
        return await run(
            ocr.ocr_search, media, asset, query, start=start, end=end, limit=limit, cursor=cursor, context=context
        )

    @server.tool(annotations=_READ_ONLY)
    async def visual_search(
        asset: str,
        query: str,
        start: float | None = None,
        end: float | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        context: int | None = None,
    ) -> dict[str, Any]:
        """Find what the screen of the library asset `asset` showed: the on-screen text search (same as ocr_search:
        fuzzy, token-based, best first; hits `{source: "ocr", time, end, score (0..1), text, context_before,
        context_after, matched_tokens, frame}`, `total_matches`, `next_cursor`) plus `sources`, which visual sources
        were searched (today only "ocr"; picture descriptions are not available). To search what was said as well,
        use search_asset. Without stored text this is a tool error: run ocr_asset."""
        return await run(
            search.visual_search, media, asset, query, start=start, end=end, limit=limit, cursor=cursor, context=context
        )

    @server.tool(annotations=_READ_ONLY)
    async def search_asset(
        asset: str,
        query: str,
        sources: str | None = None,
        start: float | None = None,
        end: float | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        context: int | None = None,
    ) -> dict[str, Any]:
        """Find the moments where `query` was said OR shown in the library asset `asset`: one ranked list over the
        transcript and the on-screen text ("the part where the build fails" finds someone saying "the build
        failed" while the terminal shows FAILED). Each hit is a moment `{source, time (seconds: where to seek), end,
        score (0..1, comparable across sources), text, context_before, context_after (`context` words or lines, at
        most 10), match ("phrase" or "words"), found_in, evidence}`; `evidence` lists each source's own hit
        (`{source, time, end, score, text, covers, ...}`). Things said and shown within 15 s are one moment and rank
        higher. Matching is by word, no stemming: `failed` does not find `fails`. `sources` is "transcript", "ocr" or
        "transcript,ocr" (default both); the `sources` in the result says what was searched and how to make
        what is missing. Returns `total_matches` and `next_cursor` (pass it back as `cursor` for the next page of at
        most `limit` hits, default 20, at most 200); `start` and `end` keep hits in that span. If neither a
        transcript nor on-screen text exists this is a tool error naming transcribe_asset and ocr_asset. Look around a
        hit with transcript_range, get_ocr or get_frame."""
        return await run(
            search.search_asset,
            media,
            asset,
            query,
            sources=sources,
            start=start,
            end=end,
            limit=limit,
            cursor=cursor,
            context=context,
        )

    @server.tool(annotations=_READ_ONLY)
    async def what_is_happening(asset: str, time: float, window: float | None = None) -> dict[str, Any]:
        """Everything known about the library asset `asset` around `time` (seconds from the start), in one call:
        `audio` (dominant `class`: music, singing, speech, applause_crowd, laughter, silence_other or other_sound,
        which is loud sound YAMNet filed as silence_other, then `raw_class` says so; plus `share`, `secondary` and
        the `regions` in the window), `loudness` (`mean_db`, `max_db`, `min_db`, a `curve`),
        `silence` (`inside` a silence and no word being spoken, `inside_exact`, `intervals`), `speech` (the `words` spoken, `text`, `word_count`,
        `words_per_minute`), and `visual` (the nearest `scene_change`, `scene_index`, `shot_start`, screen `activity`,
        the on-screen `text` with its `lines`, `age_seconds` and `stale` (true when it was read long before `time` or the
        picture changed since: `note` says why), and `description`, which is always null for now). The window is
        `window` seconds (default 10, at most 600) centred on `time`, clamped to the asset. It only reads what other
        tools stored and never decodes or runs a model: a signal that was never computed is null, and `available` and
        `missing` say which and how to make it (analyze_audio, propose_splits, transcribe_asset, analyze_scenes,
        ocr_asset). A tool error for an unknown asset, a negative time, a time beyond the duration or a bad window.
        For a whole recording use timeline_index."""
        return await run(time_index.what_is_happening, media, asset, time, window)

    @server.tool(annotations=_READ_ONLY)
    async def timeline_index(
        asset: str, start: float | None = None, end: float | None = None, step: float | None = None
    ) -> dict[str, Any]:
        """Compact points over the library asset `asset`, one per `step` seconds (default 60, raised so there are at
        most 500 points) from `start` to `end` (default the whole asset): `audio` class, `loudness_db` (mean) and
        `loudness_max_db`, `word_count`, `words_per_minute`, `scene_changes` in the window, `activity` (mean) and the
        first line of on-screen `text`; null where a signal was never computed (`available` / `missing` say how to make
        it). Pick a point, then ask what_is_happening for the detail. A tool error for a bad span, step or more than
        500 points."""
        return await run(time_index.timeline_index, media, asset, start, end, step)

    @server.tool(
        name="media_report",
        annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
        ),
    )
    async def media_report_tool(
        asset: str, bucket_seconds: float | None = None, include: list[str] | None = None, prepare: bool = False
    ) -> dict[str, Any]:
        """Every stored signal of the library asset `asset` in ONE document of at most 40 KB, so you do not have to call
        five tools: `asset` info, `signals` (which exist; `missing` says how to make the others), whole-recording
        structure (`loudness` summary, `regions` of music/speech/applause, `silence_gaps`, the strongest
        `scene_changes`, a `transcript` summary with top keywords) and `buckets`: one array per column (dominant
        audio class, mean and max loudness, silence fraction, words, scene cuts, activity, on-screen text changes
        and short transcript / screen text snippets) over equal time buckets (default max(10, duration / 180)
        seconds; `bucket_seconds` 5 to 600). `include` limits it to some of audio, loudness, silence, speech, scenes,
        ocr. If the document would be too large it is shrunk (shorter snippets, no snippets, coarser buckets) and
        `notices` says how. It only reads what is stored, unless prepare=true, which first makes the missing cheap
        signals (loudness curve, silence scan, audio classification if the YAMNet model is installed; can take
        minutes on a long recording) but never transcribes, finds scenes or reads on-screen text. A tool error for
        an unknown asset or a bad bucket size. See what_is_happening for the detail at one time."""
        return await run(
            media_report.media_report,
            media,
            asset,
            bucket_seconds=bucket_seconds,
            include=include,
            prepare=prepare,
        )

    @server.tool(annotations=_READ_ONLY)
    async def suggest_highlights(
        asset: str,
        preset: str = "default",
        count: int = highlights.DEFAULT_COUNT,
        min_seconds: float = highlights.DEFAULT_MIN_SECONDS,
        max_seconds: float = highlights.DEFAULT_MAX_SECONDS,
        target_seconds: float | None = None,
        start: float | None = None,
        end: float | None = None,
        keywords: list[str] | None = None,
        weights: dict[str, float] | None = None,
        min_gap_seconds: float = highlights.DEFAULT_MIN_GAP,
        snap: bool = True,
    ) -> dict[str, Any]:
        """A deterministic first pass at the highlights of the library asset `asset`: ranked, non-overlapping
        candidate windows (`start` / `end` are seconds on the asset's timeline, `duration` between min_seconds and
        max_seconds) scored from the stored speech density, loudness, applause / music share, loud non-speech sound,
        scene and screen changes, screen activity, on-screen text changes and `keywords` (found in speech or on-screen
        text, e.g. ["FAILED", "error"]), minus silence. `preset` sets the weights: gig (music, applause, loudness),
        stream (speech, screen changes, on-screen text, keywords), lecture (speech, slide changes, on-screen text)
        or default; `weights` overrides single ones, e.g. {"applause": 3, "speech": 0}; the valid signals are speech,
        loudness, applause, music, noise, scene, activity, ocr, keywords and silence (a penalty). Each candidate has
        `score` (0 to 1), `reasons` (what was found, in words), `score_parts`, `snapped` (what its edges were moved to:
        a silence, sentence or scene change), and a `title_hint` / `transcript_excerpt` / `ocr_excerpt`. `start` and
        `end` limit where to look. Only reads what is stored: `signals.missing` says how to make the absent
        signals. This proposes, it does not decide: judge the candidates yourself (get_frame, transcript_range,
        what_is_happening). A tool error for an unknown asset, an unknown preset or weight signal, a negative weight,
        a bad span, or when no signal is stored yet (it says what to run)."""
        return await run(
            highlights.suggest_highlights,
            media,
            asset,
            preset=preset,
            count=count,
            min_seconds=min_seconds,
            max_seconds=max_seconds,
            target_seconds=target_seconds,
            weights=weights,
            keywords=keywords,
            start=start,
            end=end,
            min_gap_seconds=min_gap_seconds,
            snap=snap,
        )

    @server.tool(annotations=_READ_ONLY)
    async def find_dead_stretches(
        asset: str,
        preset: str = dead_stretches.DEFAULT_PRESET,
        min_seconds: float | None = None,
        max_words_per_minute: float | None = None,
        max_activity: float | None = None,
        start: float | None = None,
        end: float | None = None,
    ) -> dict[str, Any]:
        """Spans of the library asset `asset` where speech is sparse and screen activity is low for at least
        `min_seconds`: long waits, builds, idle typing. Each of `spans` is `{start, end, duration, reason, signals}`
        (seconds on the asset's timeline; `signals` has `words_per_minute`, `word_count`, `activity_mean`,
        `activity_max` and `silence_share`, null for a signal that is not stored), usable as the stretches of a
        condensed plan (speed up or cut them: this tool changes nothing). `preset` (default, stream, lecture) sets the
        defaults of `min_seconds` (30 / 20 / 45), `max_words_per_minute` (20 / 15 / 30) and `max_activity` (0 to 1:
        0.15 / 0.20 / 0.10; a still picture reads about 0, typing 0.05 to 0.2); explicit arguments win. `start` and
        `end` limit where to look. Reads stored signals only: without a transcript only the screen is judged and
        without scene data only speech (see `notes`; `signals.missing` says how to make them). It proposes: check a
        span with what_is_happening or get_frame. A tool error for an unknown asset, an unknown preset, a bad
        threshold or span, or when neither transcript nor scene data is stored."""
        return await run(
            dead_stretches.find_dead_stretches,
            media,
            asset,
            preset=preset,
            min_seconds=min_seconds,
            max_words_per_minute=max_words_per_minute,
            max_activity=max_activity,
            start=start,
            end=end,
        )

    @server.tool(annotations=_READ_ONLY)
    async def find_sections(
        asset: str,
        min_seconds: float | None = None,
        max_seconds: float | None = None,
        target_seconds: float | None = None,
        context_seconds: float | None = None,
        min_strength: float | None = None,
        dead_stretches: bool = True,
        dead_preset: str = "default",
    ) -> dict[str, Any]:
        """Minutes-long sections of the library asset `asset` for cutting a long recording down to a 15 to 20 minute
        video (highlights are 20 to 30 s moments for Shorts; use this first for long-form). Each of `sections` is
        `{index, start, end, duration, rank, score, score_parts, title_hint, key_terms, screen_terms, opening,
        starts_because, signals}`: cut where the topic (transcript), the on-screen text or a burst of scene changes
        shifts, never through a dead stretch, `target_seconds` (default 300) long on average (a smaller value gives more,
        shorter sections), between `min_seconds` (default 120) and `max_seconds` (600). A dead stretch is its own section
        with `title_hint` "(quiet stretch)": drop it.
        `score` ranks how worth keeping a section looks (speech, screen activity, novelty, minus dead time; see
        `score_parts`), it is a sorting aid and not a verdict: read the `opening` and the transcript range
        (transcript_range) of the ones you consider. The list is a valid `keep` for condensed_plan (pick sections, pass
        `{start, end}`). `min_strength` (0 to 1, default 0.35) is how clear a change must be, `dead_stretches=false`
        ignores dead stretches (`dead_preset`: default, stream or lecture). Reads stored signals only: without a
        transcript, on-screen text or scene data those are not judged (see `notes`; `signals.missing` says how to make
        them). A tool error for an unknown asset, a bad argument, or when none of the three is stored."""
        return await run(
            sections.find_sections,
            media,
            asset,
            min_seconds=min_seconds,
            max_seconds=max_seconds,
            target_seconds=target_seconds,
            context_seconds=context_seconds,
            min_strength=min_strength,
            dead_stretches=dead_stretches,
            dead_preset=dead_preset,
        )

    @server.tool(annotations=_READ_ONLY)
    async def find_clips(
        asset: str,
        count: int = 10,
        min_seconds: float = 15.0,
        max_seconds: float = 60.0,
        target_seconds: float | None = None,
        start: float | None = None,
        end: float | None = None,
    ) -> dict[str, Any]:
        """Self-contained clips of the library asset `asset` for Shorts and Reels: each starts where a sentence starts
        and ends where a sentence ends (never mid-sentence), lasts `min_seconds` (15) to `max_seconds` (60) and does not
        overlap another. Each of `clips` is `{rank, start, end, duration, score, score_parts, title, hook {text, kind},
        ending {text, kind}, excerpt, reason, sentences, words}`: the hook is the first sentence (a question or a known
        opener scores best, a clip that opens with "and" or "but" is marked `dependent`), the ending the last, `reason`
        says why it was picked. Needs a stored transcript (transcribe_asset); silences and screen activity are used when
        stored. It proposes, you approve: read the `excerpt` or transcript_range, then pass the clips you keep to
        export_project mode `clips` (they are valid as returned) to render them as vertical shorts in one batch.
        `start` / `end` limit the span searched. A tool error for an unknown asset, a bad argument or no transcript."""
        return await run(
            clips_engine.find_clips,
            media,
            asset,
            count=count,
            min_seconds=min_seconds,
            max_seconds=max_seconds,
            target_seconds=target_seconds,
            start=start,
            end=end,
        )

    @server.tool(annotations=_READ_ONLY)
    async def get_highlight_reviews(asset: str) -> dict[str, Any]:
        """Which of the highlight suggestions of the library asset `asset` were accepted or dismissed (by the user in
        the editor's Highlights tab, or by you), with any edges the user adjusted. `reviews` is keyed by suggestion
        `key` (`h_<start ms>_<end ms>` of the scored window `start`..`end` that suggest_highlights returned); a
        suggestion without an entry is not reviewed yet. `revision` is what review_highlight's `base_revision` takes.
        A tool error for an unknown asset."""
        return await run(highlight_review.load, media, asset)

    @server.tool(annotations=_READ_ONLY)
    async def get_publish_metadata(asset: str) -> dict[str, Any]:
        """The title, description, tags and optional chapters reference the library asset `asset` will be published
        with, stored in a sidecar beside the video: `{version, revision, asset, metadata {title, description, tags,
        chapters}}` (empty fields and revision 0 when nothing was saved). `chapters` is null or `{"timeline": name}`,
        the timeline project whose chapters go with it. `revision` is what set_publish_metadata's `base_revision` takes.
        Nothing is sent to any platform. A tool error for an unknown asset."""
        return await run(publish_metadata.load, media, asset)

    @server.tool(annotations=_EDITS_PROJECT)
    async def set_publish_metadata(
        asset: str,
        title: str | None = None,
        description: str | None = None,
        tags: list[str] | None = None,
        chapters: dict[str, str] | None = None,
        clear_chapters: bool = False,
        base_revision: int | None = None,
    ) -> dict[str, Any]:
        """Write publish metadata for `asset`: only the fields you give change, the others are kept. `title` (at most
        100 characters), `description` (5000), `tags` (30, 50 characters each, 500 in all; duplicates dropped),
        `chapters` `{"timeline": name}` to publish that timeline's chapters with it, or `clear_chapters` true to remove
        the reference. Draft them from transcript_digest / transcript_range first. `base_revision` is the document's
        revision from get_publish_metadata (stale: revision_conflict). Returns the new document. Nothing is sent to
        any platform."""
        changes: dict[str, Any] = {
            k: v for k, v in (("title", title), ("description", description), ("tags", tags)) if v is not None
        }
        if chapters is not None and clear_chapters:
            raise ToolError("give chapters or clear_chapters, not both")
        if chapters is not None:
            changes["chapters"] = chapters
        elif clear_chapters:
            changes["chapters"] = None
        return await run(publish_metadata.set_metadata, media, asset, changes, base_revision=base_revision)

    @server.tool(annotations=_READ_ONLY)
    async def get_not_speaker_spans(asset: str) -> dict[str, Any]:
        """The time ranges of the library asset `asset` tagged as NOT the speaker (an AI voice, played-back audio, a
        guest), stored beside the video: `{version, revision, asset, spans [{start, end, label}]}` in seconds. Filler,
        repeat and false-start candidates (find_cleanup_candidates) and the highlight speech-rate signal
        (suggest_highlights) skip words in them. Empty and revision 0 when nothing was tagged. `revision` is what
        set_not_speaker_spans's `base_revision` takes."""
        return await run(not_speaker.load, media, asset)

    @server.tool(annotations=_EDITS_PROJECT)
    async def set_not_speaker_spans(
        asset: str, spans: list[dict[str, Any]], base_revision: int | None = None
    ) -> dict[str, Any]:
        """REPLACE the not-the-speaker ranges of `asset` with `spans`, each `{start, end, label?}` in seconds into the
        asset (`[]` clears them; at most 500; overlapping ranges are merged). Find them by listening or by reading the
        transcript (transcript_range, get_frame); nothing detects a speaker automatically. `base_revision` is the
        document's revision from get_not_speaker_spans (stale: revision_conflict). Returns the new document."""
        return await run(not_speaker.set_spans, media, asset, spans, base_revision=base_revision)

    @server.tool(annotations=_READ_ONLY)
    async def get_camera_links(video: str) -> dict[str, Any]:
        """The separate camera files linked to the recording `video` (its own timeline, the one the editor shows):
        `{video, revision, links [{id, primary, camera, offset, camera_duration, track}]}`. `offset` is seconds the
        camera started after the recording (primary time t is camera time t - offset). Each link's clips are on its own
        track (`track`) and follow the recording's clips through every cut, trim, move and removal. `revision` is what
        the write tools' `base_revision` takes."""
        return await run(lambda: camera_link.list_links(store, media, resolve(video)))

    @server.tool(annotations=_READ_ONLY)
    async def estimate_camera_offset(video: str, camera: str) -> dict[str, Any]:
        """Measure how long after the recording `video` the camera file `camera` (an asset id) started, from the
        sound of both (the first ten minutes of each, cross-correlated): `{primary, camera, offset, confidence,
        analysed_seconds}`. `confidence` is 0 to 1; below about 0.3 the match is not trustworthy, so check it or give
        the offset by hand. Writes nothing."""
        return await run(lambda: camera_link.estimate_video_offset(media, resolve(video), camera))

    @server.tool(annotations=_EDITS_PROJECT)
    async def link_camera(
        video: str,
        camera: str,
        offset: float | None = None,
        estimate: bool = False,
        base_revision: int | None = None,
    ) -> dict[str, Any]:
        """Link the camera file `camera` (an asset id) to the recording `video` and add its track to the recording's
        timeline: the camera clips mirror the recording's clips, so cutting the main clip cuts the linked one. Give
        `offset` (seconds the camera started after the recording; negative: before) or `estimate=true` to measure it
        from the sound (refused when the match is too uncertain); with neither it is 0. New camera clips are a small
        muted picture in the bottom-right corner; change them with apply_ops (set_clip_properties). Returns the
        get_camera_links document plus `link` and, when estimated, `estimate`. `base_revision` is the timeline's
        revision (stale: revision_conflict)."""
        return await run(
            lambda: camera_link.link_camera(
                store, media, resolve(video), camera, offset=offset, estimate=estimate, base_revision=base_revision
            )
        )

    @server.tool(annotations=_EDITS_PROJECT)
    async def set_camera_offset(
        video: str, link: str, offset: float, base_revision: int | None = None
    ) -> dict[str, Any]:
        """Change the offset (seconds) of the camera link `link` (an id from get_camera_links); its camera clips are
        re-synced. Returns the get_camera_links document."""
        return await run(
            lambda: camera_link.set_link_offset(store, media, resolve(video), link, offset, base_revision=base_revision)
        )

    @server.tool(annotations=_EDITS_PROJECT)
    async def unlink_camera(video: str, link: str, base_revision: int | None = None) -> dict[str, Any]:
        """Remove the camera link `link` and its track (the camera clips go with it). Returns the get_camera_links
        document."""
        return await run(
            lambda: camera_link.unlink_camera(store, media, resolve(video), link, base_revision=base_revision)
        )

    @server.tool(annotations=_READ_ONLY)
    async def get_secret_findings(asset: str, status: str | None = None) -> dict[str, Any]:
        """The secrets found in the library asset `asset` (by scan_secrets), stored in a sidecar beside the video:
        `{version, revision, asset, sources, findings [{id, source, kind, label, start, end, earliest_start,
        frame_time, line, preview, length, fingerprint, status}]}`. `source` is "screen" or "speech"; `preview` is
        masked (the secret itself is never stored or returned); `status` is flagged, confirmed or dismissed, and the
        `status` argument filters. `sources` says what the last scan did per source (scanned, no_ocr, no_transcript).
        `revision` is what the write tools' `base_revision` takes. Empty and revision 0 before a scan. A tool error
        for an unknown asset."""
        return await run(secret_scan.load, media, asset, status=status)

    @server.tool(annotations=_EDITS_PROJECT)
    async def scan_secrets(
        asset: str, sources: list[str] | None = None, base_revision: int | None = None
    ) -> dict[str, Any]:
        """Scan the stored on-screen text (run ocr first) and transcript for secret-shaped text: key and token
        formats, private key headers, key-like names assigned a long random value, spoken character runs. `sources`
        limits it to "screen" and/or "speech". Hits are merged into the stored findings (review decisions of findings
        still detected are kept) and the new document is returned. This lowers the risk of publishing a secret and
        does not remove it: look at each finding with get_frame, then review_secrets. `base_revision` guards the
        write (stale: revision_conflict)."""
        return await run(secret_scan.scan, media, asset, sources, base_revision=base_revision)

    @server.tool(annotations=_EDITS_PROJECT)
    async def review_secrets(
        asset: str, ids: list[str], status: str, base_revision: int | None = None
    ) -> dict[str, Any]:
        """Record the decision for the findings `ids` of get_secret_findings: `confirmed` (a real secret, to redact),
        `dismissed` (a false alarm) or `flagged` (undecided). All or nothing. `base_revision` guards the write (stale:
        revision_conflict). Returns the new document."""
        return await run(secret_scan.review, media, asset, ids, status, base_revision=base_revision)

    @server.tool(annotations=_EDITS_PROJECT)
    async def redact_secrets_in_project(
        project: str,
        asset: str,
        pad: float = 1.0,
        region: dict[str, float] | None = None,
        screen_kind: str = "blur",
        spoken: str = "mute",
        dry_run: bool = False,
        base_revision: int | None = None,
    ) -> dict[str, Any]:
        """Redact the CONFIRMED findings of library asset `asset` (get_secret_findings, review_secrets) in timeline
        project `project` as ONE edit (one revision, one undo step, all or none). A screen finding becomes a
        `blur` (or `box`) of `region` ({x, y, w, h} fractions of the frame; the scan knows when a secret was on
        screen, not where, so the default is the whole frame: pass the terminal pane to hide less); a spoken one a
        `mute` (or `bleep`). Each is widened by `pad` seconds. Flagged and dismissed findings are left alone and
        nothing confirmed is an error. `dry_run=true` writes nothing. `base_revision` (from show_timeline) guards
        the write. Returns the apply_ops result plus `redacted` {asset, count, by_kind, pad, finding_revision}."""
        return await run(
            redact_secrets.apply_confirmed,
            media,
            store,
            project,
            asset,
            pad=pad,
            region=region,
            screen_kind=screen_kind,
            spoken=spoken,
            dry_run=dry_run,
            base_revision=base_revision,
        )

    @server.tool(annotations=_EDITS_PROJECT)
    async def review_highlight(
        asset: str,
        start: float,
        end: float,
        state: str | None,
        adjusted_start: float | None = None,
        adjusted_end: float | None = None,
        base_revision: int | None = None,
    ) -> dict[str, Any]:
        """Accept (`"accepted"`) or dismiss (`"dismissed"`) one highlight suggestion of `asset` (`"pending"` with adjusted edges only keeps the edges), or set `state` to null
        to make it pending again. `start` and `end` are the suggestion's scored window exactly as suggest_highlights
        returned them (they make its key). `adjusted_start` / `adjusted_end` (both or neither) keep different edges
        you want cut. It changes no timeline; make_short does that and accepts too. `base_revision` is the reviews'
        revision from get_highlight_reviews (stale: revision_conflict). Returns the reviews document."""
        return await run(
            highlight_review.set_review,
            media,
            asset,
            highlight_review.key_of(start, end),
            state,
            start=start,
            end=end,
            adjusted_start=adjusted_start,
            adjusted_end=adjusted_end,
            base_revision=base_revision,
        )

    @server.tool(annotations=_EDITS_PROJECT)
    async def make_short(
        video: str,
        asset: str,
        ranges: list[dict[str, Any]],
        kind: str = "short",
        base_revision: int | None = None,
    ) -> dict[str, Any]:
        """Make highlight suggestions into labelled clips at the end of the main track of `video`'s own timeline (the
        one the editor shows), in ONE atomic batch, and mark them accepted. `ranges` is a list of `{"start",
        "end", "title"}` (seconds of the asset: a suggest_highlights candidate's start/end, or your own edges; add
        `"scored": {"start", "end"}` with the candidate's window if `start`/`end` differ from it, so the right
        suggestion is accepted). `kind` `short` (default) crops each to the centre 9:16 of the frame (captions are
        burned in at export); `clip` keeps the whole frame. `base_revision` is the timeline's (show_video_timeline;
        stale: revision_conflict). Returns the apply_ops result plus `made` (key, clip id, label, edges) and the new
        `reviews`. Undo is a remove_clip per `made` clip via apply_ops."""
        return await run(
            lambda: highlight_review.make_clips(
                media, store, resolve(video), asset, ranges, kind, base_revision=base_revision
            )
        )

    @server.tool(annotations=_REPLACES_PROJECT)
    async def apply_plan(
        plan: dict[str, Any], dry_run: bool = False, base_revision: int | None = None, video: str | None = None
    ) -> dict[str, Any]:
        """Build a WHOLE timeline from ONE JSON edit plan instead of dozens of single edits (a highlights reel: one
        call). `plan` is `{"schema_version": 1, "project": "<name>", "mode": "create"|"replace", "tracks": [{"kind":
        "video", "clips": [{"asset": "a_...", "in": 12.5, "out": 41, "transition": "crossfade",
        "transition_duration": 1}, {"kind": "text", "text": "Title", "out": 3}]}]}`; call get_edit_plan_schema for
        the full format (it is strict: unknown fields are errors). Clip `in`/`out` are seconds of the asset, so a
        suggest_highlights candidate's `start`/`end` go straight in. The first video track is the magnetic main
        track (clips back to back); tracks with `"magnetic": false` place clips with `start`. Mode `create` (the
        default) fails if the project exists; mode `replace` needs `base_revision` (from show_timeline; also
        allowed inside the plan) or `"replace_unconditionally": true`. It is atomic: the project is built in memory
        and saved once, and a plan with ANY problem creates and changes nothing. `dry_run=true` only validates and
        describes the result. A tool error for an invalid plan carries EVERY problem as JSON
        `{"error": "plan_invalid", "errors": [{"path": "/tracks/0/clips/3/out", "code": "plan.clip.out_of_range",
        "message", "hint"}]}`: fix them all and call again. A stale `base_revision` is a revision_conflict error.
        Returns project, revision, action, clips, duration, per-track summary, warnings and plan_hash. With `video`
        (a path, as for list_videos) the plan replaces that recording's OWN timeline (the one the editor shows) in one
        undoable edit instead of a named project: `project` and `mode` are ignored, `base_revision` is the timeline's
        revision (show_timeline with video), and canvas, chapters and markers are kept; `dry_run` returns the result as
        `timeline`."""
        return await run(
            lambda: edit_plan.apply_plan(
                media,
                store,
                plan,
                dry_run=dry_run,
                base_revision=base_revision,
                target=None if video is None else project.video_ops_target(store, media, resolve(video)),
            )
        )

    @server.tool(annotations=_REPLACES_PROJECT)
    async def condensed_plan(
        asset: str,
        keep: list[dict[str, Any]],
        target_seconds: float,
        project: str | None = None,
        dead_mode: str = "cut",
        dead_stretches: list[dict[str, Any]] | None = None,
        dead_preset: str = dead_stretches.DEFAULT_PRESET,
        order: str = "source",
        tolerance_seconds: float | None = None,
        mode: str = "create",
        base_revision: int | None = None,
        replace_unconditionally: bool = False,
        apply: bool = False,
        transition: str = "cut",
        transition_duration: float = 0.5,
        joins: list[dict[str, Any]] | None = None,
        video: str | None = None,
        silences: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build a condensed edit plan for the library asset `asset` from the spans YOU chose to keep (`keep`:
        `[{start, end}]` seconds, e.g. suggest_highlights candidates) and report it against `target_seconds`. By
        default it is a DRY RUN that writes nothing: read `target` (`difference` = output minus target, `status`
        on_target / over_target / under_target: over or under is a warning, never an error), `totals` (asset, kept,
        cut, cut_dead, sped_up (always 0: the plan does not speed spans up), output), every kept span in `spans`
        with its source and output times, `dropped` (spans outside the asset or under 0.1 s) and `warnings`; `plan` is
        the edit plan itself. Then call again with `apply=true` to create the timeline `project` (the same as
        apply_plan on `plan`; `mode` create or replace, replace needs `base_revision` or
        `replace_unconditionally`), which renders like any timeline. Keep spans are clipped to the asset and, with
        `order` "source" (default), sorted and merged when they overlap or touch ("given" keeps your order). Dead
        stretches (`dead_mode` "cut", default: remove them from inside the kept spans, splitting a span; "keep":
        leave them in) come from find_dead_stretches with `dead_preset`, or from `dead_stretches` (`[{start,
        end}]`) if you give them; without a transcript or scenes they are skipped with a warning. A tool error for
        bad arguments, an unknown asset, an invalid plan (plan_invalid with every problem), a stale revision, or
        nothing left to keep (code plan.empty). Every join between two spans (a jump cut) is a plain cut unless
        `transition` is "crossfade" (a fade of `transition_duration` seconds, default 0.5, at every join); `joins`
        `[{at, transition, duration}]` overrides the join before span number `at` of the report (from 1) with
        "cut" or "crossfade". A crossfade overlaps the spans, so the output is shorter by its length (`spans[]`
        report each join's `transition` and `transition_duration`); one too long for its neighbours is shortened
        (warning condensed.transition_shortened). Instead of `project`, `video` (a path, as for list_videos) makes the plan
        against that recording's OWN timeline, the one the editor shows: the dry run reports the result and `apply=true`
        replaces its clips in one undoable edit; `base_revision` is then the timeline's revision (show_timeline with
        `video`; stale: revision_conflict), and `mode` and `replace_unconditionally` are ignored. `silences`
        (`{min_silence, keep}`, `{}` for the defaults 1.0 and 0.25, as cut_silences / apply_cleanup take) trims the
        recording's stored silences out of the kept spans too, so `target`, `totals.output` and `spans` are the length
        AFTER trimming (`totals.cut_silence` and `silences` say how much went): size `keep` to hit the target in one pass.
        Applying gives the same clips as the plan followed by apply_cleanup with `silences`. It needs a stored silence
        scan (media_report with prepare), else a tool error; `joins[].at` counts the trimmed spans."""

        def build() -> dict[str, Any]:
            return condensed_engine.build_condensed_plan(
                media,
                store,
                asset,
                keep,
                target_seconds,
                project,
                dead_mode=dead_mode,
                dead_stretches=dead_stretches,
                dead_preset=dead_preset,
                order=order,
                tolerance_seconds=tolerance_seconds,
                mode=mode,
                base_revision=base_revision,
                replace_unconditionally=replace_unconditionally,
                apply=apply,
                transition=transition,
                transition_duration=transition_duration,
                joins=joins,
                silences=silences,
                target=None if video is None else project_module.video_ops_target(store, media, resolve(video)),
            )

        return await run(build)

    @server.tool(annotations=_REPLACES_PROJECT)
    async def highlights_video(
        asset: str,
        keep: list[dict[str, Any]],
        target_seconds: float,
        project: str,
        silences: dict[str, Any] | None = None,
        cleanup: list[dict[str, Any]] | None = None,
        chapters: list[dict[str, Any]] | None = None,
        intro_title: str | None = None,
        clips: list[dict[str, Any]] | None = None,
        camera: dict[str, Any] | str | None = None,
        render: dict[str, Any] | None = None,
        shorts: dict[str, Any] | None = None,
        dead_mode: str = "cut",
        dead_preset: str = dead_stretches.DEFAULT_PRESET,
        tolerance_seconds: float | None = None,
        mode: str = "create",
        base_revision: int | None = None,
        replace_unconditionally: bool = False,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        """The steps AFTER you have read the sections and chosen the topics, in one call: condensed_plan, apply_cleanup,
        chapters, the long-form render and the shorts. It does not choose for you: `keep` (`[{start, end}]` of the
        asset), `chapters` (`[{source_at, title}]`, moments of the recording; one whose moment was cut slides to the
        next kept one), `cleanup` (the find_cleanup_candidates entries you kept) and `clips` (`[{start, end, title}]`,
        e.g. from find_clips) are yours. `silences` (`{min_silence, keep}`, `{}` for the defaults) trims the stored
        silences and is sized into the plan, so `duration` is the length after trimming and cleanup against
        `target_seconds`. `intro_title` adds a chapter at 0:00 when the first one starts later. `dry_run` is TRUE by
        default: nothing is written or rendered, and the result is the plan (`plan`, `duration`), the `chapters` with
        YouTube's `problems`, the `cleanup` saving and the `shorts` layout (stacked screen over camera when a camera
        tile is found or given as `camera` {x, y, w, h} / {corner, width} / "none", else a centre crop with a warning).
        Read it, then call again with `dry_run` false: it creates the timeline `project` (`mode` create or replace, as
        condensed_plan), applies the cleanup and chapters, queues the long-form render (`render`: output, preset,
        captions, chapter_cards, ... as queue_renders) and the shorts (`shorts`: output_dir, preset, captions, ...
        as export_project) and returns `render` and `shorts_batch` with the `batch_id`s to poll with
        render_queue_status. It STOPS when the chapters break YouTube's rules: nothing is written, `stopped` {code,
        message, fix} says so and `applied` is false. Over or under the target is only a warning."""
        return await run(
            lambda: highlights_video_engine.highlights_video(
                media,
                store,
                jobs,
                asset,
                keep,
                target_seconds,
                project,
                silences=silences,
                cleanup=cleanup,
                chapters=chapters,
                intro_title=intro_title,
                clips=clips,
                camera=camera,
                render=render,
                shorts=shorts,
                dead_mode=dead_mode,
                dead_preset=dead_preset,
                tolerance_seconds=tolerance_seconds,
                mode=mode,
                base_revision=base_revision,
                replace_unconditionally=replace_unconditionally,
                dry_run=dry_run,
                principal=principal(),
            )
        )

    @server.tool(annotations=_READ_ONLY)
    async def get_edit_plan_schema() -> dict[str, Any]:
        """The JSON Schema (draft 2020-12) of the edit plan that apply_plan takes, `schema_version` 1: every field,
        its type, range and default. Constraints a schema cannot express (assets exist, in/out within the asset,
        no overlaps) are checked by apply_plan and reported with stable `plan.*` codes."""
        return edit_plan.schema()

    @server.tool(annotations=_REPLACES_PROJECT)
    async def apply_ops(
        ops: dict[str, Any],
        dry_run: bool = False,
        base_revision: int | None = None,
        continue_on_error: bool = False,
        video: str | None = None,
    ) -> dict[str, Any]:
        """Edit an EXISTING timeline with a BATCH of operations, all or none, in one call (and try it first with
        `dry_run=true`, which writes nothing and returns the resulting project as `timeline`). `ops` is the document
        `{"schema_version": 1, "project": "<name>", "ops": [{"op": "add_clip", "id": "c1", "asset": "a_...", "in": 0,
        "out": 10}, {"op": "set_transition", "clip": "c1", "transition": "crossfade", "duration": 1}, ...]}`; the ops
        are add_clip, trim_clip, split_clip (cut at a timeline time), move_clip, remove_clip (`ripple`), delete_range (a timeline span, rippled on the main track), set_transition, set_clip_properties (incl. `crop`), add_text_clip,
        set_text_properties, add_track, remove_track, move_track, place_clip, detach_audio (a video clip's sound becomes its own linked clip on an audio track, the picture silent), link_clips / unlink_clips (clips with the same `link` in show_timeline are trimmed, moved, cut and deleted together; `linked: false` on trim_clip, move_clip, place_clip, split_clip, remove_clip or delete_range edits one clip alone, e.g. to offset the sound), cut_words (delete spoken words by transcript span), cut_silences (remove silences inside the clips), add_chapter, set_chapter, remove_chapter, add_marker, set_marker, remove_marker (named flags on the timeline, listed in show_timeline), set_keyframes (animate x, y, scale, opacity or volume over time), set_canvas (the output ratio), set_loudness (normalise the export to a LUFS target), stack_layout (a stacked 9:16 short from two regions), set_track_flags (lock, hide or mute a
        track); call get_edit_ops_schema for every field
        (strict: unknown ops and fields are errors). Clips and tracks are addressed by id (show_timeline lists them);
        give a creating op (add_clip, add_text_clip, add_track) an `id` and later ops in the batch can use it. Indexes
        are zero-based. The ops run in order on an in-memory copy and are saved once only if every one succeeds; the
        first op the project refuses stops the batch. `continue_on_error=true` (dry run only) keeps going to report
        every independent problem (ops that use an id from a failed op are `ops.skipped_dependency`).
        `base_revision` (from show_timeline) fails with revision_conflict, writing nothing, if the timeline has moved
        on. A tool error for an invalid batch carries the report as JSON `{"error": "ops_invalid", "errors":
        [{"path": "/ops/3", "code": "ops.clip.not_found", "message", "hint"}], "applied", "results"}`. Returns project,
        revision, applied, per-op results with the ids they touched, the per-track summary and warnings.
        With `video` (a recording in the workspace) the batch edits THAT video's own timeline, the one the editor
        shows, instead of a named project: `project` may then be left out of `ops`, and the clip ids are the ones
        show_video_timeline lists (the editor's own edits: trim, move, lane toggles)."""

        def apply() -> dict[str, Any]:
            if video is None:
                return edit_ops.apply_ops(
                    media, store, ops, dry_run=dry_run, base_revision=base_revision, continue_on_error=continue_on_error
                )
            source = resolve(video)
            return edit_ops.apply_ops(
                media,
                store,
                edit_ops.with_project(ops, source),
                dry_run=dry_run,
                base_revision=base_revision,
                continue_on_error=continue_on_error,
                target=project.video_ops_target(store, media, source),
            )

        return await run(apply)

    @server.tool(annotations=_READ_ONLY)
    async def find_cleanup_candidates(
        asset: str,
        fillers: list[str] | None = None,
        contextual: list[str] | None = None,
        kinds: list[str] | None = None,
        min_probability: float = speech_cleanup.DEFAULT_MIN_PROBABILITY,
        min_confidence: float = speech_cleanup.DEFAULT_MIN_CONFIDENCE,
        pause: float = speech_cleanup.DEFAULT_PAUSE,
        restart_pause: float = speech_cleanup.DEFAULT_RESTART_PAUSE,
        start: float | None = None,
        end: float | None = None,
    ) -> dict[str, Any]:
        """Find filler words, repeated words and false starts in the stored transcript of the library asset `asset`,
        as spans to REVIEW (nothing is changed). Each candidate has `kind` (filler | repeat | false_start), `text`,
        source seconds `start` / `end`, `first_word` / `last_word` (what cut_words takes), `confidence`, `reason`,
        `context_before` / `context_after` and the pauses around it. Fillers: um, uh, er, ah, hmm always; `you know`
        and `like` only when set off by punctuation or pauses; `fillers` / `contextual` replace those lists. Words below
        `min_probability` are never flagged (whisper invents low-probability words over silence). Whisper often drops
        fillers when it transcribes, so none found (see `notes`) may only mean it left them out. Drop the candidates
        you want to keep, then pass the rest to apply_cleanup. Without a transcript this is a tool error: run
        transcribe_asset."""
        return await run(
            speech_cleanup.find_candidates,
            media,
            asset,
            fillers=fillers,
            contextual=contextual,
            kinds=kinds,
            min_probability=min_probability,
            min_confidence=min_confidence,
            pause=pause,
            restart_pause=restart_pause,
            start=start,
            end=end,
        )

    @server.tool(annotations=_EDITS_PROJECT)
    async def apply_cleanup(
        project: str,
        selection: list[dict[str, Any]] | None = None,
        silences: dict[str, Any] | None = None,
        asset: str | None = None,
        pad: float | None = None,
        dry_run: bool = False,
        base_revision: int | None = None,
    ) -> dict[str, Any]:
        """Apply a REVIEWED cleanup to the timeline project `project` as ONE edit (one revision, one undo step, all or
        none). `selection` is the candidates of find_cleanup_candidates you kept (each with `first_word` and
        `last_word`, or a plain `{start, end}` in source seconds); they are cut with cut_words. `silences`
        (`{}` for the defaults, or `{"min_silence": 1.0, "keep": 0.25}`) also removes the stored silences inside the
        main track's clips, keeping `keep` seconds each side; it needs a stored silence scan (media_report with prepare=true). `asset` says
        whose transcript the selection is in (default: the one asset of the main track). `dry_run=true` writes
        nothing: the result's `cleanup` lists what would go and `output_seconds_saved`. `base_revision` (from
        show_timeline) fails with revision_conflict if the timeline moved on. Returns the apply_ops result plus
        `cleanup` {words, silences, source_seconds, output_seconds_saved, duration_before, duration_after, warnings}.
        Undo is one step."""
        return await run(
            speech_cleanup.apply_cleanup,
            media,
            store,
            project,
            selection,
            silences,
            asset=asset,
            pad=pad,
            dry_run=dry_run,
            base_revision=base_revision,
        )

    @server.tool(annotations=_READ_ONLY)
    async def get_edit_ops_schema() -> dict[str, Any]:
        """The JSON Schema (draft 2020-12) of the operations document apply_ops takes, `schema_version` 1: every op
        and its fields. Constraints a schema cannot express (ids exist, assets exist, in/out within the asset, no
        overlaps) are checked by apply_ops and reported with stable `ops.*` / `plan.*` codes."""
        return edit_ops.schema()

    @server.tool(annotations=_EDITS_PROJECT)
    async def add_clip_to_timeline(
        name: str,
        video: str | None = None,
        position: int | None = None,
        in_point: float = 0.0,
        out_point: float | None = None,
        track: int | None = None,
        start: float | None = None,
        asset: str | None = None,
        base_revision: int | None = None,
    ) -> dict[str, Any]:
        """Add a clip of `video` (path relative to the root; an audio file for an audio track) or of the
        asset with id `asset` (from list_assets): give exactly one of the two. It goes on a
        track, using seconds `in_point`..`out_point` of it (default: all). `track` is a track number
        from show_timeline (default: the main video track). On the main track `position` (from 1)
        inserts it there, default the end; on any other track `start` (seconds) places it, default
        after the last clip. `base_revision` (optional): fail with revision_conflict instead of editing if
        the timeline has changed since that revision."""
        project_ = await run(
            lambda: timeline_service.add_clip(
                store,
                media,
                name,
                video,
                asset=asset,
                track_id=None if track is None else timeline_track(name, track, base_revision),
                index=None if position is None else position - 1,
                start=start,
                in_point=in_point,
                out_point=out_point,
                base_revision=base_revision,
            )
        )
        return timeline_result(name, project_)

    @server.tool(annotations=_EDITS_PROJECT)
    async def trim_timeline_clip(
        name: str,
        clip: int,
        in_point: float | None = None,
        out_point: float | None = None,
        track: int | None = None,
        base_revision: int | None = None,
    ) -> dict[str, Any]:
        """Change which part of its source clip number `clip` (on `track`, default the main video
        track) uses, in seconds into the source. Trimming the left edge of a clip on a free track
        moves its start so the content stays where it is. `base_revision` (optional): fail with revision_conflict instead of editing if the timeline has changed since that revision."""
        if in_point is None and out_point is None:
            raise ToolError("pass in_point and/or out_point")
        project_ = await run(
            lambda: timeline_service.trim_clip(
                store,
                media,
                name,
                timeline_clip(name, clip, track, base_revision),
                in_point=in_point,
                out_point=out_point,
                base_revision=base_revision,
            )
        )
        return timeline_result(name, project_)

    @server.tool(annotations=_EDITS_PROJECT)
    async def move_timeline_clip(
        name: str, clip: int, to_position: int, base_revision: int | None = None
    ) -> dict[str, Any]:
        """Move clip number `clip` to `to_position` (both from 1). `base_revision` (optional): fail with revision_conflict instead of editing if the timeline has changed since that revision."""
        project_ = await run(
            lambda: timeline_service.move_clip(
                store,
                name,
                timeline_clip(name, clip, None, base_revision),
                to_position - 1,
                media,
                base_revision=base_revision,
            )
        )
        return timeline_result(name, project_)

    @server.tool(annotations=_REPLACES_PROJECT)
    async def remove_timeline_clip(
        name: str, clip: int, track: int | None = None, base_revision: int | None = None
    ) -> dict[str, Any]:
        """Remove clip number `clip` (on `track`, default the main video track) from the timeline;
        the source file is untouched. `base_revision` (optional): fail with revision_conflict instead of editing if the timeline has changed since that revision."""
        project_ = await run(
            lambda: timeline_service.remove_clip(
                store, name, timeline_clip(name, clip, track, base_revision), media, base_revision=base_revision
            )
        )
        return timeline_result(name, project_)

    @server.tool(annotations=_EDITS_PROJECT)
    async def set_timeline_transition(
        name: str, clip: int, transition: str, duration: float = 1.0, base_revision: int | None = None
    ) -> dict[str, Any]:
        """Set how clip number `clip` joins the clip before it: transition "cut" or "crossfade"
        (`duration` seconds). The first clip has nothing to fade from. `base_revision` (optional): fail with revision_conflict instead of editing if the timeline has changed since that revision."""
        project_ = await run(
            lambda: timeline_service.set_transition(
                store,
                name,
                timeline_clip(name, clip, None, base_revision),
                transition,
                0.0 if transition == "cut" else duration,
                media,
                base_revision=base_revision,
            )
        )
        return timeline_result(name, project_)

    @server.tool(annotations=_EDITS_PROJECT)
    async def add_timeline_track(name: str, kind: str = "video", base_revision: int | None = None) -> dict[str, Any]:
        """Add an empty track ("video" or "audio") on top of the stack. Clips on it are placed by start
        time and may overlap clips on other tracks; a later video track draws over earlier ones. `base_revision` (optional): fail with revision_conflict instead of editing if the timeline has changed since that revision."""
        return timeline_result(
            name, await run(lambda: timeline_service.add_track(store, name, kind, media, base_revision=base_revision))
        )

    @server.tool(annotations=_REPLACES_PROJECT)
    async def remove_timeline_track(name: str, track: int, base_revision: int | None = None) -> dict[str, Any]:
        """Remove track number `track` (from show_timeline) and its clips. The last video track stays. `base_revision` (optional): fail with revision_conflict instead of editing if the timeline has changed since that revision."""
        project_ = await run(
            lambda: timeline_service.remove_track(
                store, name, timeline_track(name, track, base_revision), media, base_revision=base_revision
            )
        )
        return timeline_result(name, project_)

    @server.tool(annotations=_EDITS_PROJECT)
    async def move_timeline_track(
        name: str, track: int, to_position: int, base_revision: int | None = None
    ) -> dict[str, Any]:
        """Change track number `track`'s place in the stack to `to_position` (both from 1). `base_revision` (optional): fail with revision_conflict instead of editing if the timeline has changed since that revision."""
        project_ = await run(
            lambda: timeline_service.move_track(
                store,
                name,
                timeline_track(name, track, base_revision),
                to_position - 1,
                media,
                base_revision=base_revision,
            )
        )
        return timeline_result(name, project_)

    @server.tool(annotations=_EDITS_PROJECT)
    async def place_timeline_clip(
        name: str,
        clip: int,
        track: int,
        start: float | None = None,
        to_track: int | None = None,
        base_revision: int | None = None,
    ) -> dict[str, Any]:
        """Move clip number `clip` on `track` to `start` seconds and/or onto `to_track` (same kind).
        Only for tracks that place clips by time, not the main track (use move_timeline_clip). `base_revision` (optional): fail with revision_conflict instead of editing if the timeline has changed since that revision."""
        if start is None and to_track is None:
            raise ToolError("pass start and/or to_track")
        project_ = await run(
            lambda: timeline_service.place_clip(
                store,
                name,
                timeline_clip(name, clip, track, base_revision),
                start=start,
                track_id=None if to_track is None else timeline_track(name, to_track, base_revision),
                media=media,
                base_revision=base_revision,
            )
        )
        return timeline_result(name, project_)

    @server.tool(annotations=_EDITS_PROJECT)
    async def set_timeline_clip(
        name: str,
        clip: int,
        track: int | None = None,
        gain: float | None = None,
        muted: bool | None = None,
        x: float | None = None,
        y: float | None = None,
        scale: float | None = None,
        opacity: float | None = None,
        brightness: float | None = None,
        contrast: float | None = None,
        saturation: float | None = None,
        fit: str | None = None,
        fade_in: float | None = None,
        fade_out: float | None = None,
        speed: float | None = None,
        denoise: float | None = None,
        duck: float | None = None,
        audio_tracks: list[int] | None = None,
        all_audio_tracks: bool = False,
        base_revision: int | None = None,
    ) -> dict[str, Any]:
        """Set properties of clip number `clip` on `track` (default the main video track): volume
        `gain` (0..4, 1 = unchanged) and `muted`; `x`/`y` (centre, 0..1 of the frame), `scale` (an overlay's
        width as a fraction of the frame, a main-track clip's size relative to its fitted picture; 0.05..4)
        and `opacity` (0..1); colour `brightness`
        (-1..1), `contrast` and `saturation` (0..3, 1 = unchanged); `fit` (`letterbox`, `crop` to fill, or
        `default` for the export's fit); `fade_in` and `fade_out` (seconds, 0..10, together at most the clip's length:
        the picture ramps up from black and the sound from silence over `fade_in` at the clip's start, and down over
        `fade_out` at its end; media clips only); `speed` (0.25..4, 1 = normal, media clips only: plays the clip that many times as fast with the sound's pitch kept, so it lasts (out - in) / speed and the clips after it move; keyframes and chapters stay on the source); `denoise` (0..1, 0 = off: noise reduction of the clip's sound, strength 0..1); `duck` (dB, 0..18, 0 = off: lowers this clip's sound by about that much while the main track's sound is loud, for music under speech; no effect on the main track); `audio_tracks` (1-based audio stream numbers of the source, as listed by list_assets, to play mixed, e.g. [2] for the microphone of an OBS recording) or `all_audio_tracks` true to go back to every stream. Only the values you pass change. `base_revision` (optional): fail with revision_conflict instead of editing if the timeline has changed since that revision."""
        values = {
            "gain": gain, "muted": muted, "x": x, "y": y, "scale": scale, "opacity": opacity,
            "brightness": brightness, "contrast": contrast, "saturation": saturation, "fit": fit,
            "fade_in": fade_in, "fade_out": fade_out, "speed": speed, "denoise": denoise, "duck": duck,
        }  # fmt: skip
        changes: dict[str, Any] = {k: v for k, v in values.items() if v is not None}
        if audio_tracks is not None:
            changes["audio_tracks"] = audio_tracks
        elif all_audio_tracks:
            changes["audio_tracks"] = None
        if not changes:
            raise ToolError("pass at least one property to change")
        project_ = await run(
            lambda: timeline_service.set_clip_properties(
                store,
                name,
                timeline_clip(name, clip, track, base_revision),
                media=media,
                base_revision=base_revision,
                **changes,
            )
        )
        return timeline_result(name, project_)

    @server.tool(annotations=_EDITS_PROJECT)
    async def set_clip_crop(
        name: str,
        clip: int,
        track: int | None = None,
        x: float | None = None,
        y: float | None = None,
        w: float | None = None,
        h: float | None = None,
        aspect: str | None = None,
        center_x: float = 0.5,
        center_y: float = 0.5,
        zoom: float = 1.0,
        clear: bool = False,
        base_revision: int | None = None,
    ) -> dict[str, Any]:
        """Crop clip number `clip` on `track` (default the main video track) to a region of its source frame,
        e.g. a 9:16 slice of a 16:9 recording for a vertical short. Give ONE of: `x`,`y`,`w`,`h` together (fractions
        of the source frame, origin top-left; x,y 0..1, w,h 0.02..1, x+w and y+h <= 1); or `aspect` such as "9:16"
        (the largest region of that shape, centred on `center_x`/`center_y`, 0..1, and zoomed in by `zoom` >= 1;
        computed from the clip's source size, so you never do the arithmetic); or `clear=true` to remove the crop.
        Render at the same aspect (render_timeline width/height, e.g. 1080x1920) and the cropped picture fills the
        frame. Text and audio clips can't be cropped. `base_revision` (optional): fail with revision_conflict
        instead of editing if the timeline has changed since that revision."""
        explicit = [v is not None for v in (x, y, w, h)]
        if any(explicit) and not all(explicit):
            raise ToolError("give all of x, y, w, h together")
        if sum([all(explicit), aspect is not None, clear]) != 1:
            raise ToolError("give exactly one of x/y/w/h, aspect, or clear")
        project_ = await run(
            lambda: timeline_service.set_clip_crop(
                store,
                name,
                timeline_clip(name, clip, track, base_revision),
                media=media,
                crop={"x": x, "y": y, "w": w, "h": h} if all(explicit) else None,  # type: ignore[dict-item]
                aspect=aspect,
                center_x=center_x,
                center_y=center_y,
                zoom=zoom,
                clear=clear,
                base_revision=base_revision,
            )
        )
        return timeline_result(name, project_)

    @server.tool(annotations=_EDITS_PROJECT)
    async def add_timeline_text(
        name: str,
        text: str,
        track: int | None = None,
        start: float = 0.0,
        duration: float = 3.0,
        size: float = 0.08,
        color: str = "#ffffff",
        x: float = 0.5,
        y: float = 0.85,
        base_revision: int | None = None,
    ) -> dict[str, Any]:
        """Add a text title for `duration` seconds from `start`, on an overlay video track (`track` number
        from show_timeline; default the first overlay track, which add_timeline_track creates).
        `size` is the text height as a fraction of the frame, `color` is #rrggbb, `x`/`y` the centre. `base_revision` (optional): fail with revision_conflict instead of editing if the timeline has changed since that revision."""

        def work() -> timeline.Project:
            loaded = timeline_service.load_existing(store, name, media, base_revision=base_revision)
            if track is None:
                chosen = next((t for t in loaded.tracks if t.kind == "video" and not t.magnetic), None)
                if chosen is None:
                    raise TimelineError("no overlay video track; create one with add_timeline_track first")
                track_id = chosen.id
            else:
                track_id = timeline_service.track_at(loaded, track).id
            return timeline_service.add_text_clip(
                store,
                name,
                track_id,
                text,
                duration,
                media=media,
                base_revision=base_revision,
                start=start,
                font_size=size,
                color=color,
                x=x,
                y=y,
            )

        return timeline_result(name, await run(work))

    @server.tool(annotations=_EDITS_PROJECT)
    async def set_timeline_text(
        name: str,
        clip: int,
        track: int,
        text: str | None = None,
        size: float | None = None,
        color: str | None = None,
        base_revision: int | None = None,
    ) -> dict[str, Any]:
        """Change the words, `size` or `color` of text clip number `clip` on `track`. `base_revision` (optional): fail with revision_conflict instead of editing if the timeline has changed since that revision."""
        if text is None and size is None and color is None:
            raise ToolError("pass text, size and/or color")
        project_ = await run(
            lambda: timeline_service.set_text_properties(
                store,
                name,
                timeline_clip(name, clip, track, base_revision),
                media=media,
                base_revision=base_revision,
                text=text,
                font_size=size,
                color=color,
            )
        )
        return timeline_result(name, project_)

    @server.tool(annotations=_REPLACES_PROJECT)
    async def render_timeline(
        name: str,
        output: str | None = None,
        overwrite: bool = False,
        width: int | None = None,
        height: int | None = None,
        preset: str | None = None,
        fit: str | None = None,
        captions: str | bool | None = None,
        caption_range: dict[str, float] | None = None,
        caption_font_size: float | None = None,
        caption_highlight_color: str | None = None,
        caption_position: str | None = None,
        caption_tracks: list[int] | None = None,
        chapter_cards: str | bool | None = None,
    ) -> dict[str, Any]:
        """Render the timeline to an mp4 in the root (default '<name>-render.mp4'). Refuses to replace an
        existing file unless overwrite=true. Re-encodes, so it can take a while for long clips. `width` and
        `height` (both or neither; even whole numbers 64..4096, e.g. 1080 x 1920 for a vertical short) set the
        output frame; by default it is the first clip's size. `preset` (see list_export_presets: youtube-1080p,
        vertical-1080, square-1080, draft-720) sets size, frame rate and encoder in one go; an explicit width and
        height beat the preset's size (explicit > preset > first clip). `fit` chooses what happens when a picture's
        aspect differs from the frame: "letterbox" (default: scale to fit, black bars) or "crop" (scale to cover and
        cut the overflow, centered); a clip with its own crop is not affected. `captions` burns in word-highlighted
        captions from the clips' transcripts (transcribe the assets first): a style name from list_caption_styles
        (classic, shorts, minimal) or true for the default; they sit on top of everything, at the output size. By
        default they come from the main video track's unmuted clips (`caption_tracks`: 1-based track numbers
        instead); `caption_range` {start, end} (timeline seconds) limits them; `caption_font_size` (fraction of the
        frame height), `caption_highlight_color` (#RRGGBB) and `caption_position` (top, middle, bottom) override the
        style. Captions are a render option, not part of the timeline. `chapter_cards` ("lower_third", "title_card" or
        true for the lower third; off by default) shows each published chapter's title for about 3 seconds from where
        the chapter starts; preview_frame takes the same option, so check a card there first. Returns name, output, duration and the
        preset, fit, width, height, fps used and `captions` (null, or style, clips_with_transcript,
        clips_without, words, lines, events)."""

        if not inline_render:
            raise RenderUsesQueueError(
                "render_timeline renders inside the server process, which a hosted server never does"
            )

        def work() -> dict[str, Any]:
            caption_request = captions_module.request(
                captions, caption_range, caption_font_size, caption_highlight_color, caption_position, caption_tracks
            )
            project_, filename, out_id = timeline_service.plan_render(
                store, media, name, output, overwrite, width, height, preset, fit, caption_request,
                chapter_cards_module.request(chapter_cards),
            )  # fmt: skip
            used = timeline_service.run_render(
                project_, media, out_id, width=width, height=height, preset=preset, fit=fit,
                caption_request=caption_request,
            )  # fmt: skip
            return timeline_service.render_result(name, filename, project_, used)

        return await run(work)

    @server.tool(annotations=_REPLACES_PROJECT)
    async def queue_renders(renders: list[dict[str, Any]]) -> dict[str, Any]:
        """Queue several renders at once and return immediately (they run in the background, a few at a time:
        see `concurrency` in the result). Each item of `renders` is the options of render_timeline plus the
        timeline: {project, output, overwrite, width, height, preset, fit, captions, caption_range,
        caption_font_size, caption_highlight_color, caption_position, caption_tracks, chapter_cards}; e.g. one highlight reel
        {project: "reel", preset: "youtube-1080p"} and several shorts {project: "clip1", preset: "vertical-1080",
        captions: "shorts"}. At most 50. Give each render of one timeline its own `output`. Returns
        {batch_id, concurrency, total, counts, finished, jobs: [{index, job_id, output, state, progress, error,
        result}]} with one job per item in order; state is queued, running, done, failed or cancelled. A render that
        cannot start (unknown timeline, bad preset, output exists) is already `failed` with error {code, message}
        and does not stop the others; neither does one that fails later. Poll with render_queue_status, stop with
        cancel_renders."""
        return await run(lambda: render_queue.submit_batch(jobs, store, media, renders, principal=principal()))

    @server.tool(annotations=_REPLACES_PROJECT)
    async def export_project(
        mode: str,
        video: str | None = None,
        project: str | None = None,
        timelines: list[str] | None = None,
        clips: list[dict[str, Any]] | None = None,
        camera: dict[str, Any] | str | None = None,
        only: list[int] | None = None,
        output: str | None = None,
        output_dir: str | None = None,
        overwrite: bool = False,
        precise: bool = False,
        output_format: str | None = None,
        manifest: bool = False,
        width: int | None = None,
        height: int | None = None,
        preset: str | None = None,
        fit: str | None = None,
        captions: str | None = None,
        caption_range: dict[str, float] | None = None,
        caption_font_size: float | None = None,
        caption_highlight_color: str | None = None,
        caption_position: str | None = None,
        caption_tracks: list[int] | None = None,
    ) -> dict[str, Any]:
        """One export operation with four modes; it returns at once and the files are written in the background
        on the render queue (a few at a time). mode `segments`: each included segment of `video` as its own file in
        '<video name>_split/' (`only` = segment numbers instead, overriding the included flags; `manifest` also writes manifest.json; a stream copy unless you pass a preset, size, fit or
        captions, or the recording's timeline has a canvas, then each is rendered at the canvas's preset; preset 'original'
        keeps the stream copy and, for mode `timeline`, skips the canvas). mode `timeline`: the whole timeline as one `<name>.mp4`, named after the
        timeline `project` (or `video`'s own timeline). mode `highlights`: each timeline in `timelines` (the highlights
        the user accepted; suggestions nobody accepted are never exported) as a vertical short (default preset
        vertical-1080, fit crop, 'shorts' captions when there is a transcript). mode `clips`: each `{start, end, title}` in
        `clips` (the `clips` of find_clips work as returned) as a vertical short of `video`, in '<video name>_shorts/'
        (or `output_dir`), same defaults as highlights, no timeline stored; a file is named after its title (else the
        first words of `text` / `excerpt`, else clip-N), safe for a filename and unique within the call. For a screen recording
        with a camera tile, mode `clips` stacks the screen above the camera (the stack_layout layout, fit letterbox): the tile
        is found like find_overlay_region does, or give `camera` as its region {x, y, w, h} (fractions of the frame) or a
        hint {corner, width} (its width as a share of the frame), or the text "none" to skip the detection and centre crop without a warning. With no camera the shorts are a centre crop and the result
        has `warnings` [{code: export.camera_not_found, message, fix}]: a centre crop of a screen recording can be unreadable,
        so look at a frame and pass `camera`. The result also has `layout` (stacked | crop) and `camera`. Render options are those of
        render_timeline; `output` names the timeline file, `output_dir` a folder in the root. Returns the same
        batch as queue_renders ({mode, batch_id, concurrency, total, counts, finished, jobs: [{index, job_id, output,
        state, progress, error {code, message, fix}, result}]}); a file that cannot be written is already `failed`
        and does not stop the others. Poll with render_queue_status, stop with cancel_renders."""
        video_id = resolve(video) if video is not None else None
        options = export_modes.RenderOptions(
            width=width,
            height=height,
            preset=preset,
            fit=fit,
            captions=captions,
            caption_range=caption_range,
            caption_font_size=caption_font_size,
            caption_highlight_color=caption_highlight_color,
            caption_position=caption_position,
            caption_tracks=caption_tracks,
        )
        return await run(
            lambda: export_modes.submit_export(
                jobs,
                store,
                media,
                mode,
                video=video_id,
                project_name=project,
                timelines=timelines,
                clips=clips,
                camera=camera,
                only=only,
                output=output,
                output_dir=output_dir,
                overwrite=overwrite,
                precise=precise,
                output_format=output_format,
                manifest=manifest,
                options=options,
                principal=principal(),
            )
        )

    @server.tool(annotations=_READ_ONLY)
    async def render_queue_status(batch_id: str | None = None) -> dict[str, Any]:
        """The state of queued renders: one batch (`batch_id`, from queue_renders) or, without it, every render this
        server remembers. Same shape as queue_renders: per job state (queued, running, done, failed, cancelled),
        progress 0..1, error {code, message} when failed and, when done, result (name, output, duration, preset,
        fit, width, height, fps, captions). `finished` is true once nothing is queued or running."""
        if batch_id is None:
            return await run(lambda: render_queue.queue_status(jobs, viewer()))
        return await run(lambda: render_queue.batch_status(jobs, batch_id, viewer()))

    @server.tool(annotations=_REPLACES_PROJECT)
    async def cancel_renders(batch_id: str | None = None, job_id: str | None = None) -> dict[str, Any]:
        """Cancel the unfinished renders of a batch (`batch_id`) or one render (`job_id`); give exactly one. Queued
        renders never start; running ones have ffmpeg terminated and their partial output file deleted. Finished
        renders are left alone, and the others are not affected. Returns the batch's status as render_queue_status."""
        return await run(lambda: render_queue.cancel_renders(jobs, batch_id=batch_id, job_id=job_id, viewer=viewer()))

    @server.tool(annotations=_READ_ONLY)
    async def get_queue_depth() -> dict[str, Any]:
        """How many jobs are queued and running, per job kind (transcription, analysis, scene_analysis, ocr, split,
        waveform, render, proxy, preview_range) and in all, with `oldest_queued_age_seconds` and the `queue_limit` above
        which new jobs are refused (503 queue.full). Counts only, for the whole service: use it to see how long a
        transcription is likely to wait. Same JSON as `GET /api/v1/queue` and `split-video queue-depth`."""
        return await run(depth or (lambda: queue_depth.report(jobs)))

    @server.tool(annotations=_READ_ONLY)
    async def get_usage(days: int = 30, key_id: str | None = None) -> dict[str, Any]:
        """What your API keys have used over the last `days` (1 to 366, default 30) UTC days, per key and in total:
        `requests`, `bytes_uploaded` (resumable uploads, counted when completed) and `render_minutes` (the output
        duration of finished renders, credited to the key that queued them). `key_id` limits it to one key (ids are in
        the keys list in the browser). `storage` is your stored bytes against your storage quota. Same JSON as
        `GET /api/v1/usage` and `split-video keys usage`. Hosted only."""
        if usage is None:
            raise IdentityError("usage is only counted on a hosted server", "auth.not_configured")
        return await run(usage, days, key_id)

    @server.tool(annotations=_READ_ONLY)
    async def get_download_url(
        job_id: str | None = None,
        media_id: str | None = None,
        filename: str | None = None,
        expires_in: int = downloads.DEFAULT_SECONDS,
    ) -> dict[str, Any]:
        """A short-lived presigned URL to download a finished file (a render or export) straight from the object store
        (hosted workspaces only): `GET /api/v1/downloads`. Give the `job_id` of the finished render (from queue_renders /
        render_queue_status / split_by_silence) or a `media_id` (a render's `output`). Fetch `url` yourself with an
        ordinary HTTP GET (`headers` if any, Range is supported); the bytes never pass through a tool call. `filename`
        is the name to save as, `expires_in` seconds (default 900, at most 3600) how long the URL works: ask again
        when it has expired. A job that is not done is download.not_ready (wait for it with get_job `wait_seconds`)."""

        def build() -> dict[str, Any]:
            if (media_id is None) == (job_id is None):
                raise ValueError("give exactly one of media_id and job_id")
            target = media_id if job_id is None else downloads.media_id_of_job(media, jobs.status(job_id))
            return downloads.link(media, target, filename, expires_in)

        return await run(build)

    @server.tool(annotations=_EDITS_PROJECT)
    async def report_content(
        reason: str, sha256: str | None = None, media_id: str | None = None, details: str = ""
    ) -> dict[str, Any]:
        """Report content to the operator as copyright infringement, illegal or abusive (hosted only). `reason` is
        `copyright`, `illegal`, `abuse` or `other`. Name the content by `sha256` (best) or by a `media_id` in your
        library (its hash is looked up), and say in `details` (at most 2000 characters) what is wrong. At most a few a
        minute (429 `rate.limited`). Returns the report with its `id` and `status`. Same JSON as
        `POST /api/v1/reports`."""
        if reports is None:
            raise IdentityError("reports exist only on a hosted server", "auth.not_configured")
        who = viewer()
        return await run(
            lambda: reports.create(who.id, media, reason=reason, details=details, sha256=sha256, media_id=media_id)
        )

    # --- resumable upload to an object store (hosted workspaces; resumable_upload.py) ---------------------------

    @server.tool(annotations=_EDITS_PROJECT)
    async def start_upload(name: str, size: int, sha256: str, folder: str = "") -> dict[str, Any]:
        """Start a resumable upload of a file you hold, straight to the object store (hosted workspaces only; on
        local files use the folder and `scan_library`). `name` is the file name with a media extension, `size` its
        bytes (at most 10 GB), `sha256` the hex SHA-256 of the whole file, `folder` where to put it. If the same
        file was stored before it answers `status` "complete" with `deduplicated` true and sends nothing. Otherwise
        call get_upload_part_urls and PUT each part's bytes to its URL yourself (an HTTP PUT with the `headers`
        given, never through a tool), then complete_upload. The file is checked on completion against 6 hours,
        4096 px wide and high and 60 fps (`limits`), a list of accepted formats and codecs, and a content scan; a
        playlist or script is refused (`upload.unsafe_input`)."""
        return await run(resumable_upload.start, media, name, size, sha256, folder)

    @server.tool(annotations=_READ_ONLY)
    async def get_upload(upload_id: str) -> dict[str, Any]:
        """An upload's state and `parts_uploaded` (the parts the store holds). After a failure, request URLs for the
        parts not listed and send those: nothing already stored is sent twice."""
        return await run(resumable_upload.status, media, upload_id)

    @server.tool(annotations=_EDITS_PROJECT)
    async def get_upload_part_urls(upload_id: str, part_numbers: list[int]) -> dict[str, Any]:
        """Presigned PUT requests (`url`, `headers`, exact `size`, `expires_in` seconds) for the parts asked for,
        numbered 1 to `part_count`. A part is `part_size` bytes except the last. Re-sending a part replaces it."""
        return await run(resumable_upload.part_urls, media, upload_id, part_numbers)

    @server.tool(annotations=_EDITS_PROJECT)
    async def complete_upload(upload_id: str) -> dict[str, Any]:
        """Join the parts and accept the file: every part stored, the whole file's SHA-256 equal to the one given
        at the start, readable media within the limits; otherwise it is deleted and a coded error says why.
        Calling it again returns the same answer. The result's `media_id` is the file in the workspace: register it
        with `scan_library` (or the HTTP route `POST /assets/register`)."""
        return await run(resumable_upload.complete, media, upload_id)

    @server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False))
    async def abort_upload(upload_id: str) -> dict[str, Any]:
        """Drop an unfinished upload and the parts stored for it. A finished upload is not undone."""
        return await run(resumable_upload.abort, media, upload_id)

    @server.tool(annotations=_READ_ONLY)
    async def list_export_presets() -> dict[str, Any]:
        """The export presets render_timeline takes by name (`preset`), each with label, description, width,
        height, fps, codecs, quality (crf), audio settings and container, plus the valid `fits`."""
        return presets.listing()

    @server.tool(annotations=_READ_ONLY)
    async def list_caption_styles() -> dict[str, Any]:
        """The caption styles render_timeline takes by name (`captions`), each with font size (a fraction of the
        frame height), colours, outline, position, rows and characters per row and whether it is upper-case,
        plus the valid `positions` for the override."""
        return captions_module.listing()

    return server
