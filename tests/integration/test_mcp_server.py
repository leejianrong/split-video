import shutil

import pytest
from mcp import Client

from split_video.editor.classify import MODEL_PATH
from split_video.mcp_server import create_server

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def root(tmp_path, three_songs_clip):
    """A root directory holding one clip, plus a sibling file outside it."""
    shows = tmp_path / "shows"
    shows.mkdir()
    shutil.move(three_songs_clip, shows / "gig.mp4")
    (tmp_path / "secret.mp4").write_bytes(b"not a real video")
    return shows


async def call(client, tool, /, **arguments):
    result = await client.call_tool(tool, arguments)
    assert not result.is_error, result.content
    return result.structured_content


async def call_error(client, tool, /, **arguments):
    result = await client.call_tool(tool, arguments)
    assert result.is_error
    return result.content[0].text


async def test_exposes_the_documented_tools(root):
    async with Client(create_server(root)) as client:
        names = {t.name for t in (await client.list_tools()).tools}
    assert names == {
        "start_upload",
        "get_download_url",
        "get_queue_depth",
        "get_usage",
        "report_content",
        "create_share",
        "list_shares",
        "revoke_share",
        "delete_project",
        "delete_asset",
        "list_trash",
        "restore_trash_item",
        "get_upload",
        "get_upload_part_urls",
        "complete_upload",
        "abort_upload",
        "list_videos",
        "export_chapters",
        "undo",
        "redo",
        "preview_range",
        "prepare_asset",
        "transcribe_asset",
        "get_transcript",
        "transcript_range",
        "transcript_digest",
        "transcript_search",
        "analyze_scenes",
        "get_scenes",
        "describe_asset",
        "get_descriptions",
        "ocr_asset",
        "get_ocr",
        "ocr_search",
        "visual_search",
        "search_asset",
        "what_is_happening",
        "timeline_index",
        "media_report",
        "suggest_highlights",
        "find_dead_stretches",
        "find_sections",
        "find_clips",
        "condensed_plan",
        "highlights_video",
        "find_cleanup_candidates",
        "apply_cleanup",
        "get_highlight_reviews",
        "get_publish_metadata",
        "set_publish_metadata",
        "get_secret_findings",
        "scan_secrets",
        "review_secrets",
        "redact_secrets_in_project",
        "review_highlight",
        "make_short",
        "get_frame",
        "find_overlay_region",
        "preview_frame",
        "get_contact_sheet",
        "get_camera_links",
        "estimate_camera_offset",
        "link_camera",
        "set_camera_offset",
        "unlink_camera",
        "get_not_speaker_spans",
        "set_not_speaker_spans",
        "suggest_thumbnails",
        "list_segments",
        "propose_splits",
        "split_by_silence",
        "get_job",
        "cancel_job",
        "add_asset_to_video",
        "add_split",
        "move_split",
        "remove_split",
        "label_segment",
        "analyze_audio",
        "list_timelines",
        "list_assets",
        "scan_library",
        "create_timeline",
        "show_timeline",
        "add_clip_to_timeline",
        "trim_timeline_clip",
        "move_timeline_clip",
        "remove_timeline_clip",
        "set_timeline_transition",
        "render_timeline",
        "queue_renders",
        "export_project",
        "render_queue_status",
        "cancel_renders",
        "list_export_presets",
        "list_caption_styles",
        "add_timeline_track",
        "remove_timeline_track",
        "move_timeline_track",
        "place_timeline_clip",
        "set_timeline_clip",
        "set_clip_crop",
        "add_timeline_text",
        "set_timeline_text",
        "apply_ops",
        "apply_plan",
        "get_edit_ops_schema",
        "get_edit_plan_schema",
    }


async def test_list_videos_flags_which_have_saved_splits(root):
    async with Client(create_server(root)) as client:
        before = await call(client, "list_videos")
        assert before["entries"] == [{"path": "gig.mp4", "type": "video", "has_project": False}]
        await call(client, "add_split", video="gig.mp4", at=8)
        after = await call(client, "list_videos")
    assert after["entries"][0]["has_project"] is True


async def test_propose_only_shows_until_applied(root):
    async with Client(create_server(root)) as client:
        proposal = await call(client, "propose_splits", video="gig.mp4", min_song_length=2)
        assert len(proposal["segments"]) == 3 and proposal["applied"] is False
        assert (await call(client, "list_segments", video="gig.mp4"))["saved"] is False

        await call(client, "propose_splits", video="gig.mp4", min_song_length=2, apply=True)
        listed = await call(client, "list_segments", video="gig.mp4")
    assert listed["saved"] is True
    assert len(listed["segments"]) == 3


