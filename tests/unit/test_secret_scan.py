"""Secret scanning of on-screen text and transcripts, and the findings sidecar (SPL-173, SPL-174, SPL-177).

Every fake secret is built from fragments at run time, so no test file holds a token-shaped literal that a secret
scanner in CI would flag.
"""

import json

import pytest
from fake_ocr import store_ocr
from fake_signals import make_store

from split_video import assets, secret_scan, transcribe
from split_video.errors import RevisionConflictError

AWS = "AK" + "IA" + "Q7ZK" * 4
GH = "gh" + "p_" + "a1B2c3D4e5" * 4
KEY_VALUE = "q8Zx3Lm9" + "Kp2Wv7Rt"
HEADER = "-----BEGIN " + "RSA PRIVATE" + " KEY-----"
JWT = "ey" + "J" + "hbGciOiJIUzI1" + ".ey" + "J" + "zdWIiOiIxMjM0NTY3" + ".SflKxwRJSMeKKF2QT4fw"
SECRETS = [AWS, GH, KEY_VALUE, JWT]


@pytest.fixture(params=["memory", "local"])
def media(request, tmp_path):
    return make_store(request.param, tmp_path, duration=600.0)


@pytest.fixture
def asset(media):
    return assets.register_path(media, "talk.mp4")


def kinds(text):
    return [h.kind for h in secret_scan.detect_text(text)]


def test_well_known_shapes():
    assert kinds(f"id = {AWS}") == ["aws_access_key_id"]
    assert kinds(f"token {GH}") == ["github_token"]
    assert kinds(HEADER) == ["private_key_header"]
    assert kinds("xo" + "xb-" + "1234567890-abcdefghij") == ["slack_token"]
    assert kinds("sk" + "_live_" + "A1b2C3d4E5f6G7h8") == ["stripe_key"]
    assert kinds("sk" + "-" + "proj-" + "Ab3dEf6hIj9lMn2pQr5t") == ["api_key"]
    assert kinds("Authorization: Bearer " + "abcDEF123456" * 3) == ["bearer_token"]
    assert kinds(JWT) == ["json_web_token"]


def test_assignments_by_name_and_value():
    assert kinds(f"API_KEY={KEY_VALUE}") == ["key_assignment"]
    assert kinds(f'  "stripe_secret": "{KEY_VALUE}",') == ["key_assignment"]
    assert kinds(f"DB_PASSWORD = {KEY_VALUE}") == ["password_assignment"]
    assert kinds(f"STRIPE_SECRET_KEY={KEY_VALUE}") == ["key_assignment"]


def test_a_value_inside_a_known_shape_is_reported_once_as_that_shape():
    assert kinds(f"GITHUB_TOKEN={GH}") == ["github_token"]


@pytest.mark.parametrize(
    "line",
    [
        "API_KEY=your-api-key-here",
        "API_KEY=${API_KEY_FROM_VAULT}",
        "password = input('password: ')",
        "token = os.environ['TOKEN']",
        "PASSWORD=aaaaaaaaaaaa",
        "API_KEY=********",
        "secret: short",
        "the token budget is large",
        "key = value_of_something_plain",
        "def get_token(self, user):",
    ],
)
def test_ordinary_code_is_not_flagged(line):
    assert kinds(line) == []


def test_the_preview_is_masked_and_the_fingerprint_is_stable():
    (hit,) = secret_scan.detect_text(f"API_KEY={KEY_VALUE}")
    assert hit.preview == "API_KEY=" + KEY_VALUE[:2] + "********"
    assert KEY_VALUE not in hit.preview and hit.length == len(KEY_VALUE)
    assert hit.fingerprint == secret_scan.fingerprint(KEY_VALUE) and len(hit.fingerprint) == 12
    (short,) = secret_scan.detect_text("PASSWORD=Ab3dEf6h")
    assert short.preview == "PASSWORD=********"  # under 10 characters: nothing of it is shown
    (header,) = secret_scan.detect_text(HEADER)
    assert header.preview == HEADER  # a public marker


def screens(*items):
    return list(items)


def test_screen_scan_spans_the_states_and_merges_a_secret_that_stays(media, asset):
    store_ocr(
        media,
        asset,
        screens(
            (0.0, "$ ls"),
            (30.0, f"$ cat .env\nAPI_KEY={KEY_VALUE}\nPORT=8080"),
            (60.0, f"$ cat .env\nAPI_KEY={KEY_VALUE}\nPORT=8080\n$ echo done"),
            (90.0, "$ clear"),
        ),
        duration=120.0,
    )
    doc = secret_scan.scan(media, asset.id, ["screen"])
    (f,) = doc["findings"]
    assert (f["source"], f["kind"], f["status"]) == ("screen", "key_assignment", "flagged")
    assert (f["start"], f["end"], f["earliest_start"], f["frame_time"], f["line"]) == (30.0, 90.0, 0.0, 30.0, 1)
    assert doc["sources"] == {"screen": "scanned"} and doc["revision"] == 1
    assert f["id"].startswith("f_")


def test_the_secret_is_never_stored(media, asset):
    store_ocr(media, asset, [(0.0, f"{HEADER}\nAPI_KEY={KEY_VALUE}\n{AWS}\n{GH}")], duration=60.0)
    transcribe.save(media, asset, _transcript(["the", "token", "is", GH]))
    secret_scan.scan(media, asset.id)
    stored = json.dumps(media.load_cache(asset.path, secret_scan.CACHE_NAME))
    for secret in SECRETS:
        assert secret not in stored
    assert "Q7ZKQ7ZK" not in stored and KEY_VALUE[2:] not in stored


