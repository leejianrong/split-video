"""Chapter title cards (SPL-157): which text clips `with_cards` adds, with no ffmpeg."""

import pytest

from split_video import chapter_cards, chapters
from split_video import timeline_ops as ops
from split_video.timeline import empty_project


def _project(*, titles=(("c1", "Intro", 0.0), ("c2", "Part Two", 6.0), ("c3", "Wrap up", 20.0))):
    p = empty_project()
    main = p.tracks[0].id
    p, _ = ops.add_clip(p, main, "a.mp4", 30.0, asset="a_0123456789abcdef", out_point=30.0)
    for cid, title, at in titles:
        p = chapters.add_chapter(p, cid, title, at=at)
    return p


def test_off_by_default_and_the_options_are_validated():
    p = _project()
    assert chapter_cards.with_cards(p, None) is p
    assert chapter_cards.request(None) is None and chapter_cards.request(False) is None
    assert chapter_cards.request("off") is None
    assert chapter_cards.request(True) == "lower_third" and chapter_cards.request("title_card") == "title_card"
    with pytest.raises(chapter_cards.ChapterCardError, match="lower_third"):
        chapter_cards.request("fancy")
    with pytest.raises(chapter_cards.ChapterCardError):
        chapter_cards.with_cards(p, "fancy")


def test_one_card_per_chapter_on_a_new_top_track_with_the_chapters_title():
    p = _project()
    out = chapter_cards.with_cards(p, "lower_third")
    assert len(out.tracks) == len(p.tracks) + 1 and out.tracks[:-1] == p.tracks  # the timeline itself is untouched
    cards = out.tracks[-1].clips
    assert [(c.text, c.start, c.kind) for c in cards] == [
        ("Intro", 0.0, "text"),
        ("Part Two", 6.0, "text"),
        ("Wrap up", 20.0, "text"),
    ]
    assert all(c.end - c.start == chapter_cards.CARD_SECONDS for c in cards)
    assert out.duration == p.duration and out.revision == p.revision
    big = chapter_cards.with_cards(p, "title_card").tracks[-1].clips[0]
    small = cards[0]
    assert big.font_size > small.font_size and big.y < small.y


def test_a_card_stops_where_the_next_chapter_starts_or_the_video_ends():
    p = _project(titles=(("a", "One", 0.0), ("b", "Two", 1.0), ("c", "Three", 29.0)))
    cards = chapter_cards.with_cards(p, "lower_third").tracks[-1].clips
    assert [(c.text, c.start, c.end) for c in cards] == [("One", 0.0, 1.0), ("Two", 1.0, 4.0), ("Three", 29.0, 30.0)]


def test_a_chapter_whose_moment_was_cut_gets_no_card_and_no_chapters_means_no_track():
    p = _project(titles=(("a", "One", 0.0),))
    bare = _project(titles=())
    assert chapter_cards.with_cards(bare, "title_card") is bare
    gone = chapters.add_chapter(p, "z", "Gone", asset="a_0123456789abcdef", source_at=500.0)  # no clip shows it
    texts = [c.text for c in chapter_cards.with_cards(gone, "lower_third").tracks[-1].clips]
    assert texts == ["One"]


def test_the_cards_follow_the_chapters_through_a_cut():
    p = _project(titles=(("a", "Two", 10.0), ("b", "Three", 20.0)))
    clip = p.tracks[0].clips[0]
    p = ops.trim_clip(p, clip.id, 30.0, in_point=4.0)  # 4 s cut off the front: everything moves 4 s earlier
    cards = chapter_cards.with_cards(p, "lower_third").tracks[-1].clips
    assert [(c.text, c.start) for c in cards] == [("Two", 6.0), ("Three", 16.0)]
