"""`MediaStore` on an S3-compatible object store (hosted mode; see docs/hosted/storage-backends.md).

Every media id maps to one object key, `<prefix><id>`, where the prefix is the tenant's part of the bucket (a hosted
deployment gives each user their own, so ownership is a property of the store a principal is handed, not of a route).
Ids keep the shape the interface documents (relative, POSIX, opaque to callers); directories are the implicit
"folders" of S3 keys. Everything the local store keeps beside a video (derived caches, the asset table) is stored as
ordinary objects under the same names, so a bucket can be synced to a local root and back.

What S3 adds beyond the `MediaStore` interface is on `PresigningMediaStore`: short-lived presigned GET and PUT URLs,
so a browser or agent moves bytes straight to and from the object store and never through the API. Range reads work
on those URLs (S3 honours `Range`), and `open_read` is itself a seekable stream built from ranged GETs, so the editor
serves a video without downloading it.

Where ffmpeg needs a real file (`local_path`, `write_local`, `probe`), the object is downloaded to, or uploaded from,
scratch space. `probe` downloads too: probing the URL instead is part of the upload validation gate (SPL-238).

boto3 is the optional `hosted` extra and is imported when a store is built, not when this module is.
"""

from __future__ import annotations

import io
import json
import os
import posixpath
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

from split_video.ffmpeg import MediaInfo, probe_media
from split_video.local_media_store import ASSET_TABLE_NAME, CACHE_DIR_NAME
from split_video.media_store import (
    MEDIA_EXTENSIONS,
    BrowseEntry,
    BrowseListing,
    MediaNotFoundError,
    MediaOutsideRootError,
    MediaStat,
    PresignedRequest,
    StoredObject,
    UploadedPart,
)

DEFAULT_PRESIGN_SECONDS = 900  # the threat model's 15 minutes
MAX_PRESIGN_SECONDS = 3600
_NOT_FOUND_CODES = {"404", "NoSuchKey", "NotFound", "NoSuchBucket"}
_READ_BUFFER = 1024 * 1024  # a ranged GET per megabyte, so a seek-heavy player is not one request per read


def _require_boto3() -> Any:
    try:
        import boto3
    except ImportError:
        raise RuntimeError("the S3 media store needs the hosted extra: pip install 'split-video[hosted]'") from None
    return boto3


def tenant_prefix(base: str, tenant: str) -> str:
    """The part of the bucket one tenant owns: the deployment's `SPLIT_VIDEO_S3_PREFIX`, then the tenant id."""
    return "/".join(part for part in (base.strip("/"), tenant) if part) + ("/" if tenant else "")


@dataclass(frozen=True)
class S3Config:
    """Where the bucket is. Credentials are never fields here: boto3 finds them itself.

    `from_env` reads `SPLIT_VIDEO_S3_BUCKET` (required), `SPLIT_VIDEO_S3_ENDPOINT_URL` (Ceph, Garage and other
    non-AWS stores), `SPLIT_VIDEO_S3_REGION`, `SPLIT_VIDEO_S3_PREFIX` and `SPLIT_VIDEO_S3_ADDRESSING`
    (`path` or `virtual`). The access key pair comes from `SPLIT_VIDEO_S3_ACCESS_KEY_ID` and
    `SPLIT_VIDEO_S3_SECRET_ACCESS_KEY`, else the standard `AWS_*` variables or whatever boto3's own chain finds."""

    bucket: str
    endpoint_url: str | None = None
    region: str = "us-east-1"
    prefix: str = ""
    path_style: bool = True
    access_key_id: str | None = field(default=None, repr=False)
    secret_access_key: str | None = field(default=None, repr=False)

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> S3Config:
        env = dict(os.environ) if env is None else env
        bucket = env.get("SPLIT_VIDEO_S3_BUCKET")
        if not bucket:
            raise RuntimeError("SPLIT_VIDEO_S3_BUCKET is not set")
        return cls(
            bucket=bucket,
            endpoint_url=env.get("SPLIT_VIDEO_S3_ENDPOINT_URL") or None,
            region=env.get("SPLIT_VIDEO_S3_REGION") or "us-east-1",
            prefix=env.get("SPLIT_VIDEO_S3_PREFIX", ""),
            path_style=env.get("SPLIT_VIDEO_S3_ADDRESSING", "path") != "virtual",
            access_key_id=env.get("SPLIT_VIDEO_S3_ACCESS_KEY_ID") or None,
            secret_access_key=env.get("SPLIT_VIDEO_S3_SECRET_ACCESS_KEY") or None,
        )

    def client(self) -> Any:
        _require_boto3()
        import boto3
        from botocore.config import Config

        return boto3.client(
            "s3",
            endpoint_url=self.endpoint_url,
            region_name=self.region,
            aws_access_key_id=self.access_key_id,
            aws_secret_access_key=self.secret_access_key,
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path" if self.path_style else "virtual"},
                retries={"max_attempts": 5, "mode": "standard"},
                # boto3 1.36+ adds CRC checksums to every request by default; only AWS and a few servers understand
                # them (Ceph, Garage, SeaweedFS and others answer BadDigest). Ask for them only where required.
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
                connect_timeout=10,
                read_timeout=60,
            ),
        )


