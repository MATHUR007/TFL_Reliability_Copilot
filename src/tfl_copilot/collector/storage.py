"""Raw-file storage behind a tiny interface.

Design rules (all explained in docs/LEARN.md):

* **Append-only**: a poll always writes a *new* file; nothing is ever edited or overwritten.
* **Atomic**: data is written to a temporary name, flushed to disk, then renamed. A reader
  (DuckDB / dbt) therefore never sees a half-written file, even if the collector is killed.
* **Partitioned**: ``{dataset}/dt=YYYY-MM-DD/hour=HH/part-<timestamp>-<poll_id>.jsonl[.gz]``
  (UTC). Hive-style folders let engines prune by date and keep directories small.
* **Swappable**: ``RawStore`` is a ``Protocol``; ``LocalStore`` is the default and
  ``S3Store`` implements the same interface for later.
"""

from __future__ import annotations

import gzip
import json
import os
import uuid
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol


class RawStore(Protocol):
    def write(
        self,
        dataset: str,
        rows: Iterable[dict[str, Any]],
        polled_at: datetime,
        poll_id: str,
        compress: bool = False,
    ) -> str | None:
        """Write rows as one new file. Return its location, or None if there were no rows."""
        ...


def partition_key(dataset: str, polled_at: datetime, poll_id: str, compress: bool) -> str:
    """Relative path (always with ``/``) of the file for one poll of one dataset."""
    ext = "jsonl.gz" if compress else "jsonl"
    stamp = polled_at.strftime("%Y%m%dT%H%M%SZ")
    return (
        f"{dataset}/dt={polled_at:%Y-%m-%d}/hour={polled_at:%H}/"
        f"part-{stamp}-{poll_id}.{ext}"
    )


def encode_rows(rows: Iterable[dict[str, Any]], compress: bool) -> bytes:
    body = "".join(json.dumps(r, separators=(",", ":"), ensure_ascii=False) + "\n" for r in rows)
    data = body.encode("utf-8")
    return gzip.compress(data, compresslevel=6, mtime=0) if compress else data


class LocalStore:
    """Writes raw files under a local directory.

    ``compress_all`` gzips every dataset (the cloud collector uses it: files live in a git
    branch, where size matters). dbt reads both forms.
    """

    def __init__(self, root: Path | str, compress_all: bool = False):
        self.root = Path(root)
        self.compress_all = compress_all

    def write(self, dataset, rows, polled_at, poll_id, compress=False):
        rows = list(rows)
        if not rows:
            return None
        compress = compress or self.compress_all
        final = self.root / partition_key(dataset, polled_at, poll_id, compress)
        final.parent.mkdir(parents=True, exist_ok=True)
        if final.exists():
            raise FileExistsError(f"Refusing to overwrite existing raw file: {final}")
        # The temp name deliberately does NOT contain ".jsonl" so DuckDB globs never match it.
        tmp = final.parent / f"_tmp-{uuid.uuid4().hex}.partial"
        try:
            with open(tmp, "wb") as fh:
                fh.write(encode_rows(rows, compress))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, final)  # atomic on the same filesystem
        finally:
            if tmp.exists():
                tmp.unlink()
        return str(final)


class S3Store:
    """Same interface, writing to any S3-compatible bucket: the documented UPGRADE PATH.

    The prototype keeps raw files on a git branch instead (see docs/DEPLOY.md and LEARN.md);
    move to object storage when the data outgrows git. ``endpoint_url`` points boto3 at an
    S3-compatible service (Cloudflare R2, MinIO, ...). ``client`` can be injected (tests use a
    fake). boto3 is an optional extra (``uv sync --extra s3``) imported lazily. Not exercised
    against any real bucket in this repo.
    """

    def __init__(self, bucket: str, prefix: str = "tfl-raw", client: Any = None,
                 endpoint_url: str | None = None):
        self.bucket = bucket
        self.prefix = prefix.strip("/")
        if client is None:
            import boto3  # lazy: optional dependency

            kwargs = {"endpoint_url": endpoint_url} if endpoint_url else {}
            client = boto3.client("s3", **kwargs)
        self.client = client

    def write(self, dataset, rows, polled_at, poll_id, compress=False):
        rows = list(rows)
        if not rows:
            return None
        key = f"{self.prefix}/{partition_key(dataset, polled_at, poll_id, compress)}"
        # S3 PUT is atomic per object: readers see the whole object or nothing.
        self.client.put_object(Bucket=self.bucket, Key=key, Body=encode_rows(rows, compress))
        return f"s3://{self.bucket}/{key}"
