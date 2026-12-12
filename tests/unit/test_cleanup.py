"""Spoken-word cleanup: candidates (SPL-144), the `cut_silences` op (SPL-145) and the one-call reviewed cleanup (SPL-146)."""

import pytest
from fake_transcript import document_from_words
from test_edit_plan import World

from split_video import assets, edit_ops, speech_cleanup, timeline_service, transcribe, transcript_search
from split_video.edit_ops import OpsInvalidError
from split_video.errors import RevisionConflictError

NAME = "talk"


def seq(*parts):
    """Words from `(text, gap_before)` pairs, each 0.3 s long, with the given pause before it."""
    out, t = [], 0.0
    for text, gap in parts:
        t += gap
        out.append((round(t, 3), round(t + 0.3, 3), text))
        t += 0.3
    return out


def find(words, **kw):
    return speech_cleanup.find_candidates_in(document_from_words("a_0123456789abcdef", words), **kw)


def kinds(found):
    return [(c["kind"], c["text"]) for c in found["candidates"]]


# --- candidates -----------------------------------------------------------------------------------------------------


def test_hesitation_fillers_are_found_with_span_context_and_confidence():
    found = find(seq(("so", 0), ("um", 0.1), ("we", 0.1), ("went", 0.1), ("uh,", 0.1), ("home", 0.1), ("Hmm.", 0.1)))
    assert kinds(found) == [("filler", "um"), ("filler", "uh,"), ("filler", "Hmm.")]
    um = found["candidates"][0]
    assert (um["first_word"], um["last_word"]) == (1, 1)
    assert (um["start"], um["end"]) == (0.4, 0.7)
    assert um["context_before"] == "so" and um["context_after"] == "we went uh,"
    assert um["confidence"] == 0.9 and um["pause_before"] == 0.1
    assert found["counts"] == {"filler": 3, "repeat": 0, "false_start": 0}


def test_you_know_and_like_only_when_set_off():
    plain = find(seq(("I", 0), ("like", 0.05), ("it", 0.05), ("you", 0.05), ("know", 0.05), ("what", 0.05)))
    assert plain["candidates"] == []
    assert any("whisper" in n for n in plain["notes"])  # the empty result explains itself
    set_off = find(
        seq(("well", 0), ("like,", 0.1), ("this", 0.1), ("is", 0.1), ("you", 0.5), ("know", 0.05), ("fine", 0.5))
    )
    assert kinds(set_off) == [("filler", "like,"), ("filler", "you know")]
    assert set_off["candidates"][1]["reason"].endswith("pauses on both sides")


def test_custom_filler_lists_replace_the_defaults():
    words = seq(("so", 0), ("um", 0.1), ("basically", 0.1), ("we", 0.1), ("go", 0.1))
    assert kinds(find(words, fillers=["basically"])) == [("filler", "basically")]
    assert find(words, fillers=[])["candidates"] == []
    assert kinds(find(words, fillers=["we go"])) == [("filler", "we go")]


def test_repeats_words_and_phrases_but_not_emphasis_or_sentence_ends():
    found = find(
        seq(
            ("the", 0), ("the", 0.1), ("cat", 0.1), ("I", 0.1), ("went", 0.05), ("to", 0.05), ("I", 0.1), ("went", 0.05),
            ("to", 0.05), ("town", 0.05), ("very", 0.2), ("very", 0.1), ("good.", 0.1), ("Good.", 0.1), ("no", 0.1),
        )
    )  # fmt: skip
    assert kinds(found) == [("repeat", "the"), ("repeat", "I went to")]
    assert found["candidates"][1]["context_after"] == "I went to"


def test_false_starts_cut_off_word_and_restart():
    found = find(
        seq(("so", 0), ("wh-", 0.05), ("what", 0.1), ("I", 0.3), ("was", 0.05), ("going", 0.05), ("to", 0.05),
            ("I", 0.8), ("was", 0.05), ("thinking", 0.05), ("fine", 0.05))
    )  # fmt: skip
    assert kinds(found) == [("false_start", "wh-"), ("false_start", "I was going to")]
    assert "restarted" in found["candidates"][1]["reason"]


def test_low_probability_words_are_not_flagged_as_speech():
    doc = document_from_words("a_0123456789abcdef", seq(("so", 0), ("um", 0.1), ("we", 0.1), ("uh", 3.0), ("go", 0.1)))
    for s in doc["segments"]:
        for w in s["words"]:
            if w["word"] == "uh":
                w["probability"] = 0.1  # whisper made it up over silence
    assert kinds(speech_cleanup.find_candidates_in(doc)) == [("filler", "um")]
    um = doc["segments"][0]["words"][1]
    um["probability"] = 0.5
    # a middling word inside a stored silence is dropped too
    assert kinds(speech_cleanup.find_candidates_in(doc, silences=[(0.3, 1.0)])) == []
    assert kinds(speech_cleanup.find_candidates_in(doc, min_probability=0.6)) == []


