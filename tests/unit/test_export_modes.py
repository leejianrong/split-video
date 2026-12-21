"""Export modes on the in-memory stores, with ffmpeg replaced by fakes (SPL-117)."""

import json
import threading
import time
from dataclasses import replace

import pytest

from split_video import export_modes, project, render, timeline_service, transcribe
from split_video.errors import ProjectError
from split_video.ffmpeg import ExtractError, MediaInfo
from split_video.jobs import RENDER, InProcessJobQueue
from split_video.media_store import InMemoryMediaStore
from split_video.render_queue import batch_status, cancel_renders
from split_video.store import InMemoryProjectStore, SavedSegment
from split_video.timeline import TimelineError

VIDEO = MediaInfo(duration=60.0, width=1280, height=720, has_audio=True)


@pytest.fixture
def media():
    store = InMemoryMediaStore()
    store.add("gig.mp4", b"gig", info=VIDEO)
    return store


@pytest.fixture
def store(media):
    store = InMemoryProjectStore()
    project.save_segments(
        store,
        "gig.mp4",
        [
            SavedSegment(0.0, 10.0, label="Intro"),
            SavedSegment(10.0, 20.0, label="Song", export_name="the-song"),
            SavedSegment(20.0, 30.0, included=False),
            SavedSegment(30.0, 40.0),
        ],
        media=media,
    )
    for name in ("clip1", "clip2"):
        timeline_service.create_project(store, name)
        timeline_service.add_clip(store, media, name, "gig.mp4", in_point=5.0, out_point=15.0)
    return store


@pytest.fixture
def jobs():
    queue = InProcessJobQueue(max_workers=3, kind_limits={RENDER: 2})
    yield queue
    queue.shutdown()


class Fakes:
    def __init__(self, media):
        self.media = media
        self.lock = threading.Lock()
        self.running = 0
        self.max_running = 0
        self.copies: list[tuple[float, float]] = []
        self.fail: set[str] = set()
        self.release = threading.Event()
        self.hold = False

    def render(self, plan, inputs, out_path, total, progress, cancel=None, preset=None, stall_timeout=None):
        name = out_path.rsplit("/", 1)[-1]
        with self.lock:
            self.running += 1
            self.max_running = max(self.max_running, self.running)
        try:
            self.media.write_bytes(out_path.split("/in-memory-media/")[-1], b"x")
            if name in self.fail:
                raise ExtractError(f"ffmpeg failed rendering '{name}'")
            while self.hold and not self.release.is_set():
                cancel.raise_if_cancelled()
                time.sleep(0.01)
            time.sleep(0.1)
            progress(1.0)
        finally:
            with self.lock:
                self.running -= 1

    def extract(self, path, start, end, out_path, precise, output_format=None, cancel=None):
        self.copies.append((start, end))


@pytest.fixture
def fakes(media, monkeypatch):
    fake = Fakes(media)
    monkeypatch.setattr(render, "_run_ffmpeg", fake.render)
    monkeypatch.setattr(export_modes, "extract_segment", fake.extract)
    return fake


def _wait(jobs, batch):
    for job in batch["jobs"]:
        jobs.wait(job["job_id"], 15)
    return batch_status(jobs, batch["batch_id"])


def _states(batch):
    return [j["state"] for j in batch["jobs"]]


def test_segments_write_the_included_segments_named_by_export_name_or_label(store, media, jobs, fakes):
    batch = export_modes.submit_export(jobs, store, media, "segments", video="gig.mp4")
    assert batch["mode"] == "segments" and batch["total"] == 3
    done = _wait(jobs, batch)
    assert _states(done) == ["done"] * 3
    names = [j["output"] for j in done["jobs"]]
    # The export name wins, then the label ("Intro.mp4"), then the numbered default of the split export.
    assert names == ["Intro.mp4", "the-song.mp4", names[2]]
    assert names[2] == "03 - gig.mp4"
    assert sorted(fakes.copies) == [(0.0, 10.0), (10.0, 20.0), (30.0, 40.0)]  # two at a time: any order
    assert media.exists("gig_split/" + names[1])


