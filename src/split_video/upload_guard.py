"""What may start, continue and finish an upload before the store takes it: the takedown blocklist and the storage quota
(SPL-215, SPL-242) and global capacity (SPL-243). A hosted media store carries one as `upload_guard`; `resumable_upload.py` asks it at each step and a
store without one (local files, tests) is unrestricted. Each refusal is an `ImportError_` with a catalogue code, so the
HTTP route, CLI and MCP tools answer it the way they answer every other upload refusal.
"""

from __future__ import annotations

from split_video.admission import UploadAdmission
from split_video.blocklist import Blocklist
from split_video.content_scanner import ContentScanner, ScanResult
from split_video.media_import import ImportError_
from split_video.media_store import MediaStore
from split_video.quarantine import InMemoryQuarantine, Quarantine
from split_video.quota import StorageQuota


class UploadBlocked(ImportError_):
    def __init__(self) -> None:
        super().__init__("this file cannot be uploaded to this service", "upload.blocked")


class UploadGuard:
    def __init__(
        self,
        quota: StorageQuota | None = None,
        blocklist: Blocklist | None = None,
        admission: UploadAdmission | None = None,
        scanner: ContentScanner | None = None,
        quarantine: Quarantine | None = None,
    ) -> None:
        self.quota = quota
        self.blocklist = blocklist
        self.admission = admission
        self.scanner = scanner
        self.quarantine = quarantine if quarantine is not None else InMemoryQuarantine()

    def check_hash(self, sha256: str) -> None:
        if self.blocklist is not None and self.blocklist.is_blocked(sha256):
            raise UploadBlocked

    def scan(self, path: str) -> ScanResult | None:
        """Run the content scanner on the staged file (SPL-233); None when the store has no scanner."""
        return None if self.scanner is None else self.scanner.scan(path)

    def check_capacity(self) -> None:
        """Refuse (503 `capacity.full`) while the whole service is too full for a new upload (`admission.py`)."""
        if self.admission is not None:
            self.admission.check()

    def check_room(self, media: MediaStore, size: int, exclude_upload: str | None = None) -> None:
        if self.quota is not None:
            self.quota.check(media, size, exclude_upload)