def test_kinds_confidence_and_range_filters_and_bad_settings():
    words = seq(("the", 0), ("the", 0.1), ("um", 0.1), ("we", 0.1), ("go", 0.1))
    assert kinds(find(words, kinds=["filler"])) == [("filler", "um")]
    assert kinds(find(words, min_confidence=0.8)) == [("filler", "um")]
    assert kinds(find(words, start=0.9)) == [("filler", "um")]
    with pytest.raises(transcript_search.TranscriptQueryError):
        find(words, kinds=["nope"])
    with pytest.raises(transcript_search.TranscriptQueryError):
        find(words, min_probability=2)


# --- silences and the one-call cleanup, on both stores ----------------------------------------------------------------

# Words every 2 s from 0, 0.5 s long, with fillers; silences between them as the scan would store.
WORDS = [
    (0.0, 0.5, "hello"), (1.0, 1.5, "um"), (2.0, 2.5, "the"), (3.0, 3.4, "the"), (3.5, 4.0, "here"),
    (9.0, 9.5, "we"), (9.6, 10.0, "go"), (16.0, 16.5, "now"), (17.0, 17.5, "done"),
]  # fmt: skip
SILENCES = [(4.1, 8.9), (10.5, 10.9), (10.1, 15.9)]  # the second is short, the third overlaps it (scan noise)


@pytest.fixture(params=["memory", "local"])
def world(request, tmp_path):
    w = World(request.param, tmp_path)
    a = w.ids["a"]
    asset = assets.get_asset(w.media, a)
    transcribe.save(w.media, asset, document_from_words(a, WORDS))
    w.media.save_cache(asset.path, "silence", {"-35.0": [[s, e] for s, e in SILENCES]})
    timeline_service.create_project(w.store, NAME)
    timeline_service.add_clip(w.store, w.media, NAME, asset=a, in_point=0, out_point=20)
    return w


def doc(*ops):
    return {"schema_version": 1, "project": NAME, "ops": list(ops)}


def main(w):
    return w.store.load_timeline(NAME).tracks[0]


def ranges(w):
    return [(round(c.in_point, 3), round(c.out_point, 3)) for c in main(w).clips]


def refused(w, *ops):
    with pytest.raises(OpsInvalidError) as caught:
        edit_ops.apply_ops(w.media, w.store, doc(*ops))
    return caught.value.report


def test_cut_silences_keeps_a_gap_each_side_dry_run_first(world):
    op = {"op": "cut_silences", "min_silence": 1.0, "keep": 0.25}
    dry = edit_ops.apply_ops(world.media, world.store, doc(op), dry_run=True)
    assert ranges(world) == [(0.0, 20.0)]  # nothing written
    result = edit_ops.apply_ops(world.media, world.store, doc(op))
    detail = result["results"][0]["detail"]
    assert dry["results"][0]["detail"] == detail
    assert ranges(world) == [(0.0, 4.35), (8.65, 10.35), (15.65, 20.0)]
    assert [(c["silence"]["start"], c["silence"]["end"]) for c in detail["cuts"]] == [(4.1, 8.9), (10.1, 15.9)]
    assert detail["output_seconds_saved"] == pytest.approx(4.3 + 5.3)
    assert detail["removed_silences"] == 2
    # the clips follow each other with no hole
    assert [c.start for c in main(world).clips] == pytest.approx([0.0, 4.35, 6.05])
    assert result["duration"] == pytest.approx(20 - 9.6)


def test_cut_silences_threshold_keep_and_one_undo_step(world):
    timeline_service.cut_silences(world.store, world.media, NAME, min_silence=5.5, keep=0.0)
    assert ranges(world) == [(0.0, 10.1), (15.9, 20.0)]
    project, report = timeline_service.cut_silences(world.store, world.media, NAME, min_silence=0.5, keep=0.0)
    assert report["output_seconds_saved"] == pytest.approx(4.8)  # the 10.1..15.9 silence is gone already
    world.store.step_history("timeline", NAME, "undo")
    assert ranges(world) == [(0.0, 10.1), (15.9, 20.0)]
    world.store.step_history("timeline", NAME, "undo")
    assert ranges(world) == [(0.0, 20.0)]
    assert project.revision > 0


