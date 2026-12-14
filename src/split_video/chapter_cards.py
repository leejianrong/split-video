"""Chapter title cards: an optional render option that shows each chapter's title when the chapter starts (SPL-157).

Off by default. `request(value)` validates the option (`"lower_third"`, `"title_card"`, or `True` for the lower third;
`None`, `False` and `"off"` mean no cards) and `with_cards(project, mode)` returns the project as it is rendered: the
same timeline plus one new top video track holding a text clip per published chapter (`chapters.published`, so a
chapter whose moment was cut gets none). The card's text is the chapter's title, it appears at the chapter's start on
the finished video and stays `CARD_SECONDS` seconds, or until the next chapter starts or the video ends, whichever
comes first (a card under `MIN_CARD_SECONDS` is dropped).

Nothing is stored: the cards are added in memory by the one function every surface calls before it renders, so the
export, the preview frame and the preview range draw the same thing, drawn by the same text-clip code as any title.

Modes: `lower_third` is a small title low in the frame (font 6 % of the frame height, 85 % down); `title_card` is a large
one in the middle (12 %, 50 %). The text is drawn in white over the picture; there are no other designs.
"""

from __future__ import annotations

from split_video import chapters
from split_video import timeline_ops as ops
from split_video.timeline import Project, TimelineError

MODES = ("lower_third", "title_card")
DEFAULT_MODE = "lower_third"
CARD_SECONDS = 3.0
MIN_CARD_SECONDS = 0.5
_LAYOUT = {"lower_third": (0.06, 0.85), "title_card": (0.12, 0.5)}  # font size, y (fractions of the frame height)


class ChapterCardError(TimelineError):
    """An unknown chapter card mode; the message lists the valid ones."""


def request(value: str | bool | None) -> str | None:
    """The mode to render with, or None for no cards. `True` is `lower_third`; `None`, `False` and `"off"` are none."""
    if value is None or value is False or value == "off":
        return None
    if value is True:
        return DEFAULT_MODE
    if not isinstance(value, str) or value not in MODES:
        raise ChapterCardError(f"unknown chapter cards {value!r}; use {', '.join(MODES)} or off")
    return value


def with_cards(project: Project, mode: str | None) -> Project:
    """`project` with a title card at each published chapter (see the module docstring); unchanged for `mode` None."""
    if mode is None:
        return project
    if mode not in MODES:
        raise ChapterCardError(f"unknown chapter cards {mode!r}; use {', '.join(MODES)} or off")
    shown = [c for c in chapters.published(project) if c.start is not None]
    if not shown:
        return project
    size, y = _LAYOUT[mode]
    total = project.duration
    out, track = ops.add_track(project, "video")
    added = False
    for i, chapter in enumerate(shown):
        assert chapter.start is not None
        limit = shown[i + 1].start if i + 1 < len(shown) else total
        length = min(CARD_SECONDS, (total if limit is None else limit) - chapter.start)
        if length < MIN_CARD_SECONDS:
            continue
        out, _ = ops.add_text_clip(out, track.id, chapter.title, length, start=chapter.start, font_size=size, y=y)
        added = True
    return out if added else project
