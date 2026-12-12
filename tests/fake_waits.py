"""A 10 minute screen recording with hand-marked waits and decoys, stored through the engines' own save paths (SPL-149).

    0-100    talking (2 words/s), screen busy (activity 0.4)
    100-190  WAIT: nobody talks, still screen (activity 0.01), silent
    190-260  talking, busy
    260-330  WAIT: idle typing (activity 0.1) and two stray words ("hmm" at 280 and 300), silent
    330-400  talking, busy
    400-420  decoy: a 20 s pause, still, silent (shorter than the 30 s default)
    420-500  decoy: silent but the screen is scrolling (activity 0.5)
    500-540  decoy: someone talks (2 words/s) over a still screen
    540-600  talking, busy

`WAITS` are the spans an editor would mark by hand.
"""

from __future__ import annotations

from fake_highlights import _store, _words

DURATION = 600.0
WAITS = [(100.0, 190.0), (260.0, 330.0)]
TOLERANCE = 3.0


def waits(media, path="waits.mp4", *, skip=(), duration=DURATION):
    talking = [(0.0, 100.0), (190.0, 260.0), (330.0, 400.0), (500.0, 540.0), (540.0, 600.0)]
    words = _words([(a, b, 2.0, None) for a, b in talking])
    words += [(280.0, "hmm"), (300.0, "hmm")]
    words.sort()
    activity = [
        (0.0, duration, 0.4),
        (100.0, 190.0, 0.01),
        (260.0, 330.0, 0.1),
        (400.0, 420.0, 0.01),
        (420.0, 500.0, 0.5),
        (500.0, 540.0, 0.01),
    ]
    silences = [(100.0, 190.0), (260.0, 330.0), (400.0, 500.0)]
    return _store(
        media,
        path,
        duration,
        classes=[(0.0, duration, "speech")],
        loud=[(0.0, duration, -30.0)],
        silences=silences,
        words=words,
        cuts=[(20.0, "cut"), (420.0, "cut")],
        activity=activity,
        screens=[(0.0, "editor")],
        skip=("audio", "loudness", "ocr", *skip),
    )
