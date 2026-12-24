"""Thin, testable wrapper over an S3-style client (boto3 or a test fake)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

MISSING_CODES = {"404", "NoSuchKey", "NotFound"}


@dataclass(frozen=True)
class ObjInfo:
    key: str
    size: int
    last_modified: datetime | None = None


def _is_missing(exc: Exception) -> bool:
    code = str(getattr(exc, "response", {}).get("Error", {}).get("Code", ""))
    return code in MISSING_CODES


class ObjectStore:
    def __init__(self, client: Any, bucket: str):
        self.client, self.bucket = client, bucket

    # ---- writes -------------------------------------------------------------------------
    def put(self, key: str, body: bytes, content_type: str | None = None) -> None:
        kw: dict[str, Any] = {"Bucket": self.bucket, "Key": key, "Body": body}
        if content_type:
            kw["ContentType"] = content_type
        self.client.put_object(**kw)  # atomic per object: readers see old or new, never half

    def upload_file(self, key: str, path: Path) -> None:
        self.put(key, Path(path).read_bytes())

    # ---- reads --------------------------------------------------------------------------
    def get(self, key: str) -> bytes:
        return self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read()

    def head(self, key: str) -> dict | None:
        try:
            r = self.client.head_object(Bucket=self.bucket, Key=key)
        except Exception as exc:  # botocore ClientError
            if _is_missing(exc):
                return None
            raise
        return {"size": int(r.get("ContentLength", 0)), "etag": str(r.get("ETag", "")).strip('"'),
                "last_modified": r.get("LastModified")}

    def exists(self, key: str) -> bool:
        return self.head(key) is not None

    def download(self, key: str, dest: Path) -> int:
        """Download to ``dest`` atomically (temp file then rename)."""
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        data = self.get(key)
        tmp = dest.with_name(f"{dest.name}.{os.getpid()}.part")
        tmp.write_bytes(data)
        os.replace(tmp, dest)
        return len(data)

    def list(self, prefix: str) -> list[ObjInfo]:
        out: list[ObjInfo] = []
        token = None
        while True:
            kw: dict[str, Any] = {"Bucket": self.bucket, "Prefix": prefix}
            if token:
                kw["ContinuationToken"] = token
            r = self.client.list_objects_v2(**kw)
            out += [ObjInfo(o["Key"], int(o["Size"]), o.get("LastModified"))
                    for o in r.get("Contents", [])]
            if not r.get("IsTruncated"):
                return out
            token = r.get("NextContinuationToken")

    def list_prefixes(self, prefix: str) -> list[str]:
        """Immediate 'sub-folders' under ``prefix`` (e.g. one per day), cheaply."""
        out: list[str] = []
        token = None
        while True:
            kw: dict[str, Any] = {"Bucket": self.bucket, "Prefix": prefix, "Delimiter": "/"}
            if token:
                kw["ContinuationToken"] = token
            r = self.client.list_objects_v2(**kw)
            out += [p["Prefix"] for p in r.get("CommonPrefixes", [])]
            if not r.get("IsTruncated"):
                return out
            token = r.get("NextContinuationToken")
