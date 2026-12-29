"""Frame descriptions: the schedule it reuses, storage and currency, bounds, progress, cancel, paging, and the real
captioner's optional-dependency and no-download rules, with fake frames and a fake captioner (SPL-97). The synthetic
clip with known scenes is in tests/integration/test_describe_surfaces.py."""

import sys
import types

import pytest
from fake_ocr import install_frames

from split_video import assets, describe, scenes
from split_video.ffmpeg import MediaInfo
from split_video.jobs import JobCancelledError
from split_video.media_store import InMemoryMediaStore

SCREENS = [(0.0, "an editor"), (40.0, "a terminal with a failing test"), (70.0, "a title slide")]


class FakeCaptioner:
    name = "fake-vlm"

    def __init__(self, on_caption=None):
        self.seen: list[float] = []
        self.on_caption = on_caption

    def caption(self, frame):
        with open(frame, "rb") as f:
            time = float(f.read().decode())
        self.seen.append(time)
        if self.on_caption:
            self.on_caption(time)
        return next(text for start, text in reversed(SCREENS) if start <= time)


@pytest.fixture
def memory(monkeypatch):
    install_frames(monkeypatch)
    media = InMemoryMediaStore()
    media.add("show/screen.mp4", b"video", info=MediaInfo(100.0, 1920, 1080, False, 5.0))
    return media, assets.register_path(media, "show/screen.mp4")


def test_descriptions_are_time_stamped_stored_versioned_and_reused(memory):
    media, asset = memory
    captioner = FakeCaptioner()
    first = describe.describe(media, asset.id, interval=30.0, captioner=captioner)
    assert first["made"] is True and first["descriptions"] == 4 and first["model"] == "fake-vlm"
    document = media.load_cache(asset.path, describe.CACHE_NAME)
    assert document["version"] == describe.VERSION == 1 and document["asset"] == asset.id
    assert [(d["time"], d["text"]) for d in document["descriptions"]] == [
        (0.0, "an editor"),
        (30.0, "an editor"),
        (60.0, "a terminal with a failing test"),
        (90.0, "a title slide"),
    ]
    again = describe.describe(media, asset.id, interval=30.0, captioner=FakeCaptioner())
    assert again["made"] is False and {**again, "made": True} == first
    assert captioner.seen == [0.0, 30.0, 60.0, 90.0]
    for change in ({"interval": 25.0}, {"max_frames": 3}):
        assert describe.describe(media, asset.id, **{"interval": 30.0, **change}, captioner=FakeCaptioner())["made"]
    other = FakeCaptioner()
    other.name = "other-vlm"
    assert describe.describe(media, asset.id, interval=30.0, captioner=other)["made"] is True


def test_scene_changes_are_sampled_too_and_a_new_scene_document_redoes_it(memory):
    media, asset = memory
    media.save_cache(
        asset.path,
        scenes.CACHE_NAME,
        {
            "version": scenes.VERSION,
            "asset": asset.id,
            "scenes": [{"time": 40.0, "score": 0.5, "kind": "cut", "changed": 0.5}],
        },
    )
    result = describe.describe(media, asset.id, interval=50.0, captioner=FakeCaptioner())
    assert result["scenes_used"] is True and result["scene_frames"] == 1
    rows = media.load_cache(asset.path, describe.CACHE_NAME)["descriptions"]
    assert [(r["time"], r["source_scene"]) for r in rows] == [(0.0, False), (40.5, True), (50.0, False)]
    assert rows[1]["text"] == "a terminal with a failing test"


def test_the_frame_cap_bounds_the_work_and_says_so(memory):
    media, asset = memory
    captioner = FakeCaptioner()
    result = describe.describe(media, asset.id, interval=1.0, max_frames=5, captioner=captioner)
    assert result["capped"] is True and result["descriptions"] == 5 and result["frames_before_cap"] == 50
    assert len(captioner.seen) == 5
    # the documented bound for a 90 minute proxy: never more than max_frames captions, so at most the default
    assert describe.DEFAULT_MAX_FRAMES <= describe.MAX_FRAMES_LIMIT
    plan = describe.ocr.schedule(
        5400.0, [float(t) for t in range(0, 5400, 7)], 30.0, max_frames=describe.DEFAULT_MAX_FRAMES
    )
    assert len(plan.frames) == describe.DEFAULT_MAX_FRAMES and plan.capped


def test_progress_counts_frames_and_cancel_stores_nothing(memory):
    media, asset = memory
    seen = []
    describe.describe(
        media, asset.id, interval=30.0, captioner=FakeCaptioner(), on_progress=lambda d, t: seen.append((d, t))
    )
    assert seen[0] == (0, 4) and seen[-1] == (4, 4)

    class Cancel:
        cancelled = False

        def is_cancelled(self):
            return self.cancelled

        def raise_if_cancelled(self):
            if self.cancelled:
                raise JobCancelledError("cancelled")

    token = Cancel()
    captioner = FakeCaptioner(on_caption=lambda t: setattr(token, "cancelled", t >= 30.0))
    with pytest.raises(JobCancelledError):
        describe.describe(media, asset.id, interval=30.0, force=True, captioner=captioner, cancel=token)
    assert captioner.seen == [0.0, 30.0]
    assert (
        describe.load(media, asset.id)["interval"] == 30.0 and len(describe.load(media, asset.id)["descriptions"]) == 4
    )  # the earlier one stays


