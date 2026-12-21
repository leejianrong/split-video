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
| 4 to 8 | `highlights_video` | all of the above after the topics are chosen, with a dry run and a stop on chapter problems | as above |

## One call for steps 4 to 8

After you have read the sections and chosen the topics, `highlights_video` (CLI `split-video highlights-video`, HTTP
`POST /api/v1/assets/{id}/highlights-video`; the same JSON on all three) runs the rest by composing the tools above:
`condensed_plan` (with the optional `silences` trim, so the length is the one after trimming), `apply_cleanup` for the
`cleanup` candidates you kept, one `add_chapter` per `chapters` entry (`[{source_at, title}]`; a chapter whose moment was
cut slides to the next kept one), the long-form render (`render` options) and, with `clips`, the shorts (stacked screen
over camera when a camera tile is found or given as `camera`, `"none"` for a centre crop).

```bash
split-video highlights-video stream.mp4 --project longform --target-length 15:00 --keep 5:00-10:20 --keep 14:00-18:20 \
  --chapter 5:05=Setup --chapter 14:05=Shipping --intro-title Intro --clips clips.json --no-camera   # dry run
split-video highlights-video ... --apply                                                             # write and render
```

- `dry_run` is true by default and writes nothing. The result has `plan`, `duration` (`planned`, `after_cleanup`,
  `difference`, `status` against the target), `cleanup`, `chapters` (the list, `problems`, `moments`) and `shorts` (layout,
  camera, warnings, the file each clip becomes).
- It stops when the chapters have problems (YouTube's rules: a chapter at 0:00, at least 3, each 10 s or longer):
  `stopped` is `{code: "chapters.invalid", message, fix}`, `applied` is false and nothing is created or rendered, with
  `dry_run` false as well. A dry run reports the same `stopped`, so you see it before applying. The CLI exits 1 when
  `--apply` stopped.
- With `dry_run` false it creates the timeline `project` (`mode` create or replace, as `condensed_plan`), applies cleanup
  and chapters and queues both renders. `render` and `shorts_batch` are the batches to poll with `render_queue_status`
  (the CLI waits for them and prints the finished ones).
- Over or under the target is a warning, as everywhere else. It does not choose anything: the spans, titles and clips are
  yours, so look at the sections first.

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

`highlights_video` has two more tests on the same recording: a dry run that matches over MCP and stops on a chapter list YouTube would ignore, and an applied run whose long-form file and vertical shorts are probed.
