"""Resumable upload in parts, straight to the object store, with content-hash dedup (SPL-214).

The browser, CLI and MCP all start an upload, ask for presigned part URLs, PUT the parts directly to the object store
(never through the API, so the tunnel's body limit and the server's bandwidth are not in the way), and complete it.
This module holds the rules; the three front doors only carry its JSON (`UploadOut` in `editor/uploads.py`, `upload`
in the CLI, the `*_upload` MCP tools) and return exactly the dicts built here.

    start(media, name, size, sha256)      -> {"status": "uploading", "part_size", "part_count", ...} or, when this
                                             file was uploaded before, {"status": "complete", "deduplicated": true}
    status(media, upload_id)              -> the same, with `parts_uploaded`: what to send again after a failure
    part_urls(media, upload_id, [1, 2])   -> one presigned PUT per part; each part has exactly its size
    complete(media, upload_id)            -> joins the parts, verifies size, SHA-256 and the caps, then it is `media_id`
    abort(media, upload_id)               -> drops the parts

Limits (docs/hosted/capacity-model.md): 10 GB, 6 hours, 4096 px wide and high, 60 fps. The size is enforced when the
upload is started and again on every part (a URL signs its exact length) and on completion. Duration, size and frame
rate are only known from the file, so they are checked on completion, after `upload_validation.validate` (text and
playlist refusal, container and codec allow-list; SPL-238) with the same probe, then the content scan (SPL-233) when the
store's guard has a scanner. A file that fails a check is deleted: a rejected upload leaves no stored object, except a
scan match, which is held in the quarantine area for the operator (`quarantine.py`) and never served.

State lives in the store, next to the media, as `.split-video-uploads/<upload_id>.json`, so any server replica can
continue an upload and nothing is kept in memory. The dedup index is `.split-video-uploads/by-hash/<sha256>.json`;
a store belongs to one user, so it never shows one user that another has a file. Abandoned uploads are removed by an
object-store lifecycle rule ("abort incomplete multipart uploads after 24 h", docs/hosted/storage-backends.md).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import secrets
import shutil
import time
from typing import Any

from split_video import media_import, upload_validation
from split_video.content_scanner import ScanResult
from split_video.ffmpeg import MediaInfo, ProbeError
from split_video.identity import acting_principal
from split_video.media_import import ImportError_ as UploadError
from split_video.media_store import (
    MediaNotFoundError,
    MediaStore,
    MultipartMediaStore,
    PresignedRequest,
    UploadedPart,
)
from split_video.quarantine import QUARANTINE_DIR, QuarantineEntry
from split_video.service_areas import UPLOAD_STATE_DIR

MAX_BYTES = 10 * 1024**3
MAX_DURATION_SECONDS = 6 * 3600
MAX_WIDTH = 4096
MAX_HEIGHT = 4096
MAX_FPS = 60.0
PART_SIZE = 64 * 1024 * 1024  # below the ~100 MB body limit of a Cloudflare proxy; S3's minimum part is 5 MiB
MAX_PARTS = 10_000  # S3's limit; never reached with 10 GB in 64 MiB parts (160)
URL_SECONDS = 3600
LIMITS = {
    "max_bytes": MAX_BYTES,
    "max_duration_seconds": MAX_DURATION_SECONDS,
    "max_width": MAX_WIDTH,
    "max_height": MAX_HEIGHT,
    "max_fps": MAX_FPS,
}
STATE_DIR = UPLOAD_STATE_DIR
_SHA256 = re.compile(r"[0-9a-f]{64}")
_HASH_CHUNK = 8 * 1024 * 1024


def _fail(message: str, code: str, **details: object) -> UploadError:
    return UploadError(message, code, **details)


def _guard(media: MediaStore) -> Any:
    """The store's `UploadGuard` (blocklist, quota; `upload_guard.py`), or None for a store without one."""
    return getattr(media, "upload_guard", None)


