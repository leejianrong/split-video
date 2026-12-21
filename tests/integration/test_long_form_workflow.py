"""The stream-to-long-form workflow of the agent guide, end to end on a GENERATED 24 minute recording (SPL-166).

No real stream and no model: ffmpeg makes a small video with speech-like tones, and the signals of a talk with four
hand-marked topics and a dead stretch are stored through the engines' own save paths (tests/fake_sections.py). Then a
scripted client does what the guide says: sections -> condensed_plan to a target length -> cleanup (fillers) ->
chapters -> find_clips -> batch export, once in-process on the engine and once over the MCP surface, and checks that
both agree, that the rendered long-form video is the target length within a tolerance, that the chapters are valid and
that the shorts are real vertical files.

Every ffmpeg call has a timeout and `-nostdin`; the render waits have a deadline.
"""

import subprocess
import time

import anyio
import fake_sections as fs
import pytest
from mcp import Client

from split_video import (
    assets,
    chapters,
    condensed_plan,
    edit_ops,
    highlights_video,
    sections,
    speech_cleanup,
    timeline_service,
    transcribe,
)
from split_video.clips import find_clips
from split_video.ffmpeg import probe_media
from split_video.jobs import RENDER, InProcessJobQueue
from split_video.local_media_store import LocalMediaStore
from split_video.local_store import LocalProjectStore
from split_video.mcp_server import create_server

TARGET = 150.0
TOLERANCE = 15.0
DEADLINE = 240.0
FILLER_AT = [float(t) for t in range(20, 1400, 25) if not 700 <= t <= 860]


def ffmpeg(args, timeout=240):
    done = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-y", *args], capture_output=True, text=True, timeout=timeout, check=False
    )
    assert done.returncode == 0, done.stderr[-600:]


@pytest.fixture(scope="module")
def recording(tmp_path_factory):
    """One generated 24 minute recording: a small picture and a tone that wobbles like speech (silent in the dead stretch)."""
    path = tmp_path_factory.mktemp("stream_media") / "talk.mp4"
    start, end = fs.BOUNDARIES[1], fs.BOUNDARIES[2]
    tone = f"0.3*sin(2*PI*(180+40*floor(t*3))*t)*(0.5+0.5*sin(2*PI*2.5*t))*not(between(t,{start},{end}))"
    ffmpeg(
        ["-f", "lavfi", "-i", f"testsrc=size=160x120:rate=5:duration={fs.DURATION}",
         "-f", "lavfi", "-i", f"aevalsrc='{tone}':s=16000:d={fs.DURATION}",
         "-c:v", "libx264", "-preset", "ultrafast", "-g", "25", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "32k", "-shortest", str(path)]
    )  # fmt: skip
    return path


def workspace(recording, tmp_path, name):
    root = tmp_path / name
    root.mkdir()
    (root / "talk.mp4").hardlink_to(recording)
    media = LocalMediaStore(root)
    asset = fs.talk(media, "talk.mp4")
    # a few "um"s the transcript would have kept, so cleanup has something to find
    document = transcribe.load(media, asset.id)
    words = [w for s in document["segments"] for w in s["words"]]
    for k, word in enumerate(words):
        if k % 12 == 11:
            word["word"] += "."  # sentences of about 8 s, so find_clips has sentence boundaries
    for at in FILLER_AT:
        next(w for w in words if w["start"] >= at)["word"] = "um"
    transcribe.save(media, assets.get_asset(media, asset.id), document)
    return root, media, LocalProjectStore(root), asset


def choose_spans(found, target, parts=4):
    """What an agent does with the sections: the best `parts` that are not quiet stretches, each cut to an equal share
    of the target from its opening (one long section would otherwise use the whole budget on one topic)."""
    real = [s for s in found["sections"] if s["title_hint"] != "(quiet stretch)"]
    best = sorted(sorted(real, key=lambda s: s["rank"])[:parts], key=lambda s: s["start"])
    take, left = {}, target
    for done, s in enumerate(
        sorted(best, key=lambda s: s["duration"])
    ):  # short ones first, the rest share what is left
        take[s["index"]] = min(s["duration"], left / (len(best) - done))
        left -= take[s["index"]]
    return [{"start": s["start"], "end": round(s["start"] + take[s["index"]], 3)} for s in best]


