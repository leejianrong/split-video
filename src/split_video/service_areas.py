"""Where the service keeps its own objects inside a user's prefix (hosted mode).

Upload state, uploads held by a failed content scan (SPL-233) and deleted projects' and assets' files (SPL-244) live next
to the user's media but are not theirs to read back: the media route, the download route and the asset register refuse an
id in these areas, the export leaves them out, and the library never lists them (dot directories are hidden).
"""

from __future__ import annotations

UPLOAD_STATE_DIR = ".split-video-uploads"
QUARANTINE_DIR = ".split-video-quarantine"
TRASH_DIR = ".split-video-trash"
AREAS = (UPLOAD_STATE_DIR, QUARANTINE_DIR, TRASH_DIR)


def is_service_area(media_id: str) -> bool:
    return media_id.lstrip("/").split("/", 1)[0] in AREAS
