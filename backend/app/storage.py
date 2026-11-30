"""Private, bounded-memory artifact storage. Keys are generated server-side only."""

import hashlib
import os
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import httpx

from app.config import settings


class StorageError(RuntimeError):
    pass


def object_key(owner, dataset_id, attempt, kind, extension):
    if kind not in {"source", "baskets"} or extension not in {"csv", "xlsx", "zip", "json"}:
        raise ValueError("Invalid storage object type")
    return f"{owner}/{dataset_id}/{attempt}/{kind}.{extension}"


def _validate_key(key):
    parts = key.split("/")
    if len(parts) != 4 or any(not p or p in {".", ".."} for p in parts):
        raise StorageError("Invalid private storage key")
    return key


def sha256_file(path):
    digest = hashlib.sha256()
    size = 0
    with Path(path).open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


class LocalStorage:
    def __init__(self, root=None):
        self.root = Path(root or settings.storage_dir or settings.data_dir / "storage")

    def _path(self, key):
        return self.root.joinpath(*_validate_key(key).split("/"))

    def put(self, key, source):
        target = self._path(key)
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temporary = tempfile.mkstemp(prefix=".object-", dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as output, Path(source).open("rb") as input_file:
                shutil.copyfileobj(input_file, output, 1024 * 1024)
                output.flush()
                os.fsync(output.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, target)
            directory_fd = os.open(target.parent, os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            Path(temporary).unlink(missing_ok=True)
        return sha256_file(target)

    def get(self, key, target, expected_sha256=None):
        source = self._path(key)
        if not source.is_file():
            raise StorageError("Stored source is unavailable; retry the upload")
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        with source.open("rb") as input_file, Path(target).open("wb") as output:
            shutil.copyfileobj(input_file, output, 1024 * 1024)
        actual, size = sha256_file(target)
        if expected_sha256 and actual != expected_sha256:
            Path(target).unlink(missing_ok=True)
            raise StorageError("Stored source checksum does not match; retry the upload")
        return actual, size

    def delete(self, key):
        self._path(key).unlink(missing_ok=True)

    def list_objects(self):
        if not self.root.exists():
            return
        for path in self.root.rglob("*"):
            if path.is_file() and not path.is_symlink():
                key = path.relative_to(self.root).as_posix()
                try:
                    _validate_key(key)
                except StorageError:
                    continue
                yield key, path.stat().st_mtime


class SupabaseStorage:
    def __init__(self):
        if not settings.supabase_url.startswith("https://") or not settings.supabase_storage_service_key:
            raise StorageError("Supabase Storage requires SUPABASE_URL and a server-only storage service key")
        self.base = settings.supabase_url.rstrip("/") + "/storage/v1/object/" + quote(settings.supabase_storage_bucket, safe="") + "/"
        self.headers = {
            "apikey": settings.supabase_storage_service_key,
            "Authorization": "Bearer " + settings.supabase_storage_service_key,
        }

    def _url(self, key):
        return self.base + quote(_validate_key(key), safe="/")

    def put(self, key, source):
        digest, size = sha256_file(source)
        if size > 50_000_000:
            raise StorageError("Supabase Free Storage accepts at most 50 MB per file")
        try:
            with httpx.Client(timeout=httpx.Timeout(120, connect=10)) as client, Path(source).open("rb") as stream:
                def chunks():
                    while chunk := stream.read(1024 * 1024):
                        yield chunk
                response = client.post(
                    self._url(key), content=chunks(),
                    headers={**self.headers, "Content-Type": "application/octet-stream", "Content-Length": str(size)},
                )
                response.raise_for_status()
        except httpx.HTTPError as exc:
            raise StorageError("Private source storage is unavailable; retry shortly") from exc
        return digest, size

    def get(self, key, target, expected_sha256=None):
        digest = hashlib.sha256()
        size = 0
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            with httpx.Client(timeout=httpx.Timeout(120, connect=10)) as client, client.stream("GET", self._url(key), headers=self.headers) as response:
                response.raise_for_status()
                with target.open("wb") as output:
                    for chunk in response.iter_bytes(1024 * 1024):
                        size += len(chunk)
                        if size > settings.upload_max_bytes * 3:
                            raise StorageError("Stored object exceeds the download limit")
                        output.write(chunk)
                        digest.update(chunk)
        except (httpx.HTTPError, StorageError) as exc:
            target.unlink(missing_ok=True)
            raise StorageError("Private source storage is unavailable or the object is missing") from exc
        actual = digest.hexdigest()
        if expected_sha256 and actual != expected_sha256:
            target.unlink(missing_ok=True)
            raise StorageError("Stored source checksum does not match; retry the upload")
        return actual, size

    def delete(self, key):
        try:
            with httpx.Client(timeout=30) as client:
                response = client.delete(self._url(key), headers=self.headers)
                response.raise_for_status()
        except httpx.HTTPError as exc:
            raise StorageError("Private storage cleanup failed") from exc

    def list_objects(self):
        endpoint = settings.supabase_url.rstrip("/") + "/storage/v1/object/list/" + quote(settings.supabase_storage_bucket, safe="")
        pending = [""]
        try:
            with httpx.Client(timeout=30) as client:
                while pending:
                    prefix = pending.pop()
                    offset = 0
                    while True:
                        response = client.post(endpoint, headers=self.headers, json={
                            "prefix": prefix, "limit": 1000, "offset": offset,
                            "sortBy": {"column": "name", "order": "asc"},
                        })
                        response.raise_for_status()
                        rows = response.json()
                        if not isinstance(rows, list):
                            raise StorageError("Unexpected private storage listing")
                        for item in rows:
                            name = item.get("name", "")
                            if not name or "/" in name:
                                raise StorageError("Unexpected private storage object name")
                            key = f"{prefix}/{name}" if prefix else name
                            if item.get("id") is None:
                                pending.append(key)
                            else:
                                stamp = item.get("created_at")
                                if stamp:
                                    yield key, datetime.fromisoformat(stamp).timestamp()
                        if len(rows) < 1000:
                            break
                        offset += len(rows)
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            raise StorageError("Private storage listing failed") from exc


def storage():
    return SupabaseStorage() if settings.storage_backend == "supabase" else LocalStorage()
