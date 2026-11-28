"""Byte-level storage abstraction: local directory or S3."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

import boto3
from botocore.exceptions import ClientError


class Store(Protocol):
    def read_bytes(self, key: str) -> bytes | None: ...

    def write_bytes(
        self, key: str, data: bytes, content_type: str = "application/octet-stream"
    ) -> None: ...


class LocalStore:
    def __init__(self, root: Path) -> None:
        self._root = Path(root)

    def read_bytes(self, key: str) -> bytes | None:
        p = self._root / key
        return p.read_bytes() if p.is_file() else None

    def write_bytes(
        self, key: str, data: bytes, content_type: str = "application/octet-stream"
    ) -> None:
        p = self._root / key
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)


class S3Store:
    def __init__(self, bucket: str, client=None) -> None:
        self._bucket = bucket
        self._client = client or boto3.client("s3")

    def read_bytes(self, key: str) -> bytes | None:
        try:
            resp = self._client.get_object(Bucket=self._bucket, Key=key)
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                return None
            raise
        return resp["Body"].read()

    def write_bytes(
        self, key: str, data: bytes, content_type: str = "application/octet-stream"
    ) -> None:
        self._client.put_object(Bucket=self._bucket, Key=key, Body=data, ContentType=content_type)