def test_segments_manifest_lists_the_chosen_files_only_when_asked(store, media, jobs, fakes):
    _wait(jobs, export_modes.submit_export(jobs, store, media, "segments", video="gig.mp4", only=[2, 4]))
    assert not media.exists("gig_split/manifest.json")
    batch = export_modes.submit_export(
        jobs, store, media, "segments", video="gig.mp4", only=[2, 4], overwrite=True, manifest=True
    )
    _wait(jobs, batch)
    data = json.loads(media.read("gig_split/manifest.json"))
    assert data["source_file"] == "gig.mp4" and data["parameters"] == {"precise": False}
    assert [(s["index"], s["file"], s["start"]) for s in data["segments"]] == [
        (1, "the-song.mp4", 10.0),
        (2, "02 - gig.mp4", 30.0),
    ]


def test_segments_labels_become_safe_distinct_file_names(media, jobs, fakes):
    store = InMemoryProjectStore()
    project.save_segments(
        store,
        "gig.mp4",
        [
            SavedSegment(0.0, 10.0, label="Short: A/B?"),
            SavedSegment(10.0, 20.0, label="Song"),
            SavedSegment(20.0, 30.0, label="song"),
            SavedSegment(30.0, 40.0, label="..."),
        ],
        media=media,
    )
    batch = export_modes.submit_export(jobs, store, media, "segments", video="gig.mp4")
    names = [j["output"] for j in _wait(jobs, batch)["jobs"]]
    assert names[:3] == ["Short - A - B.mp4", "Song.mp4", "song (2).mp4"]
    assert names[3].startswith("04 - gig")


def test_segments_only_overrides_include_and_bad_numbers_are_a_request_error(store, media, jobs, fakes):
    batch = export_modes.submit_export(jobs, store, media, "segments", video="gig.mp4", only=[3])
    assert batch["total"] == 1
    with pytest.raises(ProjectError):
        export_modes.submit_export(jobs, store, media, "segments", video="gig.mp4", only=[9])


def test_segments_one_existing_file_fails_alone(store, media, jobs, fakes):
    media.add("gig_split/the-song.mp4", b"old")
    batch = export_modes.submit_export(jobs, store, media, "segments", video="gig.mp4")
    assert _states(batch)[1] == "failed"
    assert batch["jobs"][1]["error"]["code"] == "render.output_exists" and batch["jobs"][1]["error"]["fix"]
    done = _wait(jobs, batch)
    assert _states(done) == ["done", "failed", "done"]
    assert media.read("gig_split/the-song.mp4") == b"old"
    again = export_modes.submit_export(jobs, store, media, "segments", video="gig.mp4", overwrite=True)
    assert _states(_wait(jobs, again)) == ["done"] * 3


def test_segments_with_a_preset_render_each_one(store, media, jobs, fakes):
    batch = export_modes.submit_export(
        jobs, store, media, "segments", video="gig.mp4", options=export_modes.RenderOptions(preset="draft-720")
    )
    done = _wait(jobs, batch)
    assert _states(done) == ["done"] * 3 and fakes.copies == []
    assert all(j["output"].endswith(".mp4") for j in done["jobs"])
    assert done["jobs"][0]["result"]["preset"] == "draft-720" and done["jobs"][0]["result"]["duration"] == 10.0


def _with_canvas(store, media):
    video = project.video_timeline(store, media, "gig.mp4")
    store.update_video_timeline("gig.mp4", lambda _: replace(video, canvas="9:16"), None)


def test_segments_of_a_recording_with_a_canvas_render_at_it_unless_original(store, media, jobs, fakes):
    """SPL-136: no preset means the canvas's; `original` keeps the stream copy; no canvas never changes."""
    batch = export_modes.submit_export(jobs, store, media, "segments", video="gig.mp4")
    assert _states(_wait(jobs, batch)) == ["done"] * 3 and len(fakes.copies) == 3  # no canvas: copies, as before
    fakes.copies.clear()
    _with_canvas(store, media)
    done = _wait(jobs, export_modes.submit_export(jobs, store, media, "segments", video="gig.mp4", overwrite=True))
    assert fakes.copies == [] and done["jobs"][0]["result"]["preset"] == "vertical-1080"
    original = export_modes.RenderOptions(preset="original")
    done = _wait(
        jobs,
        export_modes.submit_export(jobs, store, media, "segments", video="gig.mp4", overwrite=True, options=original),
    )
    assert len(fakes.copies) == 3 and "preset" not in done["jobs"][0]["result"]
    explicit = export_modes.RenderOptions(preset="draft-720")
    done = _wait(
        jobs,
        export_modes.submit_export(jobs, store, media, "segments", video="gig.mp4", overwrite=True, options=explicit),
    )
    assert done["jobs"][0]["result"]["preset"] == "draft-720"