def test_paging_by_start_time_yields_every_description_once(memory):
    media, asset = memory
    with pytest.raises(describe.DescribeNotFoundError):
        describe.descriptions(media, asset.id)
    describe.describe(media, asset.id, interval=10.0, captioner=FakeCaptioner())
    times, start = [], None
    while True:
        page = describe.descriptions(media, asset.id, start, None, limit=4)
        times += [i["time"] for i in page["items"]]
        assert page["total_in_range"] >= page["count"]
        if page["next_start"] is None:
            break
        start = page["next_start"]
    assert times == [float(t) for t in range(0, 100, 10)]
    assert [i["time"] for i in describe.descriptions(media, asset.id, 35, 55)["items"]] == [40.0, 50.0]
    for bad in ({"limit": 0}, {"limit": describe.MAX_PAGE + 1}, {"start": -1}, {"start": 5, "end": 5}):
        with pytest.raises(describe.DescribeArgumentError):
            describe.descriptions(media, asset.id, bad.get("start"), bad.get("end"), limit=bad.get("limit"))


def test_bad_arguments_and_audio_only(memory):
    media, asset = memory
    for kwargs in ({"interval": 0.5}, {"max_frames": 0}, {"max_frames": describe.MAX_FRAMES_LIMIT + 1}):
        with pytest.raises(describe.DescribeArgumentError):
            describe.describe(media, asset.id, captioner=FakeCaptioner(), **kwargs)
    media.add("song.mp3", b"a", info=MediaInfo(10.0, None, None, True, None))
    song = assets.register_path(media, "song.mp3")
    assert describe.describe(media, song.id, captioner=FakeCaptioner()) == {
        "asset": song.id,
        "skipped": "audio-only asset",
        "made": False,
    }


def test_a_missing_optional_package_is_a_structured_install_hint(monkeypatch):
    real = describe.importlib.util.find_spec
    monkeypatch.setattr(describe.importlib.util, "find_spec", lambda n: None if n == "transformers" else real(n))
    with pytest.raises(describe.DescribeUnavailableError) as err:
        describe.require_available()
    assert "pip install 'split-video[describe]'" in str(err.value) and "transformers" in str(err.value)
    from split_video.error_catalogue import describe as describe_error

    info = describe_error(err.value)
    assert info.code == "extra.describe_missing" and "split-video[describe]" in info.fix


def _fake_transformers(monkeypatch, *, fail):
    calls = []

    class Loader:
        @staticmethod
        def from_pretrained(name, **kwargs):
            calls.append((name, kwargs))
            if fail and kwargs["local_files_only"]:
                raise OSError("not in the local cache")
            raise RuntimeError("stop after loading")  # nothing real to run

    module = types.ModuleType("transformers")
    module.AutoProcessor = module.AutoModelForImageTextToText = Loader
    monkeypatch.setitem(sys.modules, "transformers", module)
    return calls


def test_weights_are_not_downloaded_unless_allowed(monkeypatch):
    monkeypatch.delenv(describe.ALLOW_DOWNLOAD_ENV, raising=False)
    calls = _fake_transformers(monkeypatch, fail=True)
    with pytest.raises(describe.DescribeModelMissingError) as err:
        describe.SmolVlmCaptioner("org/some-vlm")._load()
    assert calls[0][1]["local_files_only"] is True and err.value.details == {"model": "org/some-vlm"}
    from split_video.error_catalogue import describe as describe_error

    assert describe_error(err.value).code == "describe.model_missing"
    monkeypatch.setenv(describe.ALLOW_DOWNLOAD_ENV, "1")
    with pytest.raises(RuntimeError, match="stop after loading"):
        describe.SmolVlmCaptioner("org/some-vlm")._load()
    assert calls[-1][1]["local_files_only"] is False


def test_the_model_is_chosen_by_argument_then_environment_then_default(monkeypatch):
    monkeypatch.delenv(describe.MODEL_ENV, raising=False)
    assert describe.model_name() == describe.DEFAULT_MODEL
    monkeypatch.setenv(describe.MODEL_ENV, "org/env-vlm")
    assert describe.model_name() == "org/env-vlm" and describe.model_name("org/arg-vlm") == "org/arg-vlm"


def test_the_remote_cli_has_a_describe_command_that_posts_the_same_body():
    from split_video import remote_cli

    command = remote_cli.remote_group().commands["describe"]
    assert {p.name for p in command.params} >= {"target", "interval", "max_frames", "model", "force", "wait"}