def engine_plan(media, store, asset):
    """The whole planning half of the workflow in-process on the engine; returns what each step reported."""
    found = sections.find_sections(media, asset.id, target_seconds=60, min_seconds=30)
    keep = choose_spans(found, TARGET)
    dry = condensed_plan.build_condensed_plan(media, store, asset.id, keep, TARGET, "longform")
    assert dry["dry_run"] is True and not store.timeline_exists("longform")
    done = condensed_plan.build_condensed_plan(media, store, asset.id, keep, TARGET, "longform", apply=True)
    return found, keep, dry, done


def test_engine_workflow_in_process(recording, tmp_path):
    root, media, store, asset = workspace(recording, tmp_path, "engine")
    found, keep, dry, done = engine_plan(media, store, asset)
    assert abs(dry["totals"]["output"] - TARGET) <= TOLERANCE and dry["target"]["status"] != "over_target"
    assert done["applied"] and store.timeline_exists("longform")

    # cleanup: the fillers the transcript kept, then the report says what was saved
    candidates = speech_cleanup.find_candidates(media, asset.id)["candidates"]
    on_timeline = [c for c in candidates if any(k["start"] <= c["start"] and c["end"] <= k["end"] for k in keep)]
    kept = [c for c in on_timeline if c["kind"] == "filler" and c["text"] == "um"]
    assert kept
    preview = speech_cleanup.apply_cleanup(media, store, "longform", kept, None, dry_run=True)
    assert preview["cleanup"]["output_seconds_saved"] > 0
    cleaned = speech_cleanup.apply_cleanup(media, store, "longform", kept, None)
    assert cleaned["cleanup"]["duration_after"] < cleaned["cleanup"]["duration_before"]

    # chapters at the starts of the kept sections, as moments of the recording
    ops = [
        {"op": "add_chapter", "id": f"ch{i}", "title": f"Part {i + 1}", "source_at": span["source_start"]}
        for i, span in enumerate(done["spans"][:4])
    ]
    edit_ops.apply_ops(media, store, {"schema_version": 1, "project": "longform", "ops": ops})
    project = timeline_service.load_existing(store, "longform", media)
    listing = chapters.export(project, "Intro")
    assert listing["ok"], (listing, done["spans"], keep)
    assert listing["chapters"][0]["start"] == 0 and len(listing["chapters"]) >= 3

    # the render is the target length within the tolerance
    _, filename, out_id = timeline_service.plan_render(store, media, "longform", "longform.mp4", False)
    timeline_service.run_render(project, media, out_id, preset="draft-720")
    info = probe_media(root / filename)
    assert abs(info.duration - project.duration) < 1.0
    assert abs(info.duration - TARGET) <= TOLERANCE


async def settle(mcp, started, what):
    """Wait for a render batch with a deadline; every job must be done."""
    deadline = time.monotonic() + DEADLINE
    status = started
    while not status["finished"]:
        assert time.monotonic() < deadline, f"{what} did not finish within {DEADLINE} s: {status['counts']}"
        await anyio.sleep(0.5)
        status = (await mcp.call_tool("render_queue_status", {"batch_id": started["batch_id"]})).structured_content
    assert [j["state"] for j in status["jobs"]] == ["done"] * len(status["jobs"]), status["jobs"]
    return status


