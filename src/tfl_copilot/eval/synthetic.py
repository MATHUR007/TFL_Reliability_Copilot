"""SYNTHETIC data generator - computer-made data, NOT real TfL observations.

Why it exists
-------------
* The real collector has only just started, so there is no history to test on.
* The evaluation harness needs a *fixed* dataset so expected answers can be computed
  by reference SQL and compared run after run.

How it is kept apart from real data
-----------------------------------
* it writes under ``data_synthetic/`` (never ``data/``), ``poll_id`` values start with
  ``synth`` and a ``MANIFEST.json`` / ``SYNTHETIC_README.txt`` are written next to the files;
* the warehouse for it is a different DuckDB file (``tfl_synthetic.duckdb``) with a
  ``main.data_origin`` table saying "synthetic";
* the dashboard shows a banner whenever it is pointed at it.
Numbers computed from this data are test inputs, never findings about London.

The simulator is deliberately simple but has the quirks the pipeline must cope with:
closed overnight hours in *London local time* (the window crosses the 29 March 2026 clock
change), Waterloo & City closed on Sundays, planned part-closures on some weekends, several
statuses at once, clustered disruptions, collection outages, failed polls and jittery
poll times.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd

from ..collector.collect import iso
from ..collector.storage import LocalStore, encode_rows
from ..config import DataSource, get_source

SEED = 20260316
START_UTC = datetime(2026, 3, 16, 0, 0, tzinfo=UTC)  # a Monday
DEFAULT_DAYS = 28
POLL_MINUTES = 5
ARRIVALS_EVERY_N_POLLS = 6  # every 30 minutes (real collector default is every 2nd poll)

# line_id: (name, mode, base disruptions per open hour, typical vehicles tracked)
LINES: dict[str, tuple[str, str, float, int]] = {
    "bakerloo": ("Bakerloo", "tube", 0.16, 9),
    "central": ("Central", "tube", 0.20, 16),
    "circle": ("Circle", "tube", 0.14, 10),
    "district": ("District", "tube", 0.18, 15),
    "hammersmith-city": ("Hammersmith & City", "tube", 0.12, 8),
    "jubilee": ("Jubilee", "tube", 0.15, 14),
    "metropolitan": ("Metropolitan", "tube", 0.13, 11),
    "northern": ("Northern", "tube", 0.22, 18),
    "piccadilly": ("Piccadilly", "tube", 0.17, 15),
    "victoria": ("Victoria", "tube", 0.10, 13),
    "waterloo-city": ("Waterloo & City", "tube", 0.05, 3),
    "dlr": ("DLR", "dlr", 0.09, 12),
    "elizabeth": ("Elizabeth line", "elizabeth-line", 0.12, 14),
    "liberty": ("Liberty", "overground", 0.08, 3),
    "lioness": ("Lioness", "overground", 0.08, 4),
    "mildmay": ("Mildmay", "overground", 0.09, 5),
    "suffragette": ("Suffragette", "overground", 0.10, 5),
    "weaver": ("Weaver", "overground", 0.10, 6),
    "windrush": ("Windrush", "overground", 0.11, 7),
}

# (status_severity, description, probability) for a new disruption
SEVERITIES = [
    (9, "Minor Delays", 0.55),
    (7, "Reduced Service", 0.15),
    (3, "Part Suspended", 0.10),
    (6, "Severe Delays", 0.12),
    (2, "Suspended", 0.08),
]
REASONS = {
    9: "{n} Line: Minor delays due to an earlier signalling problem (synthetic).",
    7: "{n} Line: Reduced service due to train cancellations (synthetic).",
    3: "{n} Line: Part suspended due to a faulty train (synthetic).",
    6: "{n} Line: Severe delays due to a customer incident (synthetic).",
    2: "{n} Line: Suspended due to a power failure (synthetic).",
}

# Collector outages (start_hours_from_start, end_hours_from_start): no polls at all.
OUTAGES_H = [(5 * 24 + 2.0, 5 * 24 + 8.0), (11 * 24 + 14.2, 11 * 24 + 14.8),
             (19 * 24 + 12.0, 20 * 24 + 13.0)]
FAILED_POLL_RATE = 0.01  # polls where TfL returned 503 after all retries


def _severity_choice(rng: np.random.Generator) -> int:
    codes = [s[0] for s in SEVERITIES]
    probs = [s[2] for s in SEVERITIES]
    return int(rng.choice(codes, p=probs))


class _Local:
    """London local time pieces as plain ints (much faster than pandas objects in a hot loop)."""

    __slots__ = ("day", "dayofweek", "hour", "minute")

    def __init__(self, hour: int, minute: int, dayofweek: int, day: int):
        self.hour, self.minute, self.dayofweek, self.day = hour, minute, dayofweek, day


def _closed(line: str, local: _Local) -> bool:
    h = local.hour + local.minute / 60
    if line == "waterloo-city" and local.dayofweek == 6:  # closed all Sunday
        return True
    return 0.5 <= h < 5.0


def _planned_part_closure(line: str, local: _Local) -> bool:
    # Metropolitan and Circle have part-closures on the 2nd and 3rd Saturdays, 8:00-22:00.
    return (line in ("metropolitan", "circle") and local.dayofweek == 5
            and 8 <= local.day < 22 and 8 <= local.hour < 22)


def _hour_multiplier(local_hour: int, weekend: bool) -> float:
    if weekend:
        return 0.7 if 9 <= local_hour <= 20 else 0.4
    if 7 <= local_hour <= 9 or 16 <= local_hour <= 19:
        return 2.0
    if 10 <= local_hour <= 15:
        return 1.0
    return 0.5


def generate(out_dir, days: int = DEFAULT_DAYS, seed: int = SEED,
             start: datetime = START_UTC) -> dict:
    """Write the synthetic raw files and return the manifest."""
    rng = np.random.default_rng(seed)
    store = LocalStore(out_dir)

    # nominal poll grid with jitter, outages removed, a few failed polls
    n_steps = days * 24 * 60 // POLL_MINUTES
    nominal = [start + timedelta(minutes=POLL_MINUTES * k) for k in range(n_steps)]
    jitter = rng.uniform(0, 40, size=n_steps)
    polls = []  # (k, polled_at, poll_id, failed)
    for k, (t, j) in enumerate(zip(nominal, jitter, strict=True)):
        hrs = (t - start).total_seconds() / 3600
        if any(a <= hrs < b for a, b in OUTAGES_H):
            continue
        failed = bool(rng.random() < FAILED_POLL_RATE)
        polls.append((k, t + timedelta(seconds=float(j)), f"synth{k:06d}", failed))

    idx = pd.DatetimeIndex([p[1] for p in polls]).tz_convert("Europe/London")
    locals_ = [_Local(h, m, d, dd) for h, m, d, dd in
               zip(idx.hour, idx.minute, idx.dayofweek, idx.day, strict=True)]

    # per line state machine
    status_rows: dict[str, list] = {}  # hour key -> rows
    arrivals_rows: dict[str, list] = {}
    log_rows: dict[str, list] = {}
    state: dict[str, tuple[int, int] | None] = dict.fromkeys(LINES)  # (steps_left, severity)

    def hour_key(ts: datetime) -> str:  # (named "hour" for history; files are per UTC day)
        return ts.strftime("%Y-%m-%d")

    # pre-compute the status per (poll index, line) for ALL polls (failed polls still advance
    # the underlying world; we just do not observe them)
    per_poll: list[dict[str, list[tuple[int, str]]]] = []
    for i, (_k, _t, _pid, _failed) in enumerate(polls):
        local = locals_[i]
        weekend = local.dayofweek >= 5
        mult = _hour_multiplier(local.hour, weekend)
        snapshot: dict[str, list[tuple[int, str]]] = {}
        for line, (name, _mode, base, _veh) in LINES.items():
            statuses: list[tuple[int, str]] = []
            if _closed(line, local):
                state[line] = None
                statuses.append((20, f"{name} Line: Service closed (synthetic)."))
            else:
                ev = state[line]
                if ev is None:
                    p = base * mult / 12.0 * (1.0 + 2.0 * (rng.random() < 0.02))
                    if rng.random() < p:
                        steps = max(2, int(rng.lognormal(np.log(5), 0.8)))
                        ev = (steps, _severity_choice(rng))
                if ev is not None:
                    left, sev = ev
                    statuses.append((sev, REASONS[sev].format(n=name)))
                    state[line] = (left - 1, sev) if left > 1 else None
                if _planned_part_closure(line, local):
                    statuses.append((5, f"{name} Line: Part closure for engineering work "
                                        "(synthetic)."))
                if not statuses:
                    statuses.append((10, ""))
            snapshot[line] = statuses
        per_poll.append(snapshot)

    sev_desc = {s[0]: s[1] for s in SEVERITIES} | {5: "Part Closure", 10: "Good Service",
                                                   20: "Service Closed"}
    sev_level = {9: 1, 7: 2, 3: 2, 6: 3, 2: 3}

    for i, (k, t, pid, failed) in enumerate(polls):
        key = hour_key(t)
        if failed:
            log_rows.setdefault(key, []).append({
                "poll_id": pid, "polled_at_utc": iso(t), "endpoint": "status", "ok": False,
                "http_status": 503, "n_records": 0, "latency_ms": None, "attempts": 5,
                "error": "HTTP 503 from /Line/Mode/... (synthetic failure)"})
            continue
        n_rows = 0
        t_iso = iso(t)
        local = locals_[i]
        weekend = local.dayofweek >= 5
        for line, statuses in per_poll[i].items():
            name, mode, _base, _veh = LINES[line]
            for idx, (sev, reason) in enumerate(statuses):
                status_rows.setdefault(key, []).append({
                    "poll_id": pid, "polled_at_utc": t_iso, "line_id": line,
                    "line_name": name, "mode_name": mode, "status_index": idx,
                    "status_severity": sev, "status_severity_description": sev_desc[sev],
                    "reason": reason or None,
                    "disruption_category": "RealTime" if sev not in (10, 20) else None,
                    "valid_from_utc": None, "valid_to_utc": None, "is_now": True,
                    "line_modified_utc": None})
                n_rows += 1
        log_rows.setdefault(key, []).append({
            "poll_id": pid, "polled_at_utc": iso(t), "endpoint": "status", "ok": True,
            "http_status": 200, "n_records": n_rows, "latency_ms": 250, "attempts": 1,
            "error": None})
        # arrivals
        if k % ARRIVALS_EVERY_N_POLLS == 0:
            n_arr = 0
            for line, statuses in per_poll[i].items():
                codes = {s[0] for s in statuses}
                if 20 in codes:
                    continue
                _name, _mode, _base, veh = LINES[line]
                factor = 1.3 if _hour_multiplier(local.hour, weekend) >= 2.0 else 0.8
                level = max((sev_level.get(c, 0) for c in codes), default=0)
                if level >= 2:
                    factor *= 0.6
                n_veh = int(rng.poisson(veh * factor))
                for v in range(n_veh):
                    for j in range(2):
                        tts = int(rng.integers(30, 900))
                        arrivals_rows.setdefault(key, []).append({
                            "poll_id": pid, "polled_at_utc": t_iso,
                            "prediction_id": f"synth-{pid}-{line}-{v}-{j}", "line_id": line,
                            "vehicle_id": f"{line}-{v:02d}", "naptan_id": f"SYNTH{j:03d}",
                            "station_name": f"Synthetic Station {j}",
                            "platform_name": "Platform 1", "direction": "inbound",
                            "destination_name": "Synthetic Terminus",
                            "expected_arrival_utc": iso(t + timedelta(seconds=tts)),
                            "time_to_station_s": tts, "current_location": None})
                        n_arr += 1
            log_rows.setdefault(key, []).append({
                "poll_id": pid, "polled_at_utc": iso(t), "endpoint": "arrivals", "ok": True,
                "http_status": 200, "n_records": n_arr, "latency_ms": 90, "attempts": 1,
                "error": None})

    def flush(dataset: str, rows_by_day: dict[str, list], compress: bool) -> None:
        # One file per UTC day (not per poll like the real collector) to keep the fixture small
        # in file count; the glob in dbt (**/*.jsonl) treats both layouts identically.
        for key, rows in rows_by_day.items():
            day_dir = store.root / dataset / f"dt={key}"
            day_dir.mkdir(parents=True, exist_ok=True)
            name = f"part-synth-{key.replace('-', '')}.jsonl" + (".gz" if compress else "")
            (day_dir / name).write_bytes(encode_rows(rows, compress))

    flush("line_status", status_rows, False)
    flush("poll_log", log_rows, False)
    flush("arrivals", arrivals_rows, True)

    manifest = {
        "SYNTHETIC": True,
        "warning": "Computer-generated data. NOT real TfL observations. Never quote as findings.",
        "seed": seed, "days": days, "start_utc": iso(start),
        "poll_minutes": POLL_MINUTES, "n_polls_observed": len(polls),
        "outages_hours_from_start": OUTAGES_H, "failed_poll_rate": FAILED_POLL_RATE,
        "arrivals_every_n_polls": ARRIVALS_EVERY_N_POLLS,
        "generator": "tfl_copilot.eval.synthetic",
    }
    manifest["fingerprint"] = fingerprint(out_dir)
    (store.root.parent / "MANIFEST.json").write_text(json.dumps(manifest, indent=2))
    (store.root.parent / "SYNTHETIC_README.txt").write_text(
        "SYNTHETIC DATA - generated by tfl_copilot.eval.synthetic.\n"
        "These files are NOT observations of the real TfL network.\n")
    return manifest


def fingerprint(raw_dir) -> str:
    """sha256 over file names + bytes: proves the fixture is byte-identical between runs."""
    h = hashlib.sha256()
    for p in sorted(raw_dir.rglob("*") if hasattr(raw_dir, "rglob") else []):
        if p.is_file():
            h.update(str(p.relative_to(raw_dir)).replace("\\", "/").encode())
            h.update(p.read_bytes())
    return h.hexdigest()


def ensure_synthetic_warehouse(force: bool = False, days: int = DEFAULT_DAYS) -> DataSource:
    """Generate (if needed) and dbt-build the synthetic warehouse; return its DataSource.

    Safe to call repeatedly; skips work if the database is newer than the manifest.
    """
    from ..warehouse.build import run_dbt, write_origin

    src = get_source("synthetic")
    manifest = src.raw_dir.parent / "MANIFEST.json"
    if force or not manifest.exists():
        import shutil

        if src.raw_dir.parent.exists():
            shutil.rmtree(src.raw_dir.parent)
        generate(src.raw_dir, days=days)
    if force or not src.db_path.exists() or src.db_path.stat().st_mtime < manifest.stat().st_mtime:
        if run_dbt(src, ["build"]) != 0:
            raise RuntimeError("dbt build failed on the synthetic fixture")
        write_origin(src)
    return src


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="tfl-synth", description="Generate SYNTHETIC demo data.")
    p.add_argument("--days", type=int, default=DEFAULT_DAYS)
    p.add_argument("--seed", type=int, default=SEED)
    p.add_argument("--build", action="store_true", help="also build the synthetic warehouse")
    p.add_argument("--force", action="store_true", help="regenerate even if present")
    ns = p.parse_args(argv)
    src = get_source("synthetic")
    if ns.build:
        ensure_synthetic_warehouse(force=ns.force, days=ns.days)
        print(f"synthetic warehouse ready: {src.db_path}")
        return 0
    if (src.raw_dir.parent / "MANIFEST.json").exists() and not ns.force:
        print(f"synthetic data already exists in {src.raw_dir.parent} (use --force)")
        return 0
    m = generate(src.raw_dir, days=ns.days, seed=ns.seed)
    print(f"wrote SYNTHETIC data to {src.raw_dir}  fingerprint={m['fingerprint'][:16]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