def test_a_timeline_export_uses_the_canvas_unless_original(store, media, jobs, fakes):
    store.update_timeline("clip1", lambda p: replace(p, canvas="1:1"), None)
    done = _wait(jobs, export_modes.submit_export(jobs, store, media, "timeline", project_name="clip1"))
    assert done["jobs"][0]["result"]["preset"] == "square-1080"
    original = export_modes.RenderOptions(preset="original")
    done = _wait(
        jobs,
        export_modes.submit_export(
            jobs, store, media, "timeline", project_name="clip1", overwrite=True, options=original
        ),
    )
    assert done["jobs"][0]["result"]["preset"] is None and done["jobs"][0]["result"]["width"] == 1280


def test_a_copy_that_fails_is_reported_and_the_rest_carry_on(store, media, jobs, fakes, monkeypatch):
    def extract(path, start, end, out_path, precise, output_format=None, cancel=None):
        if start == 10.0:
            raise ExtractError("ffmpeg failed for 'the-song.mp4': boom")

    monkeypatch.setattr(export_modes, "extract_segment", extract)
    done = _wait(jobs, export_modes.submit_export(jobs, store, media, "segments", video="gig.mp4"))
    assert _states(done) == ["done", "failed", "done"]
    assert done["jobs"][1]["error"]["code"] == "ffmpeg.failed"
    assert not any("the-song" in i for i in media.ids())


def test_a_missing_source_fails_that_item_only(store, media, jobs, fakes):
    media.remove("gig.mp4")
    done = _wait(jobs, export_modes.submit_export(jobs, store, media, "highlights", timelines=["clip1"]))
    assert _states(done) == ["failed"] and done["jobs"][0]["error"]["code"] == "source.not_found"


def test_timeline_is_named_after_the_project(store, media, jobs, fakes):
    done = _wait(jobs, export_modes.submit_export(jobs, store, media, "timeline", project_name="clip1"))
    assert [j["output"] for j in done["jobs"]] == ["clip1.mp4"] and _states(done) == ["done"]
    assert media.exists("clip1.mp4")
    # A recording's own timeline is named after the recording, without its extension, and sits beside it.
    gig = _wait(jobs, export_modes.submit_export(jobs, store, media, "timeline", video="gig.mp4"))
    assert [j["output"] for j in gig["jobs"]] == ["gig.mp4"] and _states(gig) == ["failed"]
    assert gig["jobs"][0]["error"]["code"] == "render.output_exists"  # the source itself: never overwritten
    other = _wait(
        jobs, export_modes.submit_export(jobs, store, media, "timeline", video="gig.mp4", output="gig-final.mp4")
    )
    assert _states(other) == ["done"]


def test_timeline_never_overwrites_its_source_even_with_overwrite(store, media, jobs, fakes):
    batch = export_modes.submit_export(jobs, store, media, "timeline", video="gig.mp4", overwrite=True)
    assert _states(batch) == ["failed"] and "source" in batch["jobs"][0]["error"]["message"]
    assert media.read("gig.mp4") == b"gig"


def test_highlights_are_vertical_shorts_and_unlisted_timelines_are_not_exported(store, media, jobs, fakes):
    batch = export_modes.submit_export(jobs, store, media, "highlights", timelines=["clip1", "nope", "clip2"])
    done = _wait(jobs, batch)
    assert _states(done) == ["done", "failed", "done"]
    assert done["jobs"][0]["result"]["preset"] == "vertical-1080" and done["jobs"][0]["result"]["fit"] == "crop"
    assert (done["jobs"][0]["result"]["width"], done["jobs"][0]["result"]["height"]) == (1080, 1920)
    assert done["jobs"][1]["error"]["code"] == "timeline.not_found"
    assert media.exists("clip1.mp4") and media.exists("clip2.mp4")
    assert done["jobs"][0]["result"].get("captions") is None  # no transcript


