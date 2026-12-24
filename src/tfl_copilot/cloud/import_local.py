"""One-off: copy the locally collected raw files (``data/raw``) into the data-branch layout.

* READ-ONLY on the local folder: nothing there is modified, moved or deleted.
* Idempotent: a target file that exists is never rewritten, and files already merged into a
  day's ``compacted.jsonl.gz`` (see compact.py) are skipped. Run it twice, get the same result.
* Layout and format match the cloud collector: gzip everywhere, arrivals reduced to
  per-(poll, line) counts. Only finished ``part-*.jsonl[.gz]`` files are read, so a collector
  that is running right now is not disturbed.
"""

from __future__ import annotations

import argparse
import gzip
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

from ..collector.collect import aggregate_arrivals
from ..config import get_source
from .compact import SOURCES, encode_rows


@dataclass
class ImportStats:
    written: list[str] = field(default_factory=list)
    already_there: int = 0
    skipped_non_raw: int = 0
    bytes_written: int = 0
    dry_run: bool = False

    def summary(self) -> str:
        verb = "would write" if self.dry_run else "wrote"
        return (f"{verb} {len(self.written)} files ({self.bytes_written:,} bytes); "
                f"{self.already_there} already present; {self.skipped_non_raw} non-raw ignored")


def is_finished_raw(p: Path) -> bool:
    n = p.name
    return n.startswith("part-") and (n.endswith(".jsonl") or n.endswith(".jsonl.gz"))


def target_rel(rel: Path) -> Path:
    """data/raw/<ds>/dt=D/hour=H/part-X.jsonl -> same path with .jsonl.gz"""
    return rel if rel.name.endswith(".gz") else rel.with_name(rel.name + ".gz")


def import_local_raw(local_raw: Path, data_dir: Path, dry_run: bool = False) -> ImportStats:
    local_raw, dest_root = Path(local_raw), Path(data_dir) / "raw"
    if not local_raw.is_dir():
        raise FileNotFoundError(f"Local raw folder not found: {local_raw}")
    stats = ImportStats(dry_run=dry_run)
    merged_cache: dict[Path, set[str]] = {}
    for p in sorted(x for x in local_raw.rglob("*") if x.is_file()):
        if not is_finished_raw(p):
            stats.skipped_non_raw += 1
            continue
        rel = target_rel(p.relative_to(local_raw))
        dest = dest_root / rel
        day_dir = dest_root / rel.parts[0] / rel.parts[1]
        if day_dir not in merged_cache:
            sf = day_dir / SOURCES
            merged_cache[day_dir] = (set(json.loads(sf.read_text(encoding="utf-8")))
                                     if sf.exists() else set())
        in_day = rel.relative_to(rel.parts[0], rel.parts[1]).as_posix()
        if dest.exists() or in_day in merged_cache[day_dir]:
            stats.already_there += 1
            continue
        data = p.read_bytes()
        if rel.parts[0] == "arrivals":
            raw = gzip.decompress(data) if p.name.endswith(".gz") else data
            rows = [json.loads(line) for line in raw.decode("utf-8").splitlines() if line.strip()]
            out = encode_rows(aggregate_arrivals(rows))
        elif p.name.endswith(".gz"):
            out = data
        else:
            out = gzip.compress(data, compresslevel=9, mtime=0)
        stats.written.append(rel.as_posix())
        stats.bytes_written += len(out)
        if not dry_run:
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(dest.name + ".partial")
            tmp.write_bytes(out)
            tmp.replace(dest)
    return stats


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="import_local_raw",
        description="Copy data/raw into the data-branch layout under --data-dir. Safe to re-run.")
    ap.add_argument("--data-dir", default="data_branch",
                    help="working copy of the data branch (default: data_branch)")
    ap.add_argument("--src", default=None, help="local raw folder (default: data/raw)")
    ap.add_argument("--dry-run", action="store_true")
    ns = ap.parse_args(argv)
    src = Path(ns.src) if ns.src else get_source("real").raw_dir
    stats = import_local_raw(src, Path(ns.data_dir), dry_run=ns.dry_run)
    print(stats.summary())
    return 0


if __name__ == "__main__":
    sys.exit(main())
