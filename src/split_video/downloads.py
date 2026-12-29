"""Download links for finished renders and exports (SPL-226): bytes go from the object store to the agent, never through
the API or a tool call.

`link` turns a media id into a short-lived presigned GET (`PresigningMediaStore`) that carries the file name in a
`Content-Disposition`, so a client saving the URL's body names the file properly. `media_id_of_job` finds the file a
finished job wrote. HTTP (`GET /api/v1/downloads`), MCP (`get_download_url`) and the CLI (`download-url`) return exactly
the dict built here. A workspace of local files has no such URL (`download.unsupported_backend`): the file is already on
the agent's disk.
"""

from __future__ import annotations

import mimetypes
import posixpath
import re
import time
import urllib.parse
from typing import Any

from split_video.jobs import JobInfo
from split_video.media_store import MediaError, MediaNotFoundError, MediaStore, PresigningMediaStore
from split_video.service_areas import is_service_area

DEFAULT_SECONDS = 900  # 15 minutes: long enough to start a large download, short enough that a leaked URL dies
MAX_SECONDS = 3600
FALLBACK_NAME = "download"
_UNSAFE = re.compile(r'[\x00-\x1f\x7f/\\"]')


class DownloadError(MediaError):
    """A download that cannot be offered; `error_code` is the catalogue code (docs/errors.md)."""

    def __init__(self, message: str, error_code: str, **details: Any) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.details = details


def clean_filename(name: str | None, media_name: str) -> str:
    """The file name to save as: `name` if given, else the stored file's own name; never a path, quote or control char."""

    def tidy(text: str) -> str:
        cleaned = _UNSAFE.sub("_", posixpath.basename(text.replace("\\", "/")).strip()).strip(". ")[:200]
        return cleaned if cleaned.strip("_") else ""  # nothing but replaced characters is no name

    return tidy(name or "") or tidy(media_name) or FALLBACK_NAME


def disposition(filename: str) -> str:
    """`Content-Disposition: attachment` with an ASCII fallback and the exact name (RFC 6266 / 5987)."""
    ascii_name = _UNSAFE.sub("_", filename.encode("ascii", "replace").decode().replace("?", "_"))
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{urllib.parse.quote(filename, safe='')}"


def media_id_of_job(media: MediaStore, info: JobInfo) -> str:
    """The media id of the file a finished job wrote: its result's `media_id`, else its `output` (a render's file name)."""
    if info.state != "done":
        raise DownloadError(
            f"job {info.id} is {info.state}, not done: there is no file yet",
            "download.not_ready",
            job_id=info.id,
            state=info.state,
        )
    result = info.result if isinstance(info.result, dict) else {}
    for key in ("media_id", "output"):
        candidate = result.get(key)
        if isinstance(candidate, str) and candidate and media.is_file(candidate):
            return candidate
    raise DownloadError(f"job {info.id} finished without an output file", "download.not_found", job_id=info.id)


def link(
    media: MediaStore, media_id: str, filename: str | None = None, expires_in: int = DEFAULT_SECONDS
) -> dict[str, Any]:
    """A presigned GET for the file `media_id`, saved as `filename` (default: its own name)."""
    if not 1 <= expires_in <= MAX_SECONDS:
        raise ValueError(f"expires_in must be between 1 and {MAX_SECONDS} seconds")
    media_id = media.resolve(media_id)
    if is_service_area(media_id) or not media.is_file(media_id):
        raise DownloadError(f"no file at {media_id!r}", "download.not_found", media_id=media_id)
    if not isinstance(media, PresigningMediaStore):
        raise DownloadError(
            "this workspace is on local files: the file is already on disk",
            "download.unsupported_backend",
            media_id=media_id,
            path=media.display_path(media_id),
        )
    name = clean_filename(filename, media.name(media_id))
    content_type = mimetypes.guess_type(name)[0] or mimetypes.guess_type(media.name(media_id))[0]
    content_type = content_type or "application/octet-stream"
    try:
        signed = media.presign_get(
            media_id, expires_in, content_type=content_type, content_disposition=disposition(name)
        )
        size = media.stat(media_id).size
    except MediaNotFoundError:
        raise DownloadError(f"no file at {media_id!r}", "download.not_found", media_id=media_id) from None
    return {
        "media_id": media_id,
        "filename": name,
        "size": size,
        "content_type": content_type,
        "method": signed.method,
        "url": signed.url,
        "headers": signed.headers,
        "expires_in": signed.expires_in,
        "expires_at": round(time.time() + signed.expires_in, 3),
    }
