"""Daily compaction of the raw per-poll files, so the warehouse job never re-reads history.

Why: the collector writes ~3 small files every 10 minutes. Re-downloading and re-parsing
thousands of them on every warehouse build would make the job slower and costlier every day.
Instead, once a UTC day is complete, all of its raw files are folded into ONE file per dataset:

    raw/<dataset>/dt=D/hour=HH/part-*.jsonl[.gz]   (many small files, never modified)
        -> compacted/<dataset>/dt=D/compacted.jsonl.gz   (one file per dataset per day)

* ``line_status`` / ``poll_log``: concatenated unchanged (gzip JSONL), so dbt reads them as before.
* ``arrivals`` (the bulky one): reduced to one row per (poll, line) holding the prediction and
  distinct-vehicle COUNTS, which is all the warehouse ever uses (mart_service_level_hourly).
  Row-level predictions (station, platform, destination ...) are dropped in the cloud copy; the
  raw files remain in the bucket if you ever want them.
* A ``manifest.json`` remembers what was compacted (file count + bytes of the sources). Runs are
  idempotent: unchanged days are skipped; a day whose raw files changed (a late upload) is
  re-compacted; days older than ``relist_days`` are not even listed again, so the number of
  R2 requests per run stays flat as history grows.
* The current (incomplete) UTC day is never compacted - it is read from the raw files.
* Raw files are NEVER deleted by this code.
"""

from __future__ import annotations

import gzip
import json
import re
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from .objstore import ObjectStore
from .r2 import R2Config

DATASETS = ("line_status", "poll_log", "arrivals")
MANIFEST_VERSION = 1
_DAY = re.compile(r"dt=(\d{4}-\d{2}-\d{2})/?$")


def utc_today() -> date:
    return datetime.now(UTC).date()


def parse_jsonl(data: bytes, key: str) -> list[dict[str, Any]]:
    if key.endswith(".gz"):
        data = gzip.decompress(data)
    return [json.loads(line) for line in data.decode("utf-8").splitlines() if line.strip()]


def encode_compacted(rows: Iterable[dict[str, Any]]) -> bytes:
    body = "".join(json.dumps(r, separators=(",", ":"), ensure_ascii=False) + "\n" for r in rows)
    return gzip.compress(body.encode("utf-8"), compresslevel=9, mtime=0)


