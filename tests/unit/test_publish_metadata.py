"""Publish metadata (SPL-155): the revisioned sidecar document, on both media stores."""

import pytest
from fake_signals import make_store

from split_video import assets, publish_metadata
from split_video.errors import RevisionConflictError
from split_video.local_media_store import LocalMediaStore
from split_video.timeline import AssetNotFoundError


@pytest.fixture(params=["memory", "local"])
def planted(request, tmp_path):
    media = make_store(request.param, tmp_path, duration=60.0, path="talk.mp4")
    return media, assets.register_path(media, "talk.mp4")


def test_nothing_saved_is_an_empty_document_at_revision_zero(planted):
    media, asset = planted
    assert publish_metadata.load(media, asset.id) == {
        "version": 1,
        "revision": 0,
        "asset": asset.id,
        "metadata": {"title": "", "description": "", "tags": [], "chapters": None},
    }


def test_a_write_keeps_the_fields_it_does_not_name_and_adds_a_revision(planted):
    media, asset = planted
    first = publish_metadata.set_metadata(
        media, asset.id, {"title": "  How caching works ", "tags": ["cache", "Cache", " py "]}
    )
    assert first["revision"] == 1
    assert first["metadata"]["title"] == "How caching works" and first["metadata"]["tags"] == ["cache", "py"]
    second = publish_metadata.set_metadata(
        media, asset.id, {"description": "Notes.", "chapters": {"timeline": "launch-cut"}}
    )
    assert second["revision"] == 2
    assert second["metadata"] == {
        "title": "How caching works",
        "description": "Notes.",
        "tags": ["cache", "py"],
        "chapters": {"timeline": "launch-cut"},
    }
    assert publish_metadata.load(media, asset.id) == second
    cleared = publish_metadata.set_metadata(media, asset.id, {"chapters": None})
    assert cleared["metadata"]["chapters"] is None and cleared["revision"] == 3


def test_a_stale_base_revision_is_a_conflict_and_writes_nothing(planted):
    media, asset = planted
    publish_metadata.set_metadata(media, asset.id, {"title": "A"})
    with pytest.raises(RevisionConflictError) as caught:
        publish_metadata.set_metadata(media, asset.id, {"title": "B"}, base_revision=0)
    assert caught.value.current == 1
    assert publish_metadata.load(media, asset.id)["metadata"]["title"] == "A"
    assert publish_metadata.set_metadata(media, asset.id, {"title": "B"}, base_revision=1)["revision"] == 2


@pytest.mark.parametrize(
    "changes",
    [
        {"title": "x" * 101},
        {"title": 3},
        {"description": "x" * 5001},
        {"tags": "a,b"},
        {"tags": [f"t{i}" for i in range(31)]},
        {"tags": ["x" * 51]},
        {"tags": [f"{i:02d}" + "x" * 48 for i in range(11)]},
        {"chapters": {"timeline": ""}},
        {"chapters": "launch-cut"},
        {"chapters": {"timeline": "a", "extra": 1}},
        {"playlist": "x"},
    ],
)
def test_values_over_their_limits_are_refused_and_nothing_is_written(planted, changes):
    media, asset = planted
    with pytest.raises(publish_metadata.MetadataError):
        publish_metadata.set_metadata(media, asset.id, changes)
    assert publish_metadata.load(media, asset.id)["revision"] == 0


def test_an_unknown_asset_is_not_found(planted):
    media, _ = planted
    with pytest.raises(AssetNotFoundError):
        publish_metadata.load(media, "a_0000000000000000")


def test_it_lives_in_a_sidecar_next_to_the_video(tmp_path):
    media = make_store("local", tmp_path, duration=60.0, path="talk.mp4")
    asset = assets.register_path(media, "talk.mp4")
    publish_metadata.set_metadata(media, asset.id, {"title": "Kept"})
    again = LocalMediaStore(tmp_path)  # a fresh process: only the files in the folder remain
    assert publish_metadata.load(again, asset.id)["metadata"]["title"] == "Kept"
    assert any(tmp_path.rglob("*publish-metadata*"))