def _error_code(exc: Exception) -> str:
    from botocore.exceptions import ClientError

    return str(exc.response.get("Error", {}).get("Code")) if isinstance(exc, ClientError) else ""


def _is_not_found(exc: Exception) -> bool:
    return _error_code(exc) in _NOT_FOUND_CODES


class _RangeReader(io.RawIOBase):
    """A seekable read-only stream of one object, fetched with ranged GETs."""

    def __init__(self, client: Any, bucket: str, key: str, size: int) -> None:
        self._client, self._bucket, self._key, self._size = client, bucket, key, size
        self._pos = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        base = {io.SEEK_SET: 0, io.SEEK_CUR: self._pos, io.SEEK_END: self._size}[whence]
        self._pos = max(0, base + offset)
        return self._pos

    def readinto(self, buffer: Any) -> int:
        want = min(len(buffer), self._size - self._pos)
        if want <= 0:
            return 0
        response = self._client.get_object(
            Bucket=self._bucket, Key=self._key, Range=f"bytes={self._pos}-{self._pos + want - 1}"
        )
        data = response["Body"].read()
        buffer[: len(data)] = data
        self._pos += len(data)
        return len(data)


class S3MediaStore:
    """Media in a bucket, under `prefix`, by opaque id."""

    def __init__(self, client: Any, bucket: str, prefix: str = "") -> None:
        prefix = prefix.strip("/")
        self._client = client
        self._bucket = bucket
        self._prefix = prefix + "/" if prefix else ""
        self._probes: dict[tuple[str, str], MediaInfo] = {}
        self._probe_lock = threading.Lock()
        self._models: tempfile.TemporaryDirectory[str] | None = None

    @classmethod
    def from_config(cls, config: S3Config) -> S3MediaStore:
        return cls(config.client(), config.bucket, config.prefix)

    # --- keys ------------------------------------------------------------------

    def _key(self, media_id: str) -> str:
        return self._prefix + self.resolve(media_id)

    def _head(self, media_id: str) -> dict[str, Any]:
        try:
            return self._client.head_object(Bucket=self._bucket, Key=self._key(media_id))
        except Exception as exc:
            if _is_not_found(exc):
                raise MediaNotFoundError(media_id) from None
            raise

    def _any_under(self, media_id: str) -> bool:
        prefix = self._prefix + (media_id + "/" if media_id else "")
        found = self._client.list_objects_v2(Bucket=self._bucket, Prefix=prefix, MaxKeys=1)
        return bool(found.get("KeyCount"))

    # --- identity and lookup ----------------------------------------------------

    def resolve(self, media_id: str, *, strict: bool = False) -> str:
        if strict and media_id.startswith("/"):
            raise MediaOutsideRootError(media_id)
        rel = posixpath.normpath(media_id.lstrip("/")) if media_id.strip("/") else ""
        if rel == ".":
            rel = ""
        if rel == ".." or rel.startswith("../"):
            raise MediaOutsideRootError(media_id)
        return rel

    def resolve_user_path(self, text: str) -> str:
        return self.resolve(text)

    def exists(self, media_id: str) -> bool:
        media_id = self.resolve(media_id)
        return media_id == "" or self.is_file(media_id) or self._any_under(media_id)

    def is_file(self, media_id: str) -> bool:
        if self.resolve(media_id) == "":
            return False
        try:
            self._head(media_id)
        except MediaNotFoundError:
            return False
        return True

    def stat(self, media_id: str) -> MediaStat:
        head = self._head(media_id)
        return MediaStat(size=int(head["ContentLength"]), mtime=head["LastModified"].timestamp())

    def probe(self, media_id: str) -> MediaInfo:
        head = self._head(media_id)
        key = (self.resolve(media_id), str(head.get("ETag")))
        with self._probe_lock:
            cached = self._probes.get(key)
        if cached is None:
            with self.local_path(media_id) as path:
                cached = probe_media(path)
            with self._probe_lock:
                self._probes[key] = cached
        return cached

    def list_dir(self, path: str = "") -> BrowseListing:
        target = self.resolve(path)
        if target and (self.is_file(target) or not self._any_under(target)):
            raise MediaNotFoundError(path)
        prefix = self._prefix + (target + "/" if target else "")
        dirs: list[str] = []
        files: list[str] = []
        pages = self._client.get_paginator("list_objects_v2").paginate(
            Bucket=self._bucket, Prefix=prefix, Delimiter="/"
        )
        for page in pages:
            for common in page.get("CommonPrefixes", []):
                name = common["Prefix"][len(prefix) : -1]
                if name and not name.startswith("."):
                    dirs.append(name)
            for obj in page.get("Contents", []):
                name = obj["Key"][len(prefix) :]
                if name and not name.startswith(".") and posixpath.splitext(name)[1].lower() in MEDIA_EXTENSIONS:
                    files.append(name)
        join = (target + "/") if target else ""
        entries = [BrowseEntry(name=d, path=join + d, is_dir=True) for d in sorted(dirs, key=str.lower)]
        entries += [BrowseEntry(name=f, path=join + f, is_dir=False) for f in sorted(files, key=str.lower)]
        parent = None if target == "" else posixpath.dirname(target)
        return BrowseListing(cwd=target, parent=parent, entries=entries)

    # --- ids as strings ------------------------------------------------------------

    def name(self, media_id: str) -> str:
        return posixpath.basename(media_id)

    def join(self, parent_id: str, name: str) -> str:
        return posixpath.join(parent_id, name) if parent_id else name

    def export_dir(self, media_id: str) -> str:
        stem = PurePosixPath(media_id).stem
        return self.join(posixpath.dirname(media_id), f"{stem}_split")

    def display_path(self, media_id: str) -> str:
        return f"s3://{self._bucket}/{self._prefix}{media_id}"

    def derived_id(self, media_id: str, name: str) -> str:
        return self.join(posixpath.dirname(media_id), f"{CACHE_DIR_NAME}/{posixpath.basename(media_id)}.{name}")

    # --- bytes -----------------------------------------------------------------------

    @contextmanager
    def local_path(self, media_id: str) -> Iterator[Path]:
        key = self._key(media_id)
        self._head(media_id)
        with tempfile.TemporaryDirectory(prefix="split-video-s3-") as scratch:
            path = Path(scratch) / (posixpath.basename(key) or "media")
            self._client.download_file(self._bucket, key, str(path))
            yield path

    @contextmanager
    def models_dir(self) -> Iterator[Path]:
        # Scratch for the store's life: a hosted worker bakes the model into its image instead (SPL-217).
        if self._models is None:
            self._models = tempfile.TemporaryDirectory(prefix="split-video-models-")
        yield Path(self._models.name)

    @contextmanager
    def write_local(self, media_id: str) -> Iterator[Path]:
        key = self._key(media_id)
        with tempfile.TemporaryDirectory(prefix="split-video-s3-") as scratch:
            path = Path(scratch) / (posixpath.basename(key) or "out")
            yield path
            if path.exists():
                self._client.upload_file(str(path), self._bucket, key)
            else:
                self._client.put_object(Bucket=self._bucket, Key=key, Body=b"")

    def write_bytes(self, media_id: str, data: bytes) -> None:
        self._client.put_object(Bucket=self._bucket, Key=self._key(media_id), Body=data)

    def move(self, src_id: str, dst_id: str) -> None:
        """A server-side copy (multipart above 5 GB, done by boto3) and then delete: the bytes never come here."""
        self._head(src_id)
        self._client.copy({"Bucket": self._bucket, "Key": self._key(src_id)}, self._bucket, self._key(dst_id))
        self._client.delete_object(Bucket=self._bucket, Key=self._key(src_id))

    def delete(self, media_id: str) -> None:
        self._client.delete_object(Bucket=self._bucket, Key=self._key(media_id))

    def open_read(self, media_id: str) -> BinaryIO:
        size = int(self._head(media_id)["ContentLength"])
        reader = _RangeReader(self._client, self._bucket, self._key(media_id), size)
        return io.BufferedReader(reader, buffer_size=_READ_BUFFER)  # type: ignore[return-value]

    # --- presigned URLs ----------------------------------------------------------------

    def _presign(self, method: str, media_id: str, expires_in: int, params: dict[str, Any]) -> PresignedRequest:
        if not 1 <= expires_in <= MAX_PRESIGN_SECONDS:
            raise ValueError(f"expires_in must be between 1 and {MAX_PRESIGN_SECONDS} seconds")
        params = {"Bucket": self._bucket, "Key": self._key(media_id), **params}
        url = self._client.generate_presigned_url(method, Params=params, ExpiresIn=expires_in)
        headers = {"Content-Type": params["ContentType"]} if "ContentType" in params else {}
        verb = "GET" if method == "get_object" else "PUT"
        return PresignedRequest(url=url, method=verb, headers=headers, expires_in=expires_in)

    def presign_get(
        self,
        media_id: str,
        expires_in: int = DEFAULT_PRESIGN_SECONDS,
        content_type: str | None = None,
        content_disposition: str | None = None,
    ) -> PresignedRequest:
        """A URL that reads this one object (with `Range` support) until it expires."""
        self._head(media_id)
        extra: dict[str, Any] = {"ResponseContentType": content_type} if content_type else {}
        if content_disposition:
            extra["ResponseContentDisposition"] = content_disposition
        return self._presign("get_object", media_id, expires_in, extra)

    def presign_put(
        self, media_id: str, expires_in: int = DEFAULT_PRESIGN_SECONDS, content_type: str | None = None
    ) -> PresignedRequest:
        """A URL that uploads one object to this id in a single request (small files; large ones go in parts)."""
        extra = {"ContentType": content_type} if content_type else {}
        return self._presign("put_object", media_id, expires_in, extra)

    # --- multipart (resumable) upload --------------------------------------------------

    def multipart_create(self, media_id: str, content_type: str | None = None) -> str:
        extra = {"ContentType": content_type} if content_type else {}
        made = self._client.create_multipart_upload(Bucket=self._bucket, Key=self._key(media_id), **extra)
        return str(made["UploadId"])

    def multipart_part_url(
        self, media_id: str, token: str, part_number: int, size: int, expires_in: int = 3600
    ) -> PresignedRequest:
        if not 1 <= expires_in <= MAX_PRESIGN_SECONDS:
            raise ValueError(f"expires_in must be between 1 and {MAX_PRESIGN_SECONDS} seconds")
        # ContentLength is part of the signature, so the part must have exactly the size it was issued for.
        params = {
            "Bucket": self._bucket,
            "Key": self._key(media_id),
            "UploadId": token,
            "PartNumber": part_number,
            "ContentLength": size,
        }
        url = self._client.generate_presigned_url("upload_part", Params=params, ExpiresIn=expires_in)
        return PresignedRequest(url=url, method="PUT", headers={"Content-Length": str(size)}, expires_in=expires_in)

    def multipart_parts(self, media_id: str, token: str) -> list[UploadedPart]:
        parts: list[UploadedPart] = []
        try:
            pages = self._client.get_paginator("list_parts").paginate(
                Bucket=self._bucket, Key=self._key(media_id), UploadId=token
            )
            for page in pages:
                parts += [
                    UploadedPart(int(p["PartNumber"]), int(p["Size"]), str(p["ETag"])) for p in page.get("Parts", [])
                ]
        except Exception as exc:
            if _is_not_found(exc) or _error_code(exc) == "NoSuchUpload":
                raise MediaNotFoundError(media_id) from None
            raise
        return sorted(parts, key=lambda p: p.number)

    def multipart_complete(self, media_id: str, token: str, parts: list[UploadedPart]) -> None:
        self._client.complete_multipart_upload(
            Bucket=self._bucket,
            Key=self._key(media_id),
            UploadId=token,
            MultipartUpload={"Parts": [{"PartNumber": p.number, "ETag": p.etag} for p in parts]},
        )

    def multipart_abort(self, media_id: str, token: str) -> None:
        try:
            self._client.abort_multipart_upload(Bucket=self._bucket, Key=self._key(media_id), UploadId=token)
        except Exception as exc:
            if not (_is_not_found(exc) or _error_code(exc) == "NoSuchUpload"):
                raise

    # --- accounting and clean-up (ListingMediaStore) -----------------------------

    def iter_objects(self) -> Iterator[StoredObject]:
        paginator = self._client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self._bucket, Prefix=self._prefix):
            for obj in page.get("Contents", []):
                key = obj["Key"]
                if key.endswith("/") and obj["Size"] == 0:
                    continue  # a folder marker
                yield StoredObject(key[len(self._prefix) :], int(obj["Size"]), obj["LastModified"].timestamp())

    def delete_all(self) -> int:
        """Delete every object under the prefix and abort the unfinished multipart uploads there."""
        if not self._prefix:
            raise ValueError("refusing to delete a whole bucket: this store has no prefix")
        count = 0
        paginator = self._client.get_paginator("list_multipart_uploads")
        for page in paginator.paginate(Bucket=self._bucket, Prefix=self._prefix):
            for upload in page.get("Uploads", []):
                self._client.abort_multipart_upload(Bucket=self._bucket, Key=upload["Key"], UploadId=upload["UploadId"])
        for stored in list(self.iter_objects()):
            self._client.delete_object(
                Bucket=self._bucket, Key=self._prefix + stored.media_id
            )  # one by one: some S3 servers refuse the bulk call
            count += 1
        return count

    # --- derived caches ----------------------------------------------------------

    def _fingerprint(self, media_id: str) -> dict[str, Any]:
        head = self._head(media_id)
        return {"size": int(head["ContentLength"]), "etag": str(head.get("ETag"))}

    def load_cache(self, media_id: str, name: str) -> Any | None:
        try:
            raw = self._get(self.derived_id(media_id, f"{name}.json"))
            data = json.loads(raw)
            if data["fingerprint"] != self._fingerprint(media_id):
                return None
            return data["payload"]
        except (MediaNotFoundError, MediaOutsideRootError, json.JSONDecodeError, KeyError, TypeError):
            return None

    def save_cache(self, media_id: str, name: str, payload: Any) -> None:
        body = json.dumps({"fingerprint": self._fingerprint(media_id), "payload": payload}, separators=(",", ":"))
        self.write_bytes(self.derived_id(media_id, f"{name}.json"), body.encode())

    def _get(self, media_id: str) -> bytes:
        try:
            return self._client.get_object(Bucket=self._bucket, Key=self._key(media_id))["Body"].read()
        except Exception as exc:
            if _is_not_found(exc):
                raise MediaNotFoundError(media_id) from None
            raise

    # --- the asset table ----------------------------------------------------------

    def load_asset_table(self) -> Any | None:
        try:
            return json.loads(self._get(ASSET_TABLE_NAME))
        except (MediaNotFoundError, json.JSONDecodeError):
            return None

    def save_asset_table(self, payload: Any) -> None:
        self.write_bytes(ASSET_TABLE_NAME, json.dumps(payload, indent=1).encode())

    def close(self) -> None:
        if self._models is not None:
            self._models.cleanup()
            self._models = None