def _transcript(words, *, step=0.5):
    stored = [
        {"start": round(i * step, 3), "end": round(i * step + 0.3, 3), "word": " " + w, "probability": 0.9}
        for i, w in enumerate(words)
    ]
    return {
        "version": transcribe.VERSION,
        "asset": "",
        "model": "base.en",
        "language": "en",
        "language_probability": 1.0,
        "duration": 600.0,
        "vad": True,
        "segments": [{"start": 0.0, "end": stored[-1]["end"], "text": " ".join(words), "words": stored}],
    }


def _save_speech(media, asset, words):
    document = _transcript(words)
    document["asset"] = asset.id
    transcribe.save(media, asset, document)


def test_a_spoken_run_of_characters_is_found(media, asset):
    _save_speech(
        media, asset, ["so", "my", "thing", "is", "a", "k", "i", "a", "7", "q", "two", "z", "nine", "ok", "done"]
    )
    doc = secret_scan.scan(media, asset.id, ["speech"])
    (f,) = doc["findings"]
    assert f["kind"] == "spoken_character_run" and f["source"] == "speech"
    assert (f["start"], f["end"]) == (2.0, 6.3) and f["length"] == 9
    assert f["frame_time"] is None and f["line"] is None and f["earliest_start"] == f["start"]
    assert f["preview"] == "********"
    assert doc["sources"] == {"speech": "scanned"}


def test_a_cue_lowers_the_bar_and_plain_speech_is_quiet(media, asset):
    _save_speech(media, asset, ["the", "password", "is", "four", "two", "seven", "nine", "thanks"])
    (f,) = secret_scan.scan(media, asset.id, ["speech"])["findings"]
    assert f["kind"] == "spoken_secret_after_cue" and f["length"] == 4
    _save_speech(media, asset, ["we", "ran", "two", "tests", "and", "one", "failed", "in", "a", "minute"])
    assert secret_scan.scan(media, asset.id, ["speech"])["findings"] == []


def test_a_long_word_after_a_cue_and_a_token_the_transcript_wrote_out(media, asset):
    _save_speech(media, asset, ["my", "password", "is", "hunter2" + "abcd", "and", "the", "key", AWS])
    kinds_found = sorted(f["kind"] for f in secret_scan.scan(media, asset.id, ["speech"])["findings"])
    assert kinds_found == ["aws_access_key_id", "spoken_secret_after_cue"]


def test_the_screen_and_speech_findings_share_one_shape(media, asset):
    store_ocr(media, asset, [(0.0, f"API_KEY={KEY_VALUE}")], duration=60.0)
    _save_speech(media, asset, ["a", "b", "c", "d", "1", "2", "3", "4"])
    doc = secret_scan.scan(media, asset.id)
    assert len(doc["findings"]) == 2
    assert {tuple(sorted(f)) for f in doc["findings"]} == {tuple(sorted(doc["findings"][0]))}
    assert doc["sources"] == {"screen": "scanned", "speech": "scanned"}


def test_missing_sources_are_reported_and_left_alone(media, asset):
    doc = secret_scan.scan(media, asset.id)
    assert doc["sources"] == {"screen": "no_ocr", "speech": "no_transcript"} and doc["findings"] == []
    with pytest.raises(secret_scan.SecretScanError):
        secret_scan.scan(media, asset.id, ["video"])
    with pytest.raises(secret_scan.SecretScanError):
        secret_scan.scan(media, asset.id, [])


def test_review_decisions_survive_a_rescan_and_confirmed_ones_outlive_their_detection(media, asset):
    store_ocr(media, asset, [(0.0, f"API_KEY={KEY_VALUE}\nPASSWORD={KEY_VALUE}")], duration=60.0)
    first = secret_scan.scan(media, asset.id)["findings"]
    assert len(first) == 2
    keep, gone = first[0]["id"], first[1]["id"]
    secret_scan.review(media, asset.id, [keep], "confirmed")
    secret_scan.review(media, asset.id, [gone], "dismissed")
    assert secret_scan.load(media, asset.id, status="dismissed")["findings"][0]["id"] == gone
    again = secret_scan.scan(media, asset.id)
    assert {f["id"]: f["status"] for f in again["findings"]} == {keep: "confirmed", gone: "dismissed"}
    store_ocr(media, asset, [(0.0, "nothing here")], duration=60.0)
    after = secret_scan.scan(media, asset.id)["findings"]
    assert [(f["id"], f["status"]) for f in after] == [(keep, "confirmed")]


def test_review_is_all_or_nothing_and_revisioned(media, asset):
    store_ocr(media, asset, [(0.0, f"API_KEY={KEY_VALUE}")], duration=60.0)
    doc = secret_scan.scan(media, asset.id)
    fid = doc["findings"][0]["id"]
    with pytest.raises(secret_scan.SecretScanError):
        secret_scan.review(media, asset.id, [fid, "f_nope"], "confirmed")
    with pytest.raises(secret_scan.SecretScanError):
        secret_scan.review(media, asset.id, [fid], "maybe")
    with pytest.raises(secret_scan.SecretScanError):
        secret_scan.load(media, asset.id, status="maybe")
    assert secret_scan.load(media, asset.id)["revision"] == 1
    with pytest.raises(RevisionConflictError):
        secret_scan.review(media, asset.id, [fid], "confirmed", base_revision=0)
    ok = secret_scan.review(media, asset.id, [fid], "confirmed", base_revision=1)
    assert ok["revision"] == 2 and ok["findings"][0]["status"] == "confirmed"
    with pytest.raises(RevisionConflictError):
        secret_scan.scan(media, asset.id, base_revision=1)


def test_nothing_is_stored_before_a_scan(media, asset):
    assert secret_scan.load(media, asset.id) == {
        "version": 1,
        "revision": 0,
        "asset": asset.id,
        "sources": {},
        "findings": [],
    }