def test_the_whole_workflow_over_mcp_matches_the_engine_and_renders(recording, tmp_path):
    root, media, store, asset = workspace(recording, tmp_path, "mcp")
    _, twin_media, twin_store, twin_asset = workspace(recording, tmp_path, "engine")
    engine_found, _, engine_dry, _ = engine_plan(twin_media, twin_store, twin_asset)

    async def call(mcp, name, args):
        result = await mcp.call_tool(name, args)
        assert not result.is_error, (name, result.content)
        return result.structured_content

    async def agent():
        async with Client(create_server(root)) as mcp:
            found = await call(mcp, "find_sections", {"asset": asset.id, "target_seconds": 60, "min_seconds": 30})
            assert [(s["start"], s["end"]) for s in found["sections"]] == [
                (s["start"], s["end"]) for s in engine_found["sections"]
            ]
            keep = choose_spans(found, TARGET)
            plan = {"asset": asset.id, "keep": keep, "target_seconds": TARGET, "project": "longform"}
            dry = await call(mcp, "condensed_plan", plan)
            assert dry["totals"] == engine_dry["totals"] and not store.timeline_exists("longform")
            await call(mcp, "condensed_plan", {**plan, "apply": True})

            found_cleanup = await call(mcp, "find_cleanup_candidates", {"asset": asset.id})
            inside = [c for c in found_cleanup["candidates"] if any(k["start"] <= c["start"] <= k["end"] for k in keep)]
            fillers = [c for c in inside if c["kind"] == "filler"]
            args = {"project": "longform", "selection": fillers}
            preview = await call(mcp, "apply_cleanup", {**args, "dry_run": True})
            applied = await call(mcp, "apply_cleanup", args)
            assert applied["cleanup"]["output_seconds_saved"] == preview["cleanup"]["output_seconds_saved"] > 0

            ops = [
                {"op": "add_chapter", "id": f"ch{i}", "title": f"Part {i + 1}", "source_at": k["start"]}
                for i, k in enumerate(keep)
            ]
            await call(mcp, "apply_ops", {"ops": {"schema_version": 1, "project": "longform", "ops": ops}})
            listing = await call(mcp, "export_chapters", {"name": "longform", "intro_title": "Intro"})
            assert listing["ok"], listing["problems"]
            assert len(listing["chapters"]) == len(keep) and listing["chapters"][0]["start"] == 0

            meta = await call(
                mcp, "set_publish_metadata", {"asset": asset.id, "title": "Four topics", "tags": ["demo"]}
            )
            assert meta["metadata"]["title"] == "Four topics"
            await call(mcp, "set_publish_metadata", {"asset": asset.id, "chapters": {"timeline": "longform"}})

            wanted = {"asset": asset.id, "count": 3, "min_seconds": 15, "max_seconds": 40}
            found_clips = await call(mcp, "find_clips", wanted)
            assert found_clips["clips"], found_clips["notes"]
            shorts = found_clips["clips"][:2]
            started = await call(mcp, "export_project", {"mode": "clips", "video": "talk.mp4", "clips": shorts})
            batch = await settle(mcp, started, "the shorts")
            long_form = await call(
                mcp, "render_timeline", {"name": "longform", "output": "longform.mp4", "preset": "draft-720"}
            )
            return listing, shorts, batch, long_form

    listing, shorts, batch, long_form = anyio.run(agent)

    info = probe_media(root / long_form["output"])
    assert abs(info.duration - long_form["duration"]) < 1.0
    assert abs(info.duration - TARGET) <= TOLERANCE
    assert listing["chapters"][-1]["start"] < info.duration - chapters.MIN_YOUTUBE_SECONDS

    assert len(batch["jobs"]) == len(shorts)
    for job, clip in zip(batch["jobs"], shorts, strict=True):
        short = probe_media(root / "talk_shorts" / job["output"])
        assert short.height > short.width
        assert abs(short.duration - (clip["end"] - clip["start"])) < 1.5


def highlights_args(media, asset, found, *, titles=None):
    """What an agent hands `highlights_video` once it has read the sections: spans, fillers, chapters and two shorts."""
    keep = choose_spans(found, TARGET)
    candidates = speech_cleanup.find_candidates(media, asset.id)["candidates"]
    fillers = [
        c
        for c in candidates
        if c["kind"] == "filler" and any(k["start"] <= c["start"] and c["end"] <= k["end"] for k in keep)
    ]
    chapters_in = [{"source_at": k["start"], "title": t} for k, t in zip(keep, titles or "ABCD", strict=False)]
    clips = find_clips(media, asset.id, count=2, min_seconds=15, max_seconds=40)["clips"]
    return {
        "keep": keep, "target_seconds": TARGET, "project": "hv", "cleanup": fillers, "chapters": chapters_in,
        "intro_title": "Intro", "clips": clips[:2], "camera": "none",
    }  # fmt: skip