def aggregate_arrivals(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per (poll, line): how many predictions and how many distinct vehicles."""
    agg: dict[tuple[str, str], dict[str, Any]] = {}
    for r in rows:
        k = (r["poll_id"], r.get("line_id") or "")
        a = agg.setdefault(k, {"poll_id": r["poll_id"], "polled_at_utc": r["polled_at_utc"],
                               "line_id": r.get("line_id"), "pre_n_predictions": 0,
                               "_veh": set()})
        a["pre_n_predictions"] += 1
        if r.get("vehicle_id"):
            a["_veh"].add(r["vehicle_id"])
    out = []
    for k in sorted(agg):
        a = agg[k]
        a["pre_n_vehicles"] = len(a.pop("_veh"))
        out.append(a)
    return out


@dataclass
class CompactStats:
    compacted: list[str] = field(default_factory=list)  # "dataset/day"
    unchanged: int = 0
    skipped_old: int = 0
    rows_in: int = 0
    bytes_out: int = 0

    def summary(self) -> str:
        return (f"compacted {len(self.compacted)} day-files, {self.unchanged} unchanged, "
                f"{self.skipped_old} old days not re-listed")


class Compactor:
    def __init__(self, store: ObjectStore, cfg: R2Config,
                 today: Callable[[], date] = utc_today, relist_days: int = 3,
                 now: Callable[[], datetime] = lambda: datetime.now(UTC)):
        self.store, self.cfg = store, cfg
        self.today, self.relist_days, self.now = today, relist_days, now

    # ---- keys ---------------------------------------------------------------------------
    @property
    def manifest_key(self) -> str:
        return f"{self.cfg.compacted_prefix}/manifest.json"

    def compacted_key(self, dataset: str, day: str) -> str:
        return f"{self.cfg.compacted_prefix}/{dataset}/dt={day}/compacted.jsonl.gz"

    # ---- manifest -----------------------------------------------------------------------
    def load_manifest(self) -> dict[str, Any]:
        if self.store.head(self.manifest_key) is None:
            return {"version": MANIFEST_VERSION, "days": {}}
        m = json.loads(self.store.get(self.manifest_key))
        if m.get("version") != MANIFEST_VERSION:
            raise RuntimeError("Unknown compaction manifest version; refusing to guess.")
        return m

    def _save_manifest(self, m: dict[str, Any]) -> None:
        self.store.put(self.manifest_key, json.dumps(m, indent=1, sort_keys=True).encode(),
                       "application/json")

    # ---- compaction ---------------------------------------------------------------------
    def run(self, rescan_all: bool = False) -> CompactStats:
        stats = CompactStats()
        manifest = self.load_manifest()
        today = self.today()
        changed = False
        for ds in DATASETS:
            for pref in sorted(self.store.list_prefixes(f"{self.cfg.raw_prefix}/{ds}/")):
                m = _DAY.search(pref)
                if not m:
                    continue
                day = m.group(1)
                d = date.fromisoformat(day)
                if d >= today:
                    continue  # incomplete day: stays in raw
                entry = manifest["days"].get(f"{ds}/{day}")
                if entry and (today - d).days > self.relist_days and not rescan_all:
                    stats.skipped_old += 1
                    continue
                objs = [o for o in self.store.list(pref) if ".jsonl" in o.key]
                if not objs:
                    continue
                n, nbytes = len(objs), sum(o.size for o in objs)
                if entry and entry["n_source"] == n and entry["source_bytes"] == nbytes:
                    stats.unchanged += 1
                    continue
                rows: list[dict[str, Any]] = []
                for o in sorted(objs, key=lambda o: o.key):
                    rows += parse_jsonl(self.store.get(o.key), o.key)
                stats.rows_in += len(rows)
                if ds == "arrivals":
                    rows = aggregate_arrivals(rows)
                body = encode_compacted(rows)
                self.store.put(self.compacted_key(ds, day), body)
                manifest["days"][f"{ds}/{day}"] = {
                    "n_source": n, "source_bytes": nbytes, "rows": len(rows),
                    "bytes": len(body), "compacted_at": self.now().isoformat(timespec="seconds")}
                stats.compacted.append(f"{ds}/{day}")
                stats.bytes_out += len(body)
                changed = True
        if changed:
            self._save_manifest(manifest)
        return stats

    # ---- build input --------------------------------------------------------------------
    def fetch_for_build(self, dest: Path, workers: int = 8) -> dict[str, int]:
        """Download everything dbt needs into ``dest/raw``: all compacted days, plus the raw
        files of days that are not compacted (normally just today)."""
        dest = Path(dest)
        manifest = self.load_manifest()
        wanted: list[tuple[str, Path]] = []
        cp = f"{self.cfg.compacted_prefix}/"
        for o in self.store.list(cp):
            if o.key.endswith("/compacted.jsonl.gz"):
                wanted.append((o.key, dest / "raw" / o.key[len(cp):]))
        n_compacted = len(wanted)
        for ds in DATASETS:
            for pref in self.store.list_prefixes(f"{self.cfg.raw_prefix}/{ds}/"):
                m = _DAY.search(pref)
                if not m or f"{ds}/{m.group(1)}" in manifest["days"]:
                    continue
                for o in self.store.list(pref):
                    if ".jsonl" in o.key:
                        wanted.append((o.key, dest / "raw" / o.key[len(self.cfg.raw_prefix) + 1:]))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(lambda kd: self.store.download(*kd), wanted))
        return {"compacted_files": n_compacted, "raw_files": len(wanted) - n_compacted}
