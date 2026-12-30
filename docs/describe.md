# Frame descriptions (`describe`, optional)

An agent that wants to know what was on screen at 00:41:10 should not have to look at pixels. `describe` samples frames
and has a small local vision-language model write one plain-language caption per frame; the captions are stored with
the asset with their time. It complements [on-screen text](analysis.md#on-screen-text-ocr-optional): OCR reads the
words, this says what the picture is ("a terminal with a failing test", "a title slide"). Not in scope: video-native
(temporal) models, object tracking.

## Install

```bash
pip install 'split-video[describe]'      # transformers, torch, pillow (a source checkout: uv sync --extra describe)
```

Without the extra, `describe` exits with code 4 and prints this hint, the HTTP route answers 501 and the MCP tool is a
tool error (catalogue code `extra.describe_missing`, see [errors](errors.md)). It is not in the default Docker image.

The model's weights are never downloaded unless `SPLIT_VIDEO_DESCRIBE_ALLOW_DOWNLOAD=1` is set where the job runs.
Otherwise the job fails with `describe.model_missing` (details: the model id), the same rule as transcription. Weights
are looked for in the Hugging Face cache, or in `SPLIT_VIDEO_WORKER_MODEL_DIR` when that is set.

## Use

```bash
split-video describe stream.mp4 [--interval 30] [--max-frames 300] [--model ID] [--force] [--json]
split-video describe-text stream.mp4 [--start 600 --end 900] [--limit 50] [--json]
```

`stream.mp4` is a path under `--root` or an asset id. Run `scenes` first to also describe a frame after every scene
change; otherwise only the regular frames are described (`scenes_used` in the result says which). Frames are cut from
the proxy when there is one. Descriptions made with the same model, interval, cap and scene availability are reused
(`made: false`) unless `--force`.

| Surface | Run | Read |
| --- | --- | --- |
| HTTP | `POST /api/v1/assets/{id}/describe` (a `describe` job, progress by frame, cancel) | `GET /api/v1/assets/{id}/describe` |
| CLI | `describe` | `describe-text` |
| MCP | `describe_asset` | `get_descriptions` |
| Remote CLI | `split-video --server URL describe TARGET [--wait]` | |

Reading is paged by time: a page holds at most 100 items (50 by default) and `next_start` is the `start` for the next
page (null on the last), so one MCP result stays under the 64 KB cap. All surfaces return the same JSON.

## Stored format

Next to the video (local mode; through the media store when hosted), as the cache entry `describe`, keyed by the
file's size and mtime so it goes stale when the file changes. Version 1:

```json
{"version": 1, "asset": "a_...", "model": "HuggingFaceTB/SmolVLM-256M-Instruct", "duration": 5400.0,
 "interval": 30.0, "max_frames": 300, "scenes_used": true, "capped": false, "frames_before_cap": 212,
 "descriptions": [{"time": 12.0, "text": "A code editor with a Python file open.", "source_scene": false}]}
```

A caption is at most 500 characters. A failed or cancelled run stores nothing and leaves an earlier document alone.

## Bound on a 90 minute proxy

The number of frames is capped by `--max-frames` (default 300, at most 2000) whatever the recording: at the default
interval 5400 s gives 181 regular frames, scene changes add more, and past the cap the regular frames are thinned
first, then the scene frames (`capped` and `frames_before_cap` say so). Frames are captioned one at a time.

- **Memory**: the model plus one 512 px frame, nothing that grows with the recording. The model is about 256 M
  parameters, so roughly 1 GB in float32 (arithmetic from the parameter count, not a measurement).
- **Stored size**: at most `max_frames` x (500 + about 60) bytes: 0.17 MB at the default, 1.1 MB at the largest cap.
- **Time**: `max_frames` x the seconds one caption takes on your machine, plus about 0.2 s per frame to cut it. At the
  default that is 300 captions; at an assumed 2 to 5 s each on a CPU that is 10 to 25 minutes. The speed is an
  assumption to be checked on real hardware, not a measurement made for this page. Worker jobs time out after 2 hours.

## Model choice (a proposal)

The model is behind a small `Captioner` protocol (`name` and `caption(frame_path) -> str`, in
`src/split_video/describe.py`), so changing it is one class, or only `--model` / `model` / `SPLIT_VIDEO_DESCRIBE_MODEL`
for another Hugging Face image-text-to-text repo. **This pick is a proposal awaiting a human decision (SPL-97).**

| Model | Licence | Size | Why / why not |
| --- | --- | --- | --- |
| `HuggingFaceTB/SmolVLM-256M-Instruct` (proposed) | Apache-2.0 | 256 M parameters, about 0.5 GB in bf16 | Smallest usable, loads with plain transformers (no remote code), fast on CPU; captions are short and generic |
| `vikhyatk/moondream2` | Apache-2.0 | about 1.9 B | Better captions; about 7x the memory and time, and loads custom code from the repo |
| `microsoft/Florence-2-base` | MIT | 0.23 B | Small and fast, good captions; needs `trust_remote_code` |

Sizes are from the model cards, not measured here. The remote CLI form queues the job on a worker, which needs the extra
and the weights; on a hosted server the job runs on the `analysis` pool ([workers](hosted/workers.md)) and counts
against the queue cap of the analysis kinds.
