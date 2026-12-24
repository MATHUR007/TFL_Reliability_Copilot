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
    """Writes raw files under a local directory."""

    def __init__(self, root: Path | str):
        self.root = Path(root)

    def write(self, dataset, rows, polled_at, poll_id, compress=False):
        rows = list(rows)
        if not rows:
            return None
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
    """Same interface, writing to any S3-compatible bucket (Cloudflare R2 in the cloud setup).

    ``client`` can be injected (tests use a fake; the cloud collector passes an R2 client built
    by ``tfl_copilot.cloud.r2.make_client``). With no client, boto3 is imported lazily and the
    default AWS credential chain is used. Not exercised against real AWS or real R2 in this repo.
    """

    def __init__(self, bucket: str, prefix: str = "tfl-raw", client: Any = None):
        self.bucket = bucket
        self.prefix = prefix.strip("/")
        if client is None:
            import boto3  # lazy: optional dependency

            client = boto3.client("s3")
        self.client = client

    def write(self, dataset, rows, polled_at, poll_id, compress=False):
        rows = list(rows)
        if not rows:
            return None
        key = f"{self.prefix}/{partition_key(dataset, polled_at, poll_id, compress)}"
        # S3 PUT is atomic per object: readers see the whole object or nothing.
        self.client.put_object(Bucket=self.bucket, Key=key, Body=encode_rows(rows, compress))
        return f"s3://{self.bucket}/{key}"