async def test_edit_tools_round_trip(root):
    async with Client(create_server(root)) as client:
        added = await call(client, "add_split", video="gig.mp4", at=8)
        assert added["split"] == 1

        moved = await call(client, "move_split", video="gig.mp4", split=1, to=10)
        assert moved["applied_to"] == 10

        labeled = await call(
            client, "label_segment", video="gig.mp4", segment=2, label="Encore", color="#ff8800", included=False
        )
        seg = labeled["segments"][1]
        assert (seg["label"], seg["color"], seg["included"]) == ("Encore", "#ff8800", False)

        removed = await call(client, "remove_split", video="gig.mp4", split=1)
    assert len(removed["segments"]) == 1


async def test_errors_come_back_as_readable_tool_errors(root):
    async with Client(create_server(root)) as client:
        assert "single-segment" in await call_error(client, "remove_split", video="gig.mp4", split=1)
        assert "at least one" in await call_error(client, "label_segment", video="gig.mp4", segment=1)
        assert "not found" in await call_error(client, "list_segments", video="nope.mp4")
        assert "#rrggbb" in await call_error(client, "label_segment", video="gig.mp4", segment=1, color="red")


@pytest.mark.parametrize("video", ["../secret.mp4", "/etc/passwd"])
async def test_paths_outside_the_root_are_refused(root, video):
    async with Client(create_server(root)) as client:
        message = await call_error(client, "list_segments", video=video)
        assert "outside" in message or "not found" in message
        # ...and nothing was written next to the file it pointed at.
        await call_error(client, "add_split", video=video, at=1)
    assert not (root.parent / "secret.mp4.split-video-project.json").exists()


async def test_list_videos_refuses_to_climb_out_of_the_root(root):
    async with Client(create_server(root)) as client:
        assert "outside" in await call_error(client, "list_videos", directory="..")


async def test_mcp_edits_are_visible_to_the_cli(root):
    """The MCP server, CLI and editor all share one sidecar file."""
    import json

    from typer.testing import CliRunner

    from split_video.cli import app

    async with Client(create_server(root)) as client:
        await call(client, "add_split", video="gig.mp4", at=8)
        await call(client, "label_segment", video="gig.mp4", segment=1, label="Opener")

    result = CliRunner().invoke(app, ["segments", str(root / "gig.mp4"), "--json"])
    assert result.exit_code == 0
    first = json.loads(result.output)["segments"][0]
    assert (first["label"], first["end"]) == ("Opener", 8)


@pytest.mark.skipif(not MODEL_PATH.exists(), reason="YAMNet model not fetched (make fetch-model)")
async def test_analyze_audio_returns_a_summary(root):
    async with Client(create_server(root)) as client:
        summary = await call(client, "analyze_audio", video="gig.mp4")
    assert summary["analyzed"] is True


async def test_timeline_tools_build_and_render_a_two_clip_project(root):
    (root / "second.mp4").write_bytes((root / "gig.mp4").read_bytes())
    async with Client(create_server(root)) as client:
        await call(client, "create_timeline", name="mix")
        await call(client, "add_clip_to_timeline", name="mix", video="gig.mp4", out_point=6)
        body = await call(client, "add_clip_to_timeline", name="mix", video="second.mp4", out_point=4)
        clips = body["tracks"][0]["clips"]
        assert [c["index"] for c in clips] == [1, 2] and clips[1]["start"] == 6

        body = await call(client, "set_timeline_transition", name="mix", clip=2, transition="crossfade", duration=1)
        assert body["duration"] == 9
        body = await call(client, "trim_timeline_clip", name="mix", clip=1, in_point=1)
        assert body["duration"] == 8
        body = await call(client, "move_timeline_clip", name="mix", clip=2, to_position=1)
        assert body["tracks"][0]["clips"][0]["source"] == "second.mp4"

        assert (await call(client, "list_timelines"))["projects"] == ["mix"]
        rendered = await call(client, "render_timeline", name="mix")
        assert (root / rendered["output"]).is_file()
        assert "even" in await call_error(client, "render_timeline", name="mix", output="v.mp4", width=361, height=640)
        await call(client, "render_timeline", name="mix", output="v.mp4", width=360, height=640)
        from split_video.ffmpeg import probe_media

        assert (probe_media(root / "v.mp4").width, probe_media(root / "v.mp4").height) == (360, 640)
        assert "already exists" in await call_error(client, "render_timeline", name="mix")

        body = await call(client, "remove_timeline_clip", name="mix", clip=1)
        assert len(body["tracks"][0]["clips"]) == 1