def test_cut_silences_stops_short_of_a_word_the_scan_disagrees_with(world):
    a = assets.get_asset(world.media, world.ids["a"])
    world.media.save_cache(a.path, "silence", {"-35.0": [[8.0, 12.0]]})  # "we go" (9.0..10.0) is inside it
    _, report = timeline_service.cut_silences(world.store, world.media, NAME, min_silence=1.0, keep=0.25)
    assert ranges(world) == [(0.0, 8.25), (8.75, 10.25), (11.75, 20.0)]
    assert [w["code"] for w in report["warnings"]] == ["ops.cut_silences.words_in_silence"]


def test_cut_silences_refusals(world):
    a = assets.get_asset(world.media, world.ids["a"])
    assert [e.code for e in refused(world, {"op": "cut_silences", "keep": 3}).errors] == ["ops.field.range"]
    world.media.save_cache(a.path, "silence", {})
    assert [e.code for e in refused(world, {"op": "cut_silences"}).errors] == ["ops.cut_silences.no_scan"]
    ops = [{"op": "add_track", "id": "ov", "kind": "video"}, {"op": "cut_silences", "track": "ov"}]
    assert [e.code for e in refused(world, *ops).errors] == ["ops.cut_words.track_not_magnetic"]


def candidates(world):
    return speech_cleanup.find_candidates(world.media, world.ids["a"])["candidates"]


def test_the_candidates_of_a_stored_transcript(world):
    found = candidates(world)
    assert [(c["kind"], c["text"], c["first_word"]) for c in found] == [("filler", "um", 1), ("repeat", "the", 2)]
    with pytest.raises(transcript_search.TranscriptNotFoundError):
        speech_cleanup.find_candidates(world.media, world.ids["b"])


def test_apply_cleanup_is_one_edit_one_revision_one_undo(world):
    before = world.store.load_timeline(NAME)
    kept = candidates(world)
    dry = speech_cleanup.apply_cleanup(world.media, world.store, NAME, kept, {}, dry_run=True)
    assert world.store.load_timeline(NAME).revision == before.revision
    done = speech_cleanup.apply_cleanup(world.media, world.store, NAME, kept, {"min_silence": 1.0, "keep": 0.25})
    cleanup = done["cleanup"]
    assert cleanup["words"]["removed_words"] == 2
    assert [c["text"] for c in cleanup["words"]["cuts"]] == ["um the"]
    assert cleanup["silences"]["removed_silences"] == 2
    assert cleanup["output_seconds_saved"] == pytest.approx(before.tracks[0].end - done["duration"])
    assert dry["cleanup"]["output_seconds_saved"] == pytest.approx(cleanup["output_seconds_saved"], abs=1.0)
    assert cleanup["output_seconds_saved"] > 9.6 + 0.9
    assert done["revision"] == before.revision + 1
    assert done["applied"] == 2
    world.store.step_history("timeline", NAME, "undo")  # ONE step brings everything back
    assert ranges(world) == [(0.0, 20.0)]


def test_apply_cleanup_with_only_some_kept_and_only_words(world):
    kept = [c for c in candidates(world) if c["kind"] == "repeat"]
    done = speech_cleanup.apply_cleanup(world.media, world.store, NAME, kept, None)
    assert done["cleanup"]["silences"] is None
    assert [c["text"] for c in done["cleanup"]["words"]["cuts"]] == ["the"]
    assert done["applied"] == 1


def test_apply_cleanup_stale_revision_nothing_selected_and_unknown_setting(world):
    kept = candidates(world)
    stale = world.store.load_timeline(NAME).revision
    speech_cleanup.apply_cleanup(world.media, world.store, NAME, kept, None)
    with pytest.raises(RevisionConflictError):
        speech_cleanup.apply_cleanup(world.media, world.store, NAME, kept, {}, base_revision=stale)
    with pytest.raises(transcript_search.TranscriptQueryError):
        speech_cleanup.apply_cleanup(world.media, world.store, NAME, [], None)
    with pytest.raises(transcript_search.TranscriptQueryError):
        speech_cleanup.apply_cleanup(world.media, world.store, NAME, [], {"pad": 1})
    with pytest.raises(OpsInvalidError):  # a refusal of the cut leaves the project as it was
        revision = world.store.load_timeline(NAME).revision
        try:
            speech_cleanup.apply_cleanup(world.media, world.store, NAME, [{"start": 100, "end": 101}], {})
        finally:
            assert world.store.load_timeline(NAME).revision == revision


def test_the_schema_publishes_cut_silences():
    body = edit_ops.schema()["$defs"]["cut_silences"]
    assert body["properties"]["keep"]["default"] == 0.25
    assert body["properties"]["min_silence"]["minimum"] == 0.5
