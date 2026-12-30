"""Only the local stores know where project files, media and caches live."""

import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src" / "split_video"

# The engine, the adapters and the editor routes: everything that must go through ProjectStore.
GUARDED = [
    "agent_guide/__init__.py",
    "project.py",
    "media_import.py",
    "split_model.py",
    "timeline_service.py",
    "history.py",
    "timeline.py",
    "timeline_ops.py",
    "project_cli.py",
    "compose_cli.py",
    "library_cli.py",
    "transcribe_cli.py",
    "scenes_cli.py",
    "ocr_cli.py",
    "describe_cli.py",
    "search_cli.py",
    "time_index_cli.py",
    "media_report_cli.py",
    "highlights_cli.py",
    "dead_stretches_cli.py",
    "sections_cli.py",
    "clips_cli.py",
    "condensed_plan_cli.py",
    "highlights_video_cli.py",
    "highlight_review_cli.py",
    "publish_metadata_cli.py",
    "not_speaker_cli.py",
    "camera_link_cli.py",
    "camera_link.py",
    "linked_tracks.py",
    "clip_links.py",
    "editor/camera_link.py",
    "secret_scan_cli.py",
    "frames_cli.py",
    "reframe.py",
    "reframe_cli.py",
    "contact_sheet_cli.py",
    "thumbnails_cli.py",
    "plan_cli.py",
    "ops_cli.py",
    "cleanup_cli.py",
    "edit_plan.py",
    "edit_ops.py",
    "presets.py",
    "captions.py",
    "export_modes.py",
    "render_queue.py",
    "presets_cli.py",
    "captions_cli.py",
    "mcp_server.py",
    "mcp_hosted.py",
    "editor/app.py",
    "editor/compose.py",
    "editor/library.py",
    "editor/uploads.py",
    "editor/splits.py",
    "editor/video_timeline.py",
    "editor/proxies.py",
    "editor/transcripts.py",
    "editor/cleanup.py",
    "editor/scenes.py",
    "editor/ocr.py",
    "editor/describe.py",
    "editor/search.py",
    "editor/time_index.py",
    "editor/media_report.py",
    "editor/highlights.py",
    "editor/dead_stretches.py",
    "editor/sections.py",
    "editor/publish_metadata.py",
    "editor/not_speaker.py",
    "editor/secrets.py",
    "editor/clips.py",
    "editor/condensed_plan.py",
    "editor/highlights_video.py",
    "editor/frames.py",
    "editor/reframe.py",
    "editor/preview.py",
    "editor/preview_range.py",
    "editor/thumbnails.py",
    "editor/waveform.py",
    "editor/contact_sheet.py",
    "editor/plan.py",
    "editor/presets.py",
    "editor/caption_styles.py",
    "error_catalogue.py",
    "cli_errors.py",
    "editor/errors.py",
    "preview_range.py",
    "thumbnails.py",
    "hosted_db_cli.py",
    "worker_cli.py",
    "download_cli.py",
    "editor/downloads.py",
    "editor/usage.py",
    "keys_cli.py",
    "admin_cli.py",
    "account_cli.py",
    "editor/account_routes.py",
    "lifecycle.py",
    "postgres_lifecycle.py",
    "report_cli.py",
    "trash_cli.py",
    "editor/trash_routes.py",
    "editor/report_routes.py",
    "quota.py",
    "blocklist.py",
    "upload_guard.py",
    "editor/admin_routes.py",
    "limits.py",
    "usage.py",
    "postgres_limits.py",
    "queue_depth.py",
    "editor/queue_depth.py",
    "transcription_worker.py",
    "observability.py",
    "remote_client.py",  # the remote CLI is an HTTP client: it names no project file or store path
    "remote_cli.py",
    "upload_cli.py",  # reads the caller's own file (not workspace media), so it is not in ADAPTERS
]
FORBIDDEN = re.compile(
    r"_project_path|project_path|FILE_SUFFIX|\.split-video-project\.json|\.split-video-timeline\.json"
)


@pytest.mark.parametrize("module", GUARDED)
def test_module_does_not_build_project_paths(module):
    # Prose in docstrings and comments may name the files; code may not.
    assert not FORBIDDEN.findall(_code(module)), f"{module} builds a project path itself"


