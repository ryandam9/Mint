"""Byte-level storage abstraction: local directory or S3.

Besides plain reads and writes, a store offers the two conditional writes the run protocol
(``mint.runs``) needs: create-only-if-absent (the date lock) and replace-only-if-unchanged
(the ``current.json`` pointer), keyed by an opaque ETag.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Protocol

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError

S3_CLIENT_CONFIG = BotoConfig(connect_timeout=30, read_timeout=30, retries={"max_attempts": 2})
_PRECONDITION_CODES = ("PreconditionFailed", "ConditionalRequestConflict", "412", "409")


class Store(Protocol):
    def read_bytes(self, key: str) -> bytes | None: ...

    def write_bytes(
        self, key: str, data: bytes, content_type: str = "application/octet-stream"
    ) -> None: ...

    def read_with_etag(self, key: str) -> tuple[bytes | None, str | None]: ...

    def create_if_absent(
        self, key: str, data: bytes, content_type: str = "application/octet-stream"
    ) -> bool: ...

    def put_if_match(
        self,
        key: str,
        data: bytes,
        etag: str | None,
        content_type: str = "application/octet-stream",
    ) -> bool: ...

    def delete(self, key: str) -> None: ...

    def list_keys(self, prefix: str) -> list[str]: ...


def _etag(data: bytes) -> str:
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


class LocalStore:
    LOCK_FILE = ".mint-store.lock"

    def __init__(self, root: Path) -> None:
        self._root = Path(root)

    def _path(self, key: str) -> Path:
        return self._root / key

    def read_bytes(self, key: str) -> bytes | None:
        p = self._path(key)
        return p.read_bytes() if p.is_file() else None

    def write_bytes(
        self, key: str, data: bytes, content_type: str = "application/octet-stream"
    ) -> None:
        p = self._path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    def read_with_etag(self, key: str) -> tuple[bytes | None, str | None]:
        data = self.read_bytes(key)
        return (None, None) if data is None else (data, _etag(data))

    def create_if_absent(
        self, key: str, data: bytes, content_type: str = "application/octet-stream"
    ) -> bool:
        p = self._path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            return False
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return True

    @contextlib.contextmanager
    def _exclusive(self) -> Iterator[None]:
        self._root.mkdir(parents=True, exist_ok=True)
        with open(self._root / self.LOCK_FILE, "a") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lf, fcntl.LOCK_UN)

    def put_if_match(
        self,
        key: str,
        data: bytes,
        etag: str | None,
        content_type: str = "application/octet-stream",
    ) -> bool:
        """Compare-and-rename under a store-wide file lock; ``etag=None`` means "must not exist"."""
        p = self._path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        with self._exclusive():
            _, current = self.read_with_etag(key)
            if current != etag:
                return False
            fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=f".{p.name}.")
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp, p)
        return True

    def delete(self, key: str) -> None:
        p = self._path(key)
        p.unlink(missing_ok=True)
        # drop now-empty parent directories, like S3 "folders" that vanish with their keys
        for parent in p.parents:
            if parent == self._root or self._root not in parent.parents:
                break
            try:
                parent.rmdir()
            except OSError:
                break

    def list_keys(self, prefix: str) -> list[str]:
        """Sorted keys starting with ``prefix`` (dotfiles such as temp files excluded)."""
        if not self._root.is_dir():
            return []
        keys = []
        for p in self._root.rglob("*"):
            if not p.is_file() or p.name.startswith("."):
                continue
            key = p.relative_to(self._root).as_posix()
            if key.startswith(prefix):
                keys.append(key)
        return sorted(keys)


class S3Store:
    def __init__(self, bucket: str, client=None) -> None:
        self._bucket = bucket
        self._client = client or boto3.client("s3", config=S3_CLIENT_CONFIG)

    def _get(self, key: str):
        try:
            return self._client.get_object(Bucket=self._bucket, Key=key)
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                return None
            raise

    def read_bytes(self, key: str) -> bytes | None:
        resp = self._get(key)
        return None if resp is None else resp["Body"].read()

    def write_bytes(
        self, key: str, data: bytes, content_type: str = "application/octet-stream"
    ) -> None:
        self._client.put_object(Bucket=self._bucket, Key=key, Body=data, ContentType=content_type)

    def read_with_etag(self, key: str) -> tuple[bytes | None, str | None]:
        resp = self._get(key)
        if resp is None:
            return None, None
        return resp["Body"].read(), resp["ETag"]

    def _conditional_put(self, key: str, data: bytes, content_type: str, **cond) -> bool:
        try:
            self._client.put_object(
                Bucket=self._bucket, Key=key, Body=data, ContentType=content_type, **cond
            )
        except ClientError as e:
            err = e.response.get("Error", {}).get("Code")
            status = str(e.response.get("ResponseMetadata", {}).get("HTTPStatusCode"))
            if err in _PRECONDITION_CODES or status in ("412", "409"):
                return False
            raise
        return True

    def create_if_absent(
        self, key: str, data: bytes, content_type: str = "application/octet-stream"
    ) -> bool:
        return self._conditional_put(key, data, content_type, IfNoneMatch="*")

    def put_if_match(
        self,
        key: str,
        data: bytes,
        etag: str | None,
        content_type: str = "application/octet-stream",
    ) -> bool:
        if etag is None:
            return self._conditional_put(key, data, content_type, IfNoneMatch="*")
        return self._conditional_put(key, data, content_type, IfMatch=etag)

    def delete(self, key: str) -> None:
        self._client.delete_object(Bucket=self._bucket, Key=key)

    def list_keys(self, prefix: str) -> list[str]:
        keys: list[str] = []
        pages = self._client.get_paginator("list_objects_v2").paginate(
            Bucket=self._bucket, Prefix=prefix
        )
        for page in pages:
            keys.extend(obj["Key"] for obj in page.get("Contents", []))
        return sorted(keys)
