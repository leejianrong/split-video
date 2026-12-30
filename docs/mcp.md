# MCP server (for AI agents)



`split-video mcp` runs a [Model Context Protocol](https://modelcontextprotocol.io)
server over stdio, so an agent can do everything the project commands above
do — propose splits, review and adjust them, label segments, optionally
classify the audio, and export — without a browser or a running editor. It
reads and writes the same project file, so a human can open the result in
the visual editor afterward. Tools: `list_videos`, `list_segments`,
`propose_splits`, `split_by_silence` (a job), `get_job`, `cancel_job`, `add_asset_to_video`, `add_split`, `move_split`, `remove_split`, `label_segment`,
`analyze_audio`, `export_project`. The `compose` commands above have matching tools:
`list_timelines`, `scan_library`, `list_assets`, `prepare_asset`, `transcribe_asset`, `get_transcript`, `transcript_range`, `transcript_search`, `find_cleanup_candidates`, `apply_cleanup` (see [cleanup](cleanup.md)), `analyze_scenes`, `get_scenes`, `get_frame`, `get_contact_sheet`, `get_not_speaker_spans`, `set_not_speaker_spans` (see [not-speaker](not-speaker.md)), `get_camera_links`, `estimate_camera_offset`, `link_camera`, `set_camera_offset`, `unlink_camera` (see [camera-link](camera-link.md)), `suggest_thumbnails`, `create_timeline`, `show_timeline`, `add_clip_to_timeline`
`list_timelines`, `scan_library`, `list_assets`, `prepare_asset`, `transcribe_asset`, `get_transcript`, `transcript_range`, `transcript_search`, `transcript_digest`, `analyze_scenes`, `get_scenes`, `get_frame`, `find_overlay_region`, `get_contact_sheet`, `get_not_speaker_spans`, `set_not_speaker_spans` (see [not-speaker](not-speaker.md)), `get_camera_links`, `estimate_camera_offset`, `link_camera`, `set_camera_offset`, `unlink_camera` (see [camera-link](camera-link.md)), `suggest_thumbnails`, `create_timeline`, `show_timeline`, `add_clip_to_timeline`
(a path or an asset id),
`trim_timeline_clip`, `move_timeline_clip`, `remove_timeline_clip`,
`set_timeline_transition`, `add_timeline_track`, `remove_timeline_track`,
`move_timeline_track`, `place_timeline_clip`, `set_timeline_clip`,
`add_timeline_text`, `set_timeline_text`, `undo`, `redo` (see [revisions](revisions.md#undo-and-redo)), `preview_frame` (the edited result at one time, as an image; see [compose.md](compose.md)), `preview_range` (up to 30 s of the edited result as a low-resolution mp4 cached by revision; returns a reference, never the video), `render_timeline` (with `preset`, `fit` and `captions`), `list_export_presets`, `list_caption_styles`. On a hosted (object-store) workspace an agent uploads a file with `start_upload`, `get_upload_part_urls` (it PUTs each part to its URL itself), `get_upload` (what is stored, to resume), `complete_upload` and `abort_upload`: the same JSON as `/api/v1/uploads` ([API](api.md)); the bytes never pass through a tool call.

**Behaviour change (SPL-130):** every tool that returns a timeline (`show_timeline`, `add_asset_to_video`, the `*_timeline_*` tools, `undo`, `redo`) now returns the HTTP API's `ProjectOut`: clips name their source range `in_point` / `out_point` instead of `in` / `out`, and carry `label`, `label_color`, `included`; tracks carry `locked`, `hidden`, `muted`. Agents and scripts reading `in` / `out` must change. Edit-ops and plan documents you send still take `in` / `out`.

New to driving it? The [agent guide](../src/split_video/agent_guide/SKILL.md) is the order of calls that works (import,
report, transcribe, pick moments, plan, render), with limits, costs and error recovery. The server serves it as the
resource `guide://agent` and the prompts `highlights_workflow`, `vertical_short` and `recover_from_error`;
`split-video agent-guide` prints it. For a stream, the order of calls from a long recording to a 15 minute cut and shorts is in [agent-workflow.md](agent-workflow.md). The whole workflow is tested end to end by a scripted MCP client on a long
synthetic recording ([docs/e2e-agent-test.md](e2e-agent-test.md)).

Tools only touch files under `--root` (default: the current directory):

```bash
claude mcp add split-video -- split-video mcp --root ~/recordings
```

or with Docker (the `-i` keeps stdin open for the stdio transport):

```bash
claude mcp add split-video -- docker run -i --rm -v ~/recordings:/data \
  ghcr.io/leejianrong/split-video mcp --root /data
```

### Hosted

A hosted deployment serves the same tools over streamable HTTP at `/mcp`, with a scoped API key instead of a `--root`:

```bash
claude mcp add --transport http split-video https://edit.example.com/mcp \
  --header "Authorization: Bearer $SPLIT_VIDEO_KEY"
```

Each key's tools run on its own account's storage only; a read-only key sees and may call only the read-only tools, and the render tools need the `render` scope. Files are brought in with `start_upload` (presigned part URLs) and finished renders fetched with `get_download_url` (a short-lived presigned URL), so file bytes never pass through a tool call; `get_job` takes `wait_seconds` to wait for a job in one call, and `render_timeline` is replaced by `queue_renders` (renders run on workers). On a hosted server `transcribe_asset`, `analyze_audio`, `analyze_scenes`, `ocr_asset` and `prepare_asset` queue a worker job and return `{job_id, kind, queued}` (follow it with `get_job`), unless the result is already stored; `get_queue_depth` shows what is waiting per kind. `get_usage` reports what each of your keys has used and how much storage you use of your quota. `delete_project` and `delete_asset` move things to a 7-day trash and `list_trash` and `restore_trash_item` undo that (there is no tool to empty it; [trash](hosted/trash.md)). `create_share`, `list_shares` and `revoke_share` make, list and stop share links for a project ([sharing](hosted/sharing.md)). `report_content` files an abuse report for the operator ([safety](hosted/safety.md)). Over the rate limit a request gets HTTP 429 with `Retry-After`. See [hosted/agents](hosted/agents.md) and [hosted/limits](hosted/limits.md).

You can keep the visual editor open while an agent edits the same project:
see [Revisions](revisions.md).

## Splits are a timeline project

`list_segments`, `propose_splits`, `add_split`, `move_split`, `remove_split`,
and `label_segment` keep their arguments and results. The splits are
stored as the main track of the video's timeline project
(`<video>.split-video-timeline.json`), one clip per segment, so the same recording
can also be edited with the timeline tools. A legacy
`<video>.split-video-project.json` is read as the same segments and migrated by the
first edit; it is never modified or deleted. `revision` and `base_revision` are one
number across both. See [the design note](decisions/unified-project-model.md).