# The engine proper: no pathlib at all. Every media location is an opaque id handled by the MediaStore.
ENGINE = [
    "agent_guide/__init__.py",
    "project.py",
    "project_documents.py",
    "resumable_upload.py",
    "upload_validation.py",
    "trash.py",
    "content_scanner.py",
    "quarantine.py",
    "reports.py",
    "service_areas.py",
    "postgres_safety.py",
    "downloads.py",
    "split_model.py",
    "timeline_service.py",
    "history.py",
    "timeline.py",
    "timeline_ops.py",
    "chapters.py",
    "markers.py",
    "redact_secrets.py",
    "redactions.py",
    "assets.py",
    "media_import.py",
    "library.py",
    "proxy.py",
    "transcribe.py",
    "transcript_search.py",
    "transcript_cut.py",
    "silence_cut.py",
    "speech_cleanup.py",
    "transcript_digest.py",
    "scenes.py",
    "ocr.py",
    "describe.py",
    "search.py",
    "time_index.py",
    "media_report.py",
    "highlights.py",
    "dead_stretches.py",
    "sections.py",
    "clips.py",
    "condensed_plan.py",
    "highlights_video.py",
    "highlight_review.py",
    "publish_metadata.py",
    "not_speaker.py",
    "camera_link.py",
    "linked_tracks.py",
    "clip_links.py",
    "secret_scan.py",
    "edit_plan.py",
    "edit_ops.py",
    "frames.py",
    "reframe.py",
    "preview.py",
    "preview_range.py",
    "container_chapters.py",
    "chapter_cards.py",
    "thumbnails.py",
    "contact_sheet.py",
    "render.py",
    "presets.py",
    "captions.py",
    "export_modes.py",
    "render_queue.py",
    "editor/cache.py",
    "jobs.py",
    "job_work.py",
    "job_specs.py",
    "job_worker.py",
    "queue_depth.py",
    "transcription_worker.py",
    "postgres_jobs.py",
    "identity.py",
    "accounts.py",
    "identity_service.py",
    "oidc.py",
    "postgres_identity.py",
    "postgres_invites.py",
    "invites.py",
    "postgres_shares.py",
    "shares.py",
    "audit.py",
    "admin.py",
    "quota.py",
    "blocklist.py",
    "upload_guard.py",
    "admission.py",
    "postgres_lifecycle.py",
    "store_provider.py",
    "editor/compose.py",
    "error_catalogue.py",
]
# Adapters may take a `Path` root at their entry point (and app.py serves the built app dir) but
# must not do filesystem work or root-relative arithmetic on media themselves.
ADAPTERS = [
    "observability.py",
    "mcp_server.py",
    "mcp_hosted.py",
    "cli_errors.py",
    "editor/errors.py",
    "editor/app.py",
    "editor/auth_routes.py",
    "editor/share_routes.py",
    "editor/identity_auth.py",
    "editor/media_response.py",
    "editor/library.py",
    "editor/uploads.py",
    "editor/splits.py",
    "editor/video_timeline.py",
    "editor/proxies.py",
    "editor/transcripts.py",
    "editor/cleanup.py",
    "editor/scenes.py",
    "editor/ocr.py",
    "editor/describe.py",
    "editor/search.py",
    "editor/time_index.py",
    "editor/media_report.py",
    "editor/highlights.py",
    "editor/dead_stretches.py",
    "editor/sections.py",
    "editor/clips.py",
    "editor/condensed_plan.py",
    "editor/highlights_video.py",
    "editor/frames.py",
    "editor/reframe.py",
    "editor/preview.py",
    "editor/preview_range.py",
    "editor/thumbnails.py",
    "editor/waveform.py",
    "editor/contact_sheet.py",
    "editor/plan.py",
    "editor/presets.py",
    "editor/caption_styles.py",
    "editor/ops.py",
    "editor/camera_link.py",
    "camera_link_cli.py",
    "project_cli.py",
    "compose_cli.py",
    "library_cli.py",
    "transcribe_cli.py",
    "scenes_cli.py",
    "ocr_cli.py",
    "describe_cli.py",
    "time_index_cli.py",
    "media_report_cli.py",
    "highlights_cli.py",
    "dead_stretches_cli.py",
    "sections_cli.py",
    "clips_cli.py",
    "condensed_plan_cli.py",
    "highlights_video_cli.py",
    "highlight_review_cli.py",
    "frames_cli.py",
    "reframe_cli.py",
    "contact_sheet_cli.py",
    "thumbnails_cli.py",
    "plan_cli.py",
    "presets_cli.py",
    "captions_cli.py",
    "ops_cli.py",
    "cleanup_cli.py",
    "hosted_db_cli.py",
    "worker_cli.py",
    "download_cli.py",
    "editor/downloads.py",
    "editor/usage.py",
    "editor/queue_depth.py",
    "keys_cli.py",
    "hosted_app.py",
    "hosted_cli.py",
]
MEDIA_FORBIDDEN = re.compile(
    r"\.split-video-cache|CACHE_DIR_NAME|cache_store|resolve_within_root|resolve_source|relative_source"
    r"|\.relative_to\(|\.with_name\(|\.glob\(|\.rglob\(|\.stat\(\)"
    r"|FileResponse|PathEscapesRootError|editor\.browse|\broot\s*/"
)
# Adapters resolve their entry-point root once to build the local stores; the engine never resolves paths.
ENGINE_FORBIDDEN = re.compile(r"\.resolve\(\)|\.iterdir\(|\.is_file\(\)|\.is_dir\(\)|\.exists\(\)|\.mkdir\(|\.unlink\(")
PATHLIB_IMPORT = re.compile(r"^\s*(from pathlib import|import pathlib)", re.MULTILINE)