def test_highlights_get_captions_when_a_transcript_exists(store, media, jobs, fakes, monkeypatch):
    monkeypatch.setattr(transcribe, "load", lambda m, asset_id: {"segments": []})
    seen = []
    real = export_modes.render_work

    def spy(*args, **kwargs):
        seen.append(args[-1])
        return real(*args, **kwargs)

    monkeypatch.setattr(export_modes, "render_work", spy)
    monkeypatch.setattr(
        render,
        "render",
        lambda *a, **k: {
            "preset": "vertical-1080",
            "fit": "crop",
            "width": 1080,
            "height": 1920,
            "fps": 30,
            "captions": None,
        },
    )
    _wait(jobs, export_modes.submit_export(jobs, store, media, "highlights", timelines=["clip1"]))
    assert seen[0].style == "shorts"
    seen.clear()
    off = export_modes.RenderOptions(captions="off")
    _wait(
        jobs,
        export_modes.submit_export(jobs, store, media, "highlights", timelines=["clip1"], options=off, overwrite=True),
    )
    assert seen[0] is None


def test_request_errors_are_raised_before_anything_is_queued(store, media, jobs, fakes):
    for kwargs, code in [
        ({"mode": "nope"}, "export.invalid"),
        ({"mode": "segments"}, "export.invalid"),
        ({"mode": "timeline"}, "export.invalid"),
        ({"mode": "timeline", "video": "gig.mp4", "project_name": "clip1"}, "export.invalid"),
        ({"mode": "highlights"}, "export.invalid"),
        ({"mode": "highlights", "timelines": []}, "export.invalid"),
    ]:
        with pytest.raises(export_modes.ExportError) as err:
            export_modes.submit_export(jobs, store, media, **kwargs)
        assert err.value.error_code == code
    with pytest.raises(TimelineError):
        export_modes.submit_export(
            jobs, store, media, "timeline", project_name="clip1", options=export_modes.RenderOptions(preset="bogus")
        )
    assert jobs.list(kind=RENDER) == []


def test_concurrency_is_bounded_and_cancel_stops_the_rest(store, media, jobs, fakes):
    fakes.hold = True
    batch = export_modes.submit_export(
        jobs, store, media, "highlights", timelines=["clip1", "clip2"], options=export_modes.RenderOptions()
    )
    batch = export_modes.submit_export(
        jobs, store, media, "segments", video="gig.mp4", options=export_modes.RenderOptions(preset="draft-720")
    )
    deadline = time.monotonic() + 10
    while fakes.running < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert fakes.running == 2
    time.sleep(0.2)
    assert fakes.max_running == 2
    cancelled = cancel_renders(jobs, batch_id=batch["batch_id"])
    assert cancelled["counts"]["cancelled"] == 3 and cancelled["finished"]
    fakes.release.set()


# --- mode clips (SPL-161) ---------------------------------------------------------------------------------------


def test_clip_names_are_content_based_safe_and_unique():
    specs = [
        {"title": "Here's the thing about caching!"},
        {"title": "Here's the thing about caching!"},
        {"title": "HERE'S the thing about caching"},
        {"excerpt": "Why does  this fail? Because of the cache and more words"},
        {"text": "über café: 100% done / now"},
        {"title": "///"},
        {"title": "x" * 200},
    ]
    names = export_modes.clip_names(specs)
    assert names[:3] == [
        "heres-the-thing-about-caching.mp4",
        "heres-the-thing-about-caching-2.mp4",
        "heres-the-thing-about-caching-3.mp4",
    ]
    assert names[3] == "why-does-this-fail-because-of.mp4"
    assert names[4] == "uber-cafe-100-done-now.mp4"
    assert names[5] == "clip-6.mp4"
    assert len(names[6]) <= export_modes.MAX_NAME_CHARS + 4 and len(set(names)) == len(names)
    assert all(n.endswith(".mp4") and "/" not in n and " " not in n for n in names)


