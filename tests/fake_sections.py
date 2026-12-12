"""A 24 minute talk with hand-marked topic changes, stored through the engines' own save paths (SPL-178).

    0-330     database work     (words about schemas and queries, screen shows postgres)
    330-720   frontend work     (components and styles, screen shows svelte)
    720-840   DEAD: nobody talks, still screen, silent
    840-1200  deployment        (containers and pipelines, screen shows kubernetes)
    1200-1440 audio editing     (microphones and mixers, screen shows a mixer)

`BOUNDARIES` are where an editor would cut; a scene cut or two sits at each topic change.
"""

from __future__ import annotations

from fake_highlights import _store

DURATION = 1440.0
BOUNDARIES = [330.0, 720.0, 840.0, 1200.0]
TOLERANCE = 30.0  # the candidate grid is 30 s
TOPICS = [
    (0.0, 330.0, "database schema migration index query tables postgres rows columns joins transaction"),
    (330.0, 720.0, "component layout stylesheet button render browser frontend svelte props events slots"),
    (840.0, 1200.0, "container kubernetes pipeline deploy release cluster image registry rollout ingress helm"),
    (1200.0, 1440.0, "microphone mixer podcast waveform reverb compressor volume recording headphones plugin latency"),
]
SCREENS = [
    (0.0, "postgres schema migration tables query console"),
    (330.0, "svelte component stylesheet browser layout preview"),
    (720.0, "terminal idle prompt"),
    (840.0, "kubernetes deploy pipeline cluster rollout dashboard"),
    (1200.0, "audacity mixer waveform podcast recording levels"),
]


def talk(media, path="talk.mp4", *, skip=(), duration=DURATION):
    words = []
    for a, b, vocab in TOPICS:
        terms = vocab.split()
        t, k = a, 0
        while t + 0.3 < min(b, duration):
            words.append((round(t, 3), terms[(k * 7) % len(terms)]))
            k += 1
            t += 0.7
    activity = [(0.0, duration, 0.3), (720.0, 840.0, 0.01)]
    cuts = [(t, "cut") for b in (330.0, 1200.0) for t in (b - 6, b - 1, b + 4)]
    cuts += [(838.0, "cut")]
    return _store(
        media,
        path,
        duration,
        classes=[(0.0, duration, "speech")],
        loud=[(0.0, duration, -30.0)],
        silences=[(720.0, 840.0)],
        words=words,
        cuts=cuts,
        activity=activity,
        screens=SCREENS,
        skip=("audio", "loudness", *skip),
    )