def _code(module: str) -> str:
    code = []
    in_doc = False
    for line in (SRC / module).read_text().splitlines():
        stripped = line.strip()
        if stripped.count('"""') == 1:
            in_doc = not in_doc
            continue
        if in_doc or stripped.startswith(("#", '"""')):
            continue
        code.append(line)
    return "\n".join(code)


@pytest.mark.parametrize("module", ENGINE + ADAPTERS)
def test_module_builds_no_media_paths_or_cache_locations(module):
    assert not MEDIA_FORBIDDEN.findall(_code(module)), f"{module} does its own media path handling"


@pytest.mark.parametrize("module", ENGINE)
def test_engine_modules_do_not_resolve_paths(module):
    assert not ENGINE_FORBIDDEN.search(_code(module)), f"{module} resolves a path"


@pytest.mark.parametrize("module", ENGINE)
def test_engine_modules_import_no_pathlib(module):
    assert not PATHLIB_IMPORT.search(_code(module)), f"{module} imports pathlib"


def test_identity_has_no_framework_imports():
    # Principal is engine-level; the FastAPI wiring (authenticators, middleware) lives under editor/.
    for module in ("identity.py", "store_provider.py"):
        assert not re.search(r"^\s*(from|import) (fastapi|starlette|uvicorn)", _code(module), re.MULTILINE), module


def test_the_browse_and_cache_helpers_are_gone():
    assert not (SRC / "editor" / "browse.py").exists()
    assert not (SRC / "editor" / "cache_store.py").exists()


def test_the_local_media_store_is_the_one_place_with_the_cache_dir_and_containment_checks():
    text = (SRC / "local_media_store.py").read_text()
    assert ".split-video-cache" in text and "is outside" not in text and "MediaOutsideRootError" in text
    others = [p for p in SRC.rglob("*.py") if p.name != "local_media_store.py"]
    assert not [p.name for p in others if ".split-video-cache" in _code(str(p.relative_to(SRC)))]


def test_the_local_media_store_is_the_one_place_with_the_models_dir_name():
    assert ".split-video-models" in (SRC / "local_media_store.py").read_text()
    others = [p for p in SRC.rglob("*.py") if p.name != "local_media_store.py"]
    assert not [p.name for p in others if ".split-video-models" in _code(str(p.relative_to(SRC)))]


def test_the_transcribe_engine_imports_faster_whisper_only_lazily():
    # The optional extra: a top-level import would break every other command when it is not installed.
    assert not re.search(r"^(from|import) faster_whisper", (SRC / "transcribe.py").read_text(), re.MULTILINE)


def test_the_local_store_is_the_one_place_with_the_file_names():
    text = (SRC / "local_store.py").read_text()
    assert ".split-video-project.json" in text and ".split-video-timeline.json" in text


def test_the_local_media_store_is_the_one_place_with_the_asset_table_file_name():
    assert ".split-video-assets.json" in (SRC / "local_media_store.py").read_text()
    others = [p for p in SRC.rglob("*.py") if p.name != "local_media_store.py"]
    assert not [p.name for p in others if ".split-video-assets.json" in _code(str(p.relative_to(SRC)))]


def test_the_local_store_is_the_one_place_with_the_project_lock_file():
    # Lock files sit next to the project files, so only the store that names those files knows them.
    text = (SRC / "local_store.py").read_text()
    assert 'LOCK_SUFFIX = ".lock"' in text and "fcntl.flock" in text
    others = [p for p in SRC.rglob("*.py") if p.name not in ("local_store.py",)]
    leaks = [
        p.name
        for p in others
        if re.search(r"fcntl|flock|LOCK_SUFFIX|\.lock[\"']", _code(str(p.relative_to(SRC))))
        and p.name != "local_media_store.py"
    ]
    assert not leaks, f"{leaks} handle project lock files"


def test_the_revision_bump_has_one_announcement_point():
    # SPL-37 hooks `store.announce_revision`; both stores must go through it and nothing else may fire it.
    callers = [p.name for p in SRC.rglob("*.py") if "announce_revision(" in _code(str(p.relative_to(SRC)))]
    assert sorted(callers) == ["local_store.py", "postgres_store.py", "store.py"]
