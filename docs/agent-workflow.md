# From a long stream to a long-form video and shorts

How an agent turns one long recording into a cut of about 15 minutes and a batch of vertical shorts with the MCP
tools. The step-by-step version, with a call block for every step, is the worked example "a long-form cut" in the
[agent guide](../src/split_video/agent_guide/SKILL.md) (`split-video agent-guide` prints it, the server serves it as
`guide://agent`). This page is the map and the reasons.

| Step | Tool | What it gives you | Needs |
| --- | --- | --- | --- |
| 1. Prepare | `scan_library`, `media_report` (`prepare`), `transcribe_asset` (`vocabulary`) | the asset id, cheap signals, a transcript | the optional transcription extra |
| 2. Skim | `transcript_digest` | one entry per minute: words, silence, activity, first words, key terms | transcript |
| 3. Waits and topics | `find_dead_stretches`, `find_sections` | the waits to cut and minutes-long sections to choose from | transcript or scenes |
| 4. Condense | `condensed_plan` (`keep`, `target_seconds`, `project` or `video`; `apply`) | the timeline, reported against the target length | an asset |
| 5. Clean up | `find_cleanup_candidates`, `apply_cleanup`, or `cut_words` through `apply_ops` | fillers, repeats and silences out, in one undo step | transcript (silences: a silence scan) |
| 6. Chapters and text | `apply_ops` (`add_chapter`), `export_chapters`, `set_publish_metadata` | a YouTube-valid chapter list, title, description, tags | the timeline |
| 7. Render | `render_timeline` or `queue_renders` | the long-form file | |
| 8. Shorts | `find_clips`, `export_project` (`mode` "clips") | sentence-bounded clips, rendered vertical into `<video>_shorts/` | transcript |

The tools propose and you decide: each result is data to read, not a verdict. Edits are `dry_run` first.

## Pitfalls

- Read each section's `opening` and its words before keeping it, and look at a frame with `get_frame`.
- `title_hint` is a few key terms and is weak on a rambling stream: write titles from the words.
- Give each chosen section a share of the target length; the best section alone would make a one-topic cut.
- Over or under the target is a warning from `condensed_plan`: adjust the spans and ask again.
- Clean up only candidates inside the kept spans; add chapters after the cuts and check `dropped`.
- `find_clips` needs sentences: without punctuation it cuts at pauses and may return nothing (see `notes`).

## How it is tested

`tests/integration/test_long_form_workflow.py` generates a 24 minute recording with ffmpeg (a small picture and a tone
that wobbles like speech, silent in the dead stretch; nothing is committed), stores the signals of a talk with four
marked topics and a dead stretch through the engines' own save paths (`tests/fake_sections.py`), and then runs steps
3 to 8 on the engine in process and again over the MCP surface. It checks that both surfaces plan the same,
that the rendered long-form video is the target length within a tolerance, that the chapter list is valid and that
the shorts are real vertical files. No model runs. Every ffmpeg call has `-nostdin` and a timeout and the render waits
have a deadline. The agent guide's call blocks are validated against the tools' schemas by `tests/unit/test_agent_guide.py`,
so a renamed tool or argument fails there. For the shorter highlights workflow on a synthetic recording over real stdio see
[the end-to-end agent test](e2e-agent-test.md).
