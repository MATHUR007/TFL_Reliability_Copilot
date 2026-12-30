"""Daily compaction of the raw per-poll files in the data branch.

Why: the cloud collector writes ~2-3 tiny gzip files every 5 minutes (one per dataset). Left
alone that is up to ~600 files a day: the working tree, ``git clone`` and the dbt glob would
all grow linearly forever. Once a UTC day is complete, its files are folded into ONE file per
dataset:

    raw/<dataset>/dt=D/hour=HH/part-*.jsonl.gz   (many tiny files)
        -> raw/<dataset>/dt=D/compacted.jsonl.gz (one file) + compacted.sources.json

* Rows are concatenated unchanged (arrivals are already per-(poll, line) counts, see
  ``collector.collect.aggregate_arrivals``; legacy row-level arrival files are aggregated here).
* ``compacted.sources.json`` lists the files merged so far. It makes the job idempotent and
  crash-safe: if a run dies after writing the compacted file but before deleting the sources,
  the next run sees the sources are already merged and just deletes them (no double counting).
  A late file for an already compacted day is merged in on the next run.
* Today's (incomplete) UTC day is never touched, so a collector running right now is safe.
* Git note: the small files stay in git HISTORY forever (history is append-only), so compaction
  keeps the working tree and clone time flat, not the history. History growth is bounded by
  the data rate itself (see docs/DEPLOY.md for the numbers) - compaction adds one more copy of
  each day (~15% extra).
"""

from __future__ import annotations

import gzip
import json
import os
import shutil
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from ..collector.collect import aggregate_arrivals

DATASETS = ("line_status", "poll_log", "arrivals")
COMPACTED = "compacted.jsonl.gz"
SOURCES = "compacted.sources.json"


def utc_today() -> date:
    return datetime.now(UTC).date()


def read_rows(path: Path) -> list[dict[str, Any]]:
    data = path.read_bytes()
    if path.name.endswith(".gz"):
        data = gzip.decompress(data)
    return [json.loads(line) for line in data.decode("utf-8").splitlines() if line.strip()]


def encode_rows(rows: list[dict[str, Any]]) -> bytes:
    body = "".join(json.dumps(r, separators=(",", ":"), ensure_ascii=False) + "\n" for r in rows)
    return gzip.compress(body.encode("utf-8"), compresslevel=9, mtime=0)


@dataclass
class CompactStats:
    days_compacted: list[str] = field(default_factory=list)  # "dataset/day"
    files_merged: int = 0
    files_removed: int = 0
    skipped_today: int = 0

    def summary(self) -> str:
        return (f"compacted {len(self.days_compacted)} day-datasets "
                f"({self.files_merged} files merged, {self.files_removed} removed)")


def _is_source(p: Path) -> bool:
    return p.is_file() and ".jsonl" in p.name and p.name != COMPACTED


def compact_days(raw_dir: Path, today: date | None = None) -> CompactStats:
    raw_dir = Path(raw_dir)
    today = today or utc_today()
    stats = CompactStats()
    for ds in DATASETS:
        for day_dir in sorted((raw_dir / ds).glob("dt=*")):
            if not day_dir.is_dir():
                continue
            day = day_dir.name[3:]
            try:
                d = date.fromisoformat(day)
            except ValueError:
                continue
            if d >= today:
                stats.skipped_today += 1
                continue
            sources_file = day_dir / SOURCES
            merged: list[str] = (json.loads(sources_file.read_text(encoding="utf-8"))
                                 if sources_file.exists() else [])
            files = sorted(p for p in day_dir.rglob("*") if _is_source(p))
            by_rel = {p.relative_to(day_dir).as_posix(): p for p in files}
            new = [rel for rel in by_rel if rel not in merged]
            if new:
                rows: list[dict[str, Any]] = []
                target = day_dir / COMPACTED
                if target.exists():
                    rows += read_rows(target)
                for rel in new:
                    rows += read_rows(by_rel[rel])
                if ds == "arrivals":
                    rows = aggregate_arrivals(rows)
                tmp = day_dir / "_tmp-compact.partial"
                tmp.write_bytes(encode_rows(rows))
                os.replace(tmp, target)
                merged = sorted({*merged, *new})
                tmp = day_dir / "_tmp-sources.partial"
                tmp.write_text(json.dumps(merged), encoding="utf-8")
                os.replace(tmp, sources_file)
                stats.files_merged += len(new)
                stats.days_compacted.append(f"{ds}/{day}")
            for rel, p in by_rel.items():  # only files already recorded as merged
                if rel in merged:
                    p.unlink()
                    stats.files_removed += 1
            for sub in sorted((x for x in day_dir.glob("hour=*") if x.is_dir()), reverse=True):
                if not any(sub.rglob("*")):
                    shutil.rmtree(sub)
    return stats