def test_highlights_video_dry_run_stops_on_bad_chapters_and_matches_across_surfaces(recording, tmp_path):
    root, media, store, asset = workspace(recording, tmp_path, "hv")
    found = sections.find_sections(media, asset.id, target_seconds=60, min_seconds=30)
    args = highlights_args(media, asset, found)
    jobs = InProcessJobQueue(max_workers=1, kind_limits={RENDER: 1})
    try:
        dry = highlights_video.highlights_video(media, store, jobs, asset.id, **args)
        assert dry["dry_run"] and not dry["applied"] and dry["stopped"] is None
        assert not store.timeline_exists("hv") and dry["render"] is None and dry["shorts_batch"] is None
        assert dry["cleanup"]["output_seconds_saved"] > 0
        assert abs(dry["duration"]["after_cleanup"] - TARGET) <= TOLERANCE
        assert dry["duration"]["after_cleanup"] < dry["duration"]["planned"]
        assert dry["chapters"]["ok"], dry["chapters"]["problems"]
        assert dry["shorts"]["layout"] == "crop" and len(dry["shorts"]["clips"]) == 2

        # two chapters are not a YouTube list: it stops and writes and renders nothing, even when asked to
        bad = {**args, "chapters": args["chapters"][:2], "intro_title": None}
        stopped = highlights_video.highlights_video(media, store, jobs, asset.id, **bad, dry_run=False)
        assert stopped["stopped"]["code"] == "chapters.invalid" and not stopped["applied"]
        assert any(p["code"] == "chapters.too_few" for p in stopped["chapters"]["problems"])
        assert not store.timeline_exists("hv") and stopped["render"] is None and stopped["shorts_batch"] is None
        assert not list(root.glob("*.mp4.part")) and not (root / "talk_shorts").exists()
    finally:
        jobs.shutdown()

    async def over_mcp():
        async with Client(create_server(root)) as mcp:
            result = await mcp.call_tool("highlights_video", {"asset": asset.id, **args})
            assert not result.is_error, result.content
            return result.structured_content

    assert anyio.run(over_mcp) == dry


def test_highlights_video_renders_the_long_form_cut_and_the_shorts(recording, tmp_path):
    root, media, store, asset = workspace(recording, tmp_path, "hv-render")
    found = sections.find_sections(media, asset.id, target_seconds=60, min_seconds=30)
    args = highlights_args(media, asset, found)

    async def agent():
        async with Client(create_server(root)) as mcp:
            sent = {
                "asset": asset.id, **args, "dry_run": False,
                "render": {"output": "hv.mp4", "preset": "draft-720"},
            }  # fmt: skip
            result = await mcp.call_tool("highlights_video", sent)
            assert not result.is_error, result.content
            done = result.structured_content
            assert done["applied"] and done["stopped"] is None and store.timeline_exists("hv")
            long_form = await settle(mcp, done["render"], "the long-form render")
            shorts = await settle(mcp, done["shorts_batch"], "the shorts")
            return done, long_form, shorts

    done, long_form, shorts = anyio.run(agent)
    info = probe_media(root / "hv.mp4")
    assert abs(info.duration - done["duration"]["after_cleanup"]) < 1.0
    assert abs(info.duration - TARGET) <= TOLERANCE
    project = timeline_service.load_existing(store, "hv", media)
    assert chapters.export(project, "Intro")["ok"] and len(done["chapters"]["chapters"]) == 4
    assert len(shorts["jobs"]) == 2
    for job in shorts["jobs"]:
        short = probe_media(root / "talk_shorts" / job["output"])
        assert short.height > short.width