async def test_timeline_tools_reject_bad_input(root):
    async with Client(create_server(root)) as client:
        await call(client, "create_timeline", name="mix")
        assert "outside" in await call_error(client, "add_clip_to_timeline", name="mix", video="../secret.mp4")
        assert "no clip 3" in await call_error(client, "remove_timeline_clip", name="mix", clip=3)
        assert "no project" in await call_error(client, "show_timeline", name="nope")


async def test_multi_track_tools_build_an_overlay_project(root):
    (root / "pip.mp4").write_bytes((root / "gig.mp4").read_bytes())
    async with Client(create_server(root)) as client:
        await call(client, "create_timeline", name="mix")
        await call(client, "add_clip_to_timeline", name="mix", video="gig.mp4", out_point=6)
        assert "no overlay video track" in await call_error(client, "add_timeline_text", name="mix", text="Hi")

        body = await call(client, "add_timeline_track", name="mix", kind="video")
        assert [t["index"] for t in body["tracks"]] == [1, 2] and body["tracks"][1]["magnetic"] is False
        body = await call(client, "add_clip_to_timeline", name="mix", video="pip.mp4", track=2, start=1, out_point=3)
        clip = body["tracks"][1]["clips"][0]
        assert (clip["start"], clip["duration"]) == (1, 3)

        body = await call(client, "set_timeline_clip", name="mix", clip=1, track=2, opacity=0.5, scale=0.3, muted=True)
        got = body["tracks"][1]["clips"][0]
        assert (got["opacity"], got["scale"], got["muted"]) == (0.5, 0.3, True)
        assert "at least one" in await call_error(client, "set_timeline_clip", name="mix", clip=1)

        body = await call(client, "set_clip_crop", name="mix", clip=1, track=2, aspect="9:16", center_x=0.2, zoom=1.5)
        crop = body["tracks"][1]["clips"][0][
            "crop"
        ]  # the clip is 320x240: 9:16 is 0.421875 of the width, zoomed by 1.5
        assert crop["h"] == pytest.approx(1 / 1.5, abs=1e-5) and crop["w"] == pytest.approx(0.28125, abs=1e-5)
        body = await call(client, "set_clip_crop", name="mix", clip=1, track=2, x=0.5, y=0, w=0.5, h=1)
        assert body["tracks"][1]["clips"][0]["crop"] == {"x": 0.5, "y": 0.0, "w": 0.5, "h": 1.0}
        assert "crop must have" in await call_error(
            client, "set_clip_crop", name="mix", clip=1, track=2, x=0.9, y=0, w=0.5, h=1
        )
        assert "exactly one" in await call_error(client, "set_clip_crop", name="mix", clip=1, track=2)
        assert "together" in await call_error(client, "set_clip_crop", name="mix", clip=1, track=2, x=0.1)
        body = await call(client, "set_clip_crop", name="mix", clip=1, track=2, clear=True)
        assert body["tracks"][1]["clips"][0]["crop"] is None

        body = await call(client, "place_timeline_clip", name="mix", clip=1, track=2, start=2)
        assert body["tracks"][1]["clips"][0]["start"] == 2
        assert "overlap" in await call_error(
            client, "add_clip_to_timeline", name="mix", video="pip.mp4", track=2, start=3, out_point=2
        )

        body = await call(client, "add_timeline_text", name="mix", text="Title", start=6, duration=2)
        assert body["tracks"][1]["clips"][1]["kind"] == "text"
        body = await call(client, "set_timeline_text", name="mix", clip=2, track=2, text="New", color="#ff0000")
        assert body["tracks"][1]["clips"][1]["text"] == "New"

        rendered = await call(client, "render_timeline", name="mix")
        assert (root / rendered["output"]).is_file()
        body = await call(client, "move_timeline_track", name="mix", track=2, to_position=1)
        assert body["tracks"][0]["magnetic"] is False
        body = await call(client, "remove_timeline_track", name="mix", track=1)
        assert len(body["tracks"]) == 1
