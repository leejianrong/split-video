"""A 10 minute talk with a punctuated transcript whose sentences are known (SPL-158).

Sentence k has 8 + k % 7 words, 0.35 s apart; a gap of 0.5 s follows it, 1.4 s after every fifth. Sentence k % 9 == 0 is a
question, k % 9 == 3 opens with "And" (it only makes sense after the one before), k % 9 == 6 with "Here's".
`talk` returns the asset and `[(start, end, text)]` of every sentence.
"""

from __future__ import annotations

from fake_transcript import document_from_words

from split_video import assets, transcribe

DURATION = 600.0


def sentences(duration: float = DURATION, *, punctuated: bool = True) -> list[tuple[float, float, str, list[tuple]]]:
    out = []
    t, k = 1.0, 0
    while True:
        n = 8 + k % 7
        if t + n * 0.35 > duration - 1:
            return out
        texts = [f"word{k}x{i}" for i in range(n)]
        if k % 9 == 3:
            texts[0] = "And"
        elif k % 9 == 6:
            texts[0] = "Here's"
        elif k % 9 == 0:
            texts[0] = "Why"
        if punctuated:
            texts[-1] += "?" if k % 9 == 0 else "."
        words = [(round(t + i * 0.35, 3), round(t + i * 0.35 + 0.3, 3), w) for i, w in enumerate(texts)]
        out.append((words[0][0], words[-1][1], " ".join(texts), words))
        t = words[-1][1] + (1.4 if k % 5 == 4 else 0.5)
        k += 1


def talk(media, path: str = "talk.mp4", *, punctuated: bool = True, duration: float = DURATION):
    """Register `path` and store the talk's transcript; returns the asset and its sentences as (start, end, text)."""
    asset = assets.register_path(media, path)
    spoken = sentences(duration, punctuated=punctuated)
    words = [w for *_, ws in spoken for w in ws]
    document = document_from_words(asset.id, words)
    document["duration"] = duration
    transcribe.save(media, asset, document)
    return asset, [(a, b, text) for a, b, text, _ in spoken]