def _multipart(media: MediaStore) -> MultipartMediaStore:
    if not isinstance(media, MultipartMediaStore):
        raise _fail(
            "resumable upload needs an object-store backend; this workspace is on local files",
            "upload.unsupported_backend",
        )
    return media


# --- the state files ---------------------------------------------------------------------------------------


def _session_id(upload_id: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", upload_id):
        raise _fail(f"no upload {upload_id!r}", "upload.not_found", upload_id=upload_id)
    return f"{STATE_DIR}/{upload_id}.json"


def _read(media: MediaStore, media_id: str) -> dict[str, Any] | None:
    try:
        with media.open_read(media_id) as f:
            data = json.loads(f.read())
    except (MediaNotFoundError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write(media: MediaStore, media_id: str, data: dict[str, Any]) -> None:
    media.write_bytes(media_id, json.dumps(data, separators=(",", ":")).encode())


def _load(media: MediaStore, upload_id: str) -> dict[str, Any]:
    session = _read(media, _session_id(upload_id))
    if session is None:
        raise _fail(f"no upload {upload_id!r}", "upload.not_found", upload_id=upload_id)
    return session


# --- the JSON every front door returns ---------------------------------------------------------------------


def _part_size(session: dict[str, Any], number: int) -> int:
    if number < session["part_count"]:
        return int(session["part_size"])
    return int(session["size"]) - int(session["part_size"]) * (session["part_count"] - 1)


def _out(
    session: dict[str, Any], parts: list[UploadedPart] | None = None, *, deduplicated: bool = False
) -> dict[str, Any]:
    return {
        "upload_id": session["upload_id"],
        "status": session["status"],
        "name": session["name"],
        "media_id": session["media_id"],
        "size": session["size"],
        "sha256": session["sha256"],
        "part_size": session["part_size"],
        "part_count": session["part_count"],
        "parts_uploaded": [{"part_number": p.number, "size": p.size} for p in parts or []],
        "deduplicated": deduplicated,
        "limits": LIMITS,
    }


def _part_out(request: PresignedRequest, number: int, size: int) -> dict[str, Any]:
    return {
        "part_number": number,
        "size": size,
        "method": request.method,
        "url": request.url,
        "headers": request.headers,
        "expires_in": request.expires_in,
    }


# --- the steps ---------------------------------------------------------------------------------------------


def start(media: MediaStore, name: str, size: int, sha256: str, folder: str = "") -> dict[str, Any]:
    """Begin an upload of a file called `name` of `size` bytes whose SHA-256 is `sha256`, or answer at once that this
    exact file is already stored (`status` "complete", `deduplicated` true: nothing to send)."""
    store = _multipart(media)
    clean = media_import.clean_name(name)
    if size <= 0:
        raise _fail("the upload is empty", "upload.empty")
    if size > MAX_BYTES:
        raise _fail(
            f"the file is {size} bytes; the limit is {MAX_BYTES} ({MAX_BYTES // 1024**3} GB)",
            "upload.too_large",
            size=size,
            max_bytes=MAX_BYTES,
        )
    sha256 = sha256.strip().lower()
    if not _SHA256.fullmatch(sha256):
        raise _fail("sha256 must be 64 hexadecimal characters", "upload.invalid_hash")

    guard = _guard(media)
    if guard is not None:
        guard.check_hash(sha256)
    known = _read(media, f"{STATE_DIR}/by-hash/{sha256}.json")
    if known and media.is_file(known.get("media_id", "")) and media.stat(known["media_id"]).size == size:
        return _out({**known, "status": "complete"}, deduplicated=True)
    if guard is not None:  # a deduplicated file stores nothing, so only a new one needs room
        guard.check_room(media, size)
        guard.check_capacity()

    media_id = media_import.free_id(media, folder, clean)
    upload_id = secrets.token_urlsafe(18)
    count = math.ceil(size / PART_SIZE)
    session = {
        "upload_id": upload_id,
        "status": "uploading",
        "name": clean,
        "media_id": media_id,
        "size": size,
        "sha256": sha256,
        "part_size": PART_SIZE,
        "part_count": count,
        "token": store.multipart_create(media_id),
        "created": int(time.time()),
    }
    _write(media, _session_id(upload_id), session)
    return _out(session)


def status(media: MediaStore, upload_id: str) -> dict[str, Any]:
    """Where an upload stands, with the parts the store already has (send the others again to resume)."""
    store = _multipart(media)
    session = _load(media, upload_id)
    if session["status"] != "uploading":
        return _out(session, deduplicated=bool(session.get("deduplicated")))
    return _out(session, _stored_parts(store, session))


def _stored_parts(store: MultipartMediaStore, session: dict[str, Any]) -> list[UploadedPart]:
    try:
        return store.multipart_parts(session["media_id"], session["token"])
    except MediaNotFoundError:
        return []


def part_urls(media: MediaStore, upload_id: str, part_numbers: list[int]) -> dict[str, Any]:
    """Presigned PUT requests for the given parts (1-based). Each URL accepts exactly that part's size."""
    store = _multipart(media)
    session = _load(media, upload_id)
    if session["status"] != "uploading":
        raise _fail(f"upload {upload_id!r} is {session['status']}", "upload.not_active", status=session["status"])
    guard = _guard(media)
    if guard is not None:
        guard.check_room(media, int(session["size"]), upload_id)
    if not part_numbers:
        raise _fail("ask for at least one part", "upload.invalid_part", part_count=session["part_count"])
    bad = [n for n in part_numbers if not 1 <= n <= session["part_count"]]
    if bad:
        raise _fail(
            f"part numbers must be between 1 and {session['part_count']}: {bad}",
            "upload.invalid_part",
            part_count=session["part_count"],
        )
    parts = []
    for number in sorted(set(part_numbers)):
        size = _part_size(session, number)
        request = store.multipart_part_url(session["media_id"], session["token"], number, size, URL_SECONDS)
        parts.append(_part_out(request, number, size))
    return {"upload_id": upload_id, "parts": parts}


def _sha256_of(path: Any) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(_HASH_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _by_media_id(media_id: str) -> str:
    return f"{STATE_DIR}/by-media/{hashlib.sha256(media_id.encode()).hexdigest()}.json"


def hash_of(media: MediaStore, media_id: str) -> str | None:
    """The SHA-256 an accepted upload of `media_id` was announced with (from the index written at completion), or None."""
    record = _read(media, _by_media_id(media_id))
    return str(record["sha256"]) if record and isinstance(record.get("sha256"), str) else None


def _hold(media: MediaStore, guard: Any, session: dict[str, Any], path: Any, scan: ScanResult) -> None:
    """Copy the scanned file to the quarantine area and record it for the operator (SPL-233, `quarantine.py`)."""
    held_id = f"{QUARANTINE_DIR}/{session['upload_id']}/{session['name']}"
    with media.write_local(held_id) as target:
        shutil.copyfile(path, target)
    who = acting_principal()
    guard.quarantine.add(
        QuarantineEntry(
            session["upload_id"], who.id if who else "", session["name"], held_id, session["sha256"],
            int(session["size"]), scan.scanner, scan.detail, scan.at or time.time(),
        )
    )  # fmt: skip


def check_caps(info: MediaInfo) -> None:
    """Refuse media over the beta limits (docs/hosted/capacity-model.md)."""
    if info.duration <= 0:
        raise _fail("the file has no duration", "media.unreadable")
    for key, limit, value in (
        ("max_duration_seconds", MAX_DURATION_SECONDS, info.duration),
        ("max_width", MAX_WIDTH, info.width or 0),
        ("max_height", MAX_HEIGHT, info.height or 0),
        ("max_fps", MAX_FPS, info.fps or 0.0),
    ):
        if value > limit + (0.5 if key == "max_fps" else 0):  # an average rate of 60000/1001 etc. is not over 60
            raise _fail(
                f"the file is over the {key.removeprefix('max_').replace('_', ' ')} limit ({value:g} > {limit:g})",
                "upload.limit_exceeded",
                limit=key,
                max=limit,
                value=value,
            )


def complete(media: MediaStore, upload_id: str) -> dict[str, Any]:
    """Join the parts and accept the file: every part present with its exact size, the whole file's SHA-256 equal to the
    one given at the start, readable media within the caps. Otherwise the file is deleted and the upload is over.
    Calling it again on a finished upload returns the same answer."""
    store = _multipart(media)
    session = _load(media, upload_id)
    if session["status"] == "complete":
        return _out(session, deduplicated=bool(session.get("deduplicated")))
    if session["status"] != "uploading":
        raise _fail(f"upload {upload_id!r} is {session['status']}", "upload.not_active", status=session["status"])

    stored = {p.number: p for p in _stored_parts(store, session)}
    missing = [n for n in range(1, session["part_count"] + 1) if n not in stored]
    wrong = [n for n, p in stored.items() if n <= session["part_count"] and p.size != _part_size(session, n)]
    if missing or wrong or len(stored) > session["part_count"]:
        raise _fail(
            f"the upload is not complete: {len(missing)} part(s) missing, {len(wrong)} the wrong size",
            "upload.incomplete",
            missing=missing[:100],
            wrong_size=wrong[:100],
            part_count=session["part_count"],
        )

    guard = _guard(media)
    if guard is not None:
        guard.check_room(media, int(session["size"]), upload_id)
    media_id = session["media_id"]
    store.multipart_complete(media_id, session["token"], [stored[n] for n in sorted(stored)])
    scan: ScanResult | None = None
    try:
        with media.local_path(media_id) as path:
            digest = _sha256_of(path)
            if digest != session["sha256"]:
                raise _fail(
                    "the stored file does not match the sha256 given at the start",
                    "upload.checksum_mismatch",
                    expected=session["sha256"],
                    actual=digest,
                )
            check_caps(upload_validation.validate(path))
            if guard is not None:
                guard.check_hash(digest)
                scan = guard.scan(path)
            if scan is not None and scan.verdict == "infected":
                _hold(media, guard, session, path, scan)
                raise _fail(
                    "the file was held back by the content scan and is not available",
                    "upload.quarantined",
                    scanner=scan.scanner,
                )
            if scan is not None and scan.verdict == "error":
                raise _fail(
                    "the content scan could not run; try the upload again later",
                    "upload.scan_unavailable",
                    scanner=scan.scanner,
                )
    except ProbeError as exc:
        _discard(media, session)
        raise _fail(str(exc), "media.unreadable") from None
    except BaseException:
        _discard(media, session)
        raise
    done = {**session, "status": "complete", "token": None, **({"scan": scan.to_dict()} if scan else {})}
    _write(media, _session_id(upload_id), done)
    _write(media, f"{STATE_DIR}/by-hash/{session['sha256']}.json", done)
    _write(media, _by_media_id(media_id), {"media_id": media_id, "sha256": session["sha256"]})
    return _out(done)


def _discard(media: MediaStore, session: dict[str, Any]) -> None:
    media.delete(session["media_id"])
    media.delete(_session_id(session["upload_id"]))


def abort(media: MediaStore, upload_id: str) -> dict[str, Any]:
    """Drop an unfinished upload and its stored parts. A finished upload is not undone (delete the media instead)."""
    store = _multipart(media)
    session = _load(media, upload_id)
    if session["status"] == "complete":
        raise _fail(f"upload {upload_id!r} is already complete", "upload.not_active", status="complete")
    if session["status"] == "uploading":
        store.multipart_abort(session["media_id"], session["token"])
    media.delete(_session_id(upload_id))
    return _out({**session, "status": "aborted", "token": None})
