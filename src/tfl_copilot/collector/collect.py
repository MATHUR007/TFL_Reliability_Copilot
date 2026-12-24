"""One poll cycle (``poll_once``) and the loop around it (``run_loop``).

Raw files keep every field we might need later in a *flat* shape; all interpretation
(what counts as "disrupted", London time, gaps) happens later in dbt - never here.
"""

from __future__ import annotations

import logging
import threading
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from ..config import MODES
from .storage import RawStore
from .tfl_client import TflClient, TflError

log = logging.getLogger(__name__)

# Fallback if the status call fails and we still want to try arrivals.
DEFAULT_LINE_IDS = [
    "bakerloo", "central", "circle", "district", "dlr", "elizabeth", "hammersmith-city",
    "jubilee", "liberty", "lioness", "metropolitan", "mildmay", "northern", "piccadilly",
    "suffragette", "victoria", "waterloo-city", "weaver", "windrush",
]


def utc_now() -> datetime:
    return datetime.now(UTC)


def iso(ts: datetime) -> str:
    """UTC timestamp in a fixed, sortable format (always ends in Z)."""
    return ts.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# ---------------------------------------------------------------------------------------
# Flattening: API JSON -> list of flat dicts
# ---------------------------------------------------------------------------------------
def flatten_status(payload: list[dict], poll_id: str, polled_at: datetime) -> list[dict]:
    rows: list[dict] = []
    for line in payload:
        for idx, st in enumerate(line.get("lineStatuses") or []):
            period = (st.get("validityPeriods") or [{}])[0]
            disruption = st.get("disruption") or {}
            rows.append({
                "poll_id": poll_id,
                "polled_at_utc": iso(polled_at),
                "line_id": line.get("id"),
                "line_name": line.get("name"),
                "mode_name": line.get("modeName"),
                "status_index": idx,
                "status_severity": st.get("statusSeverity"),
                "status_severity_description": st.get("statusSeverityDescription"),
                "reason": st.get("reason"),
                "disruption_category": disruption.get("category"),
                "valid_from_utc": period.get("fromDate"),
                "valid_to_utc": period.get("toDate"),
                "is_now": period.get("isNow"),
                "line_modified_utc": line.get("modified"),
            })
    return rows


def flatten_arrivals(payload: list[dict], poll_id: str, polled_at: datetime) -> list[dict]:
    rows = []
    for p in payload:
        rows.append({
            "poll_id": poll_id,
            "polled_at_utc": iso(polled_at),
            "prediction_id": p.get("id"),
            "line_id": p.get("lineId"),
            "vehicle_id": p.get("vehicleId"),
            "naptan_id": p.get("naptanId"),
            "station_name": p.get("stationName"),
            "platform_name": p.get("platformName"),
            "direction": p.get("direction"),
            "destination_name": p.get("destinationName"),
            "expected_arrival_utc": p.get("expectedArrival"),
            "time_to_station_s": p.get("timeToStation"),
            "current_location": p.get("currentLocation"),
        })
    return rows


# ---------------------------------------------------------------------------------------
# One poll
# ---------------------------------------------------------------------------------------
@dataclass
class PollResult:
    poll_id: str
    polled_at: datetime
    status_ok: bool = False
    arrivals_ok: bool | None = None  # None = not attempted
    n_status_rows: int = 0
    n_arrival_rows: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status_ok and self.arrivals_ok in (True, None)


