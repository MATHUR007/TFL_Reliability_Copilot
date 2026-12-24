"""One-off, idempotent upload of locally collected raw files to the bucket.

* READ-ONLY on the local folder (nothing is modified, moved or deleted).
* Idempotent: existing keys are never overwritten. Re-running uploads only what is missing.
* Only finished raw files are sent (``part-*.jsonl`` / ``.jsonl.gz``); the collector's temporary
  ``_tmp-*.partial`` names are ignored, so a running collector is safe to leave running.
* Keys mirror the cloud collector's layout, ``raw/<dataset>/dt=.../hour=.../part-*``, so the
  uploaded history and the cloud-collected data sit side by side.
"""

from __future__ import annotations

import argparse
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from ..config import get_source
from .objstore import ObjectStore
from .r2 import ConfigError, R2Config, make_client


@dataclass
class UploadStats:
    uploaded: list[str] = field(default_factory=list)
    already_there: int = 0
    conflicts: list[str] = field(default_factory=list)  # same key, different size: left alone
    skipped_non_raw: int = 0
    bytes_uploaded: int = 0
    dry_run: bool = False

    def summary(self) -> str:
        verb = "would upload" if self.dry_run else "uploaded"
        return (f"{verb} {len(self.uploaded)} files ({self.bytes_uploaded:,} bytes); "
                f"{self.already_there} already in the bucket; "
                f"{len(self.conflicts)} conflicts (left untouched); "
                f"{self.skipped_non_raw} non-raw files ignored")


def is_finished_raw(p: Path) -> bool:
    n = p.name
    return n.startswith("part-") and (n.endswith(".jsonl") or n.endswith(".jsonl.gz"))


def upload_local_raw(local_raw: Path, store: ObjectStore, raw_prefix: str = "raw",
                     dry_run: bool = False, workers: int = 8) -> UploadStats:
    local_raw = Path(local_raw)
    if not local_raw.is_dir():
        raise FileNotFoundError(f"Local raw folder not found: {local_raw}")
    stats = UploadStats(dry_run=dry_run)
    existing = {o.key: o.size for o in store.list(f"{raw_prefix}/")}  # one listing, not N heads
    todo: list[tuple[str, Path]] = []
    for p in sorted(x for x in local_raw.rglob("*") if x.is_file()):
        if not is_finished_raw(p):
            stats.skipped_non_raw += 1
            continue
        key = f"{raw_prefix}/{p.relative_to(local_raw).as_posix()}"
        size = p.stat().st_size
        if key in existing:
            if existing[key] == size:
                stats.already_there += 1
            else:
                stats.conflicts.append(key)
            continue
        todo.append((key, p))
        stats.uploaded.append(key)
        stats.bytes_uploaded += size
    if not dry_run:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(lambda kp: store.upload_file(*kp), todo))
    return stats


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="upload_local_raw_to_r2",
        description="Upload local raw files (data/raw) to the R2 bucket. Safe to re-run.")
    ap.add_argument("--src", default=None, help="local raw folder (default: data/raw)")
    ap.add_argument("--dry-run", action="store_true", help="show what would be uploaded")
    ns = ap.parse_args(argv)
    try:
        cfg = R2Config.from_env()
    except ConfigError as exc:
        print(f"{exc}\nPut the R2_* values in .env (see .env.example), then run again.",
              file=sys.stderr)
        return 2
    src = Path(ns.src) if ns.src else get_source("real").raw_dir
    stats = upload_local_raw(src, ObjectStore(make_client(cfg), cfg.bucket), cfg.raw_prefix,
                             dry_run=ns.dry_run)
    print(stats.summary())
    for k in stats.conflicts:
        print(f"  conflict (different size already in bucket, not overwritten): {k}")
    return 1 if stats.conflicts else 0


if __name__ == "__main__":
    sys.exit(main())