def test_clips_are_rendered_as_shorts_in_one_batch_named_after_their_titles(store, media, jobs, fakes, monkeypatch):
    seen = []
    real = export_modes.render_work

    def spy(timeline, *args, **kwargs):
        clip = timeline.tracks[0].clips[0]
        seen.append((clip.in_point, clip.out_point, clip.start))
        return real(timeline, *args, **kwargs)

    monkeypatch.setattr(export_modes, "render_work", spy)
    clips = [
        {"start": 1.0, "end": 9.5, "title": "Why it works", "rank": 1, "score": 0.9},  # find_clips keys are ignored
        {"start": 20.0, "end": 31.25, "title": "Why it works"},
        {"start": 40.0, "end": 55.0, "excerpt": "Hello there, my friends"},
    ]
    batch = export_modes.submit_export(jobs, store, media, "clips", video="gig.mp4", clips=clips)
    assert batch["mode"] == "clips" and batch["total"] == 3
    done = _wait(jobs, batch)
    assert _states(done) == ["done"] * 3
    outputs = [j["output"] for j in done["jobs"]]
    assert outputs == ["why-it-works.mp4", "why-it-works-2.mp4", "hello-there-my-friends.mp4"]
    assert all(media.exists("gig_shorts/" + name) for name in outputs)
    assert [j["progress"] for j in done["jobs"]] == [1.0, 1.0, 1.0]  # each clip reports its own progress
    assert sorted(seen) == [(1.0, 9.5, 0.0), (20.0, 31.25, 0.0), (40.0, 55.0, 0.0)]
    result = done["jobs"][0]["result"]
    assert (result["preset"], result["fit"], result["width"], result["height"]) == ("vertical-1080", "crop", 1080, 1920)


def test_a_bad_clip_fails_alone_and_an_existing_file_is_kept(store, media, jobs, fakes):
    media.write_bytes("gig_shorts/kept.mp4", b"old")
    clips = [
        {"start": 1.0, "end": 5.0, "title": "Kept"},
        {"start": 5.0, "end": 3.0, "title": "Backwards"},
        {"start": 50.0, "end": 90.0, "title": "Past the end"},
        {"start": "x", "end": 3.0, "title": "Words"},
        {"start": 2.0, "end": 6.0, "title": "Fine"},
    ]
    done = _wait(jobs, export_modes.submit_export(jobs, store, media, "clips", video="gig.mp4", clips=clips))
    assert _states(done) == ["failed", "failed", "failed", "failed", "done"]
    assert done["jobs"][0]["error"]["code"] == "render.output_exists" and media.read("gig_shorts/kept.mp4") == b"old"
    assert "start and end" in done["jobs"][1]["error"]["message"]
    assert "60" in done["jobs"][2]["error"]["message"]
    assert "number of seconds" in done["jobs"][3]["error"]["message"]
    replaced = export_modes.submit_export(
        jobs, store, media, "clips", video="gig.mp4", clips=clips[:1], overwrite=True, output_dir="out"
    )
    assert _states(_wait(jobs, replaced)) == ["done"] and media.exists("out/kept.mp4")


def test_clips_mode_needs_a_video_and_a_list_within_the_batch_limit(store, media, jobs, fakes):
    good = [{"start": 0.0, "end": 5.0}]
    with pytest.raises(export_modes.ExportError, match="video"):
        export_modes.submit_export(jobs, store, media, "clips", clips=good)
    for bad in (None, [], "x", [3]):
        with pytest.raises(export_modes.ExportError, match="clips"):
            export_modes.submit_export(jobs, store, media, "clips", video="gig.mp4", clips=bad)
    many = [{"start": 0.0, "end": 1.0}] * 51
    with pytest.raises(export_modes.ExportError, match="at most 50"):
        export_modes.submit_export(jobs, store, media, "clips", video="gig.mp4", clips=many)


# --- mode clips with a camera tile: the stacked layout (SPL-189) ---------------------------------------------------

CAMERA_BOX = {"x": 0.75, "y": 0.667, "w": 0.25, "h": 0.333}
SCREEN = {"x": 0.0, "y": 0.0, "w": 0.75, "h": 1.0}


def _spy_timelines(monkeypatch):
    seen = []
    real = export_modes.render_work

    def spy(timeline, *args, **kwargs):
        seen.append((timeline, args))
        return real(timeline, *args, **kwargs)

    monkeypatch.setattr(export_modes, "render_work", spy)
    return seen