def aggregate_arrivals(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Reduce row-level arrival predictions to ONE row per (poll, line) with two counts.

    The warehouse only ever uses these counts (predictions per line, distinct vehicles per
    line: ``mart_service_level_hourly``), so the cloud collector stores just them. That turns
    ~2,000 rows (~50 KB) per arrivals poll into ~19 rows (~1 KB) and keeps the git data
    branch small. Rows that are already aggregated pass through unchanged.
    """
    agg: dict[tuple[str, str], dict[str, Any]] = {}
    out: list[dict[str, Any]] = []
    for r in rows:
        if r.get("pre_n_predictions") is not None:
            out.append(r)
            continue
        k = (r["poll_id"], r.get("line_id") or "")
        a = agg.setdefault(k, {"poll_id": r["poll_id"], "polled_at_utc": r["polled_at_utc"],
                               "line_id": r.get("line_id"), "pre_n_predictions": 0,
                               "_veh": set()})
        a["pre_n_predictions"] += 1
        if r.get("vehicle_id"):
            a["_veh"].add(r["vehicle_id"])
    for k in sorted(agg):
        a = agg[k]
        a["pre_n_vehicles"] = len(a.pop("_veh"))
        out.append(a)
    return out


def arrivals_due(now: datetime, every_minutes: int, slot_minutes: int = 10) -> bool:
    """Stateless thinning for ``--once`` runs (GitHub Actions has no memory between runs).

    Arrivals are fetched in the first ``slot_minutes`` of every ``every_minutes`` window of the
    UTC clock, i.e. in about ``slot_minutes / every_minutes`` of the runs. A delayed run simply
    lands in a different slot; some windows may therefore get zero or two samples. That is fine:
    the warehouse averages whatever arrival polls exist.
    """
    if every_minutes <= 0:
        return False
    epoch_minutes = int(now.timestamp() // 60)
    return epoch_minutes % every_minutes < slot_minutes


def poll_once(
    client: TflClient,
    store: RawStore,
    with_arrivals: bool = True,
    now: Callable[[], datetime] = utc_now,
    modes: tuple[str, ...] = MODES,
    aggregate: bool = False,
) -> PollResult:
    """Fetch status (+ optionally arrivals), write raw files, always write a poll-log entry.

    Failures are *recorded*, not hidden: the poll log is how the warehouse later explains
    gaps ("the collector tried and TfL was down" vs "the collector was not running").
    """
    poll_id = uuid.uuid4().hex[:12]
    result = PollResult(poll_id=poll_id, polled_at=now())
    log_rows: list[dict[str, Any]] = []
    line_ids = DEFAULT_LINE_IDS

    # --- status ---
    try:
        fetched = client.line_status(modes)
        stamp = now()  # observation time = when we received the answer
        result.polled_at = stamp
        rows = flatten_status(fetched.data, poll_id, stamp)
        store.write("line_status", rows, stamp, poll_id)
        result.status_ok, result.n_status_rows = True, len(rows)
        line_ids = sorted({r["line_id"] for r in rows if r["line_id"]}) or DEFAULT_LINE_IDS
        log_rows.append(_log_row(poll_id, "status", stamp, True, fetched.http_status,
                                 len(rows), fetched.latency_ms, fetched.attempts, None))
    except TflError as exc:
        result.errors.append(f"status: {exc}")
        log_rows.append(_log_row(poll_id, "status", now(), False, exc.http_status, 0, None,
                                 exc.attempts, str(exc)))

    # --- arrivals ---
    if with_arrivals:
        try:
            fetched = client.arrivals(line_ids)
            stamp = now()
            rows = flatten_arrivals(fetched.data, poll_id, stamp)
            result.arrivals_ok, result.n_arrival_rows = True, len(rows)
            if aggregate:  # cloud: keep only the per-line counts the warehouse uses
                rows = aggregate_arrivals(rows)
            store.write("arrivals", rows, stamp, poll_id, compress=True)  # [] at night: no file
            log_rows.append(_log_row(poll_id, "arrivals", stamp, True, fetched.http_status,
                                     len(rows), fetched.latency_ms, fetched.attempts, None))
        except TflError as exc:
            result.arrivals_ok = False
            result.errors.append(f"arrivals: {exc}")
            log_rows.append(_log_row(poll_id, "arrivals", now(), False, exc.http_status, 0, None,
                                     exc.attempts, str(exc)))

    store.write("poll_log", log_rows, result.polled_at, poll_id)
    return result


def _log_row(poll_id, endpoint, ts, ok, http_status, n, latency_ms, attempts, error) -> dict:
    return {
        "poll_id": poll_id,
        "polled_at_utc": iso(ts),
        "endpoint": endpoint,
        "ok": ok,
        "http_status": http_status,
        "n_records": n,
        "latency_ms": latency_ms,
        "attempts": attempts,
        "error": error,
    }


# ---------------------------------------------------------------------------------------
# Loop
# ---------------------------------------------------------------------------------------
def run_loop(
    client: TflClient,
    store: RawStore,
    interval_s: float,
    max_polls: int | None = None,
    arrivals_every: int = 2,
    stop: threading.Event | None = None,
    now: Callable[[], datetime] = utc_now,
    monotonic: Callable[[], float] | None = None,
) -> list[PollResult]:
    """Poll forever (or ``max_polls`` times) on a fixed cadence.

    Cadence uses a monotonic clock and a fixed schedule (next = previous + interval), so a
    slow poll does not make the schedule drift; if we fall behind we skip missed ticks
    instead of firing a burst of requests.
    """
    import time

    monotonic = monotonic or time.monotonic
    stop = stop or threading.Event()
    results: list[PollResult] = []
    n = 0
    next_tick = monotonic()
    while not stop.is_set():
        with_arrivals = arrivals_every > 0 and n % arrivals_every == 0
        res = poll_once(client, store, with_arrivals=with_arrivals, now=now)
        results.append(res)
        n += 1
        level = logging.INFO if res.ok else logging.WARNING
        log.log(level, "poll %s ok=%s status_rows=%d arrival_rows=%d %s", res.poll_id, res.ok,
                res.n_status_rows, res.n_arrival_rows, "; ".join(res.errors))
        if max_polls is not None and n >= max_polls:
            break
        next_tick += interval_s
        t = monotonic()
        if next_tick < t:  # fell behind: skip missed ticks
            missed = int((t - next_tick) // interval_s) + 1
            next_tick += missed * interval_s
        stop.wait(max(0.0, next_tick - monotonic()))
    return results