def _found(box=CAMERA_BOX, screen=SCREEN, seen_hints=None):
    def find(media, asset_id, **kwargs):
        if seen_hints is not None:
            seen_hints.append(kwargs)
        if box is None:
            return {"found": False, "overlay": None, "screen_region": None}
        return {"found": True, "overlay": box, "screen_region": screen}

    return find


def test_a_found_camera_stacks_the_screen_above_it(store, media, jobs, fakes, monkeypatch):
    hints = []
    monkeypatch.setattr(export_modes.reframe, "find_overlay_region", _found(seen_hints=hints))
    seen = _spy_timelines(monkeypatch)
    clips = [{"start": 1.0, "end": 5.0, "title": "One"}]
    batch = export_modes.submit_export(
        jobs, store, media, "clips", video="gig.mp4", clips=clips, camera={"corner": "bottom-right", "width": 0.25}
    )
    assert (batch["layout"], batch["camera"], batch["warnings"]) == ("stacked", CAMERA_BOX, [])
    assert hints == [{"hint_corner": "bottom-right", "hint_width": 0.25}]
    timeline, (_, _, _, _, _, preset, fit, *_) = seen[0]
    assert timeline.canvas == "9:16" and [t.id for t in timeline.tracks] == ["main", "camera"]
    top, bottom = timeline.tracks[0].clips[0], timeline.tracks[1].clips[0]
    assert top.cropped and bottom.cropped and bottom.muted and not top.muted and top.y < 0.5 < bottom.y
    assert (bottom.in_point, bottom.out_point) == (1.0, 5.0) and fit == "letterbox" and preset == "vertical-1080"
    assert _states(_wait(jobs, batch)) == ["done"]


def test_an_explicit_camera_region_skips_the_detection(store, media, jobs, fakes, monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("must not detect")

    monkeypatch.setattr(export_modes.reframe, "find_overlay_region", boom)
    seen = _spy_timelines(monkeypatch)
    clips = [{"start": 1.0, "end": 5.0}]
    batch = export_modes.submit_export(jobs, store, media, "clips", video="gig.mp4", clips=clips, camera=CAMERA_BOX)
    assert batch["layout"] == "stacked" and batch["camera"] == pytest.approx(CAMERA_BOX) and len(seen[0][0].tracks) == 2
    _wait(jobs, batch)


def test_no_camera_keeps_the_centre_crop_and_warns(store, media, jobs, fakes, monkeypatch):
    monkeypatch.setattr(export_modes.reframe, "find_overlay_region", _found(box=None))
    seen = _spy_timelines(monkeypatch)
    batch = export_modes.submit_export(jobs, store, media, "clips", video="gig.mp4", clips=[{"start": 1.0, "end": 5.0}])
    assert (batch["layout"], batch["camera"]) == ("crop", None)
    (warning,) = batch["warnings"]
    assert warning["code"] == "export.camera_not_found" and "unreadable" in warning["message"] and warning["fix"]
    assert len(seen[0][0].tracks) == 1 and seen[0][1][6] == "crop"
    done = _wait(jobs, batch)
    assert done["jobs"][0]["result"]["fit"] == "crop"
    other = export_modes.submit_export(jobs, store, media, "timeline", project_name="clip1")
    assert (other["layout"], other["camera"], other["warnings"]) == (None, None, [])
    _wait(jobs, other)


def test_bad_camera_arguments_are_export_errors(store, media, jobs, fakes):
    clips = [{"start": 1.0, "end": 5.0}]
    for bad in (
        {"x": 0.5},
        {"x": 0.9, "y": 0.9, "w": 0.5, "h": 0.5},
        {"colour": "red"},
        {**CAMERA_BOX, "corner": "top-left"},
    ):
        with pytest.raises(export_modes.ExportError, match="camera"):
            export_modes.submit_export(jobs, store, media, "clips", video="gig.mp4", clips=clips, camera=bad)
    with pytest.raises(export_modes.ExportError, match="camera"):
        export_modes.submit_export(jobs, store, media, "timeline", project_name="clip1", camera=CAMERA_BOX)
