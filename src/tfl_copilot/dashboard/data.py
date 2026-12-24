"""Read-only queries for the dashboard (DuckDB -> pandas). No Streamlit imports here, so the
functions are easy to test."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import duckdb
import pandas as pd

from ..agent.executor import open_readonly


class WarehouseBusy(RuntimeError):
    """dbt currently holds the write lock on the database file."""


class WarehouseMissing(RuntimeError):
    pass


def query(db_path: Path | str, sql: str, params: list | None = None) -> pd.DataFrame:
    if not Path(db_path).exists():
        raise WarehouseMissing(str(db_path))
    try:
        con = open_readonly(db_path)
    except duckdb.IOException as exc:  # "Could not set lock on file"
        raise WarehouseBusy(str(exc)) from exc
    try:
        return con.execute(sql, params or []).df()
    finally:
        con.close()


def data_origin(db_path: Path | str) -> str | None:
    try:
        df = query(db_path, "select source from main.data_origin")
    except (duckdb.Error, WarehouseMissing, WarehouseBusy):
        return None
    return str(df["source"].iloc[0]) if len(df) else None


def coverage_summary(db) -> pd.DataFrame:
    return query(db, """
        select coalesce(sum(n_status_polls), 0) as n_polls,
               coalesce(sum(covered_minutes), 0) as covered_minutes,
               coalesce(sum(unobserved_minutes), 0) as unobserved_minutes,
               min(first_poll_utc) as first_poll_utc, max(last_poll_utc) as last_poll_utc,
               count(*) as n_days,
               coalesce(sum(failed_status_calls), 0) as failed_status_calls
        from marts.mart_data_coverage_daily""")


def current_status(db) -> pd.DataFrame:
    return query(db, """
        select line_id, line_name, mode_name, observed_at_utc, status_severity_description,
               status_class, is_disrupted, reason
        from marts.mart_current_status order by mode_name, line_name""")


def date_bounds(db) -> tuple[date, date] | None:
    df = query(db, "select min(local_date) as a, max(local_date) as b from "
                   "marts.mart_line_reliability_daily")
    if df.empty or pd.isna(df["a"].iloc[0]):
        return None
    return pd.Timestamp(df["a"].iloc[0]).date(), pd.Timestamp(df["b"].iloc[0]).date()


def _day_filter(daytype: str) -> str:
    return {"All days": "", "Weekdays": "and not is_weekend", "Weekends": "and is_weekend"}[daytype]


def reliability_by_line(db, start: date, end: date, daytype: str) -> pd.DataFrame:
    return query(db, f"""
        select line_id, line_name, mode_name,
               sum(open_minutes) as open_minutes,
               sum(disrupted_minutes) as disrupted_minutes,
               sum(planned_closure_minutes) as planned_closure_minutes,
               100.0 * sum(disrupted_minutes) / nullif(sum(open_minutes), 0) as pct_disrupted,
               count(distinct local_date) as n_days
        from marts.mart_line_reliability_daily
        where local_date between ? and ? {_day_filter(daytype)}
        group by all order by pct_disrupted desc nulls last""", [start, end])


def reliability_heatmap(db, start: date, end: date, daytype: str) -> pd.DataFrame:
    return query(db, f"""
        select line_id, line_name, local_hour,
               sum(open_minutes) as open_minutes,
               sum(disrupted_minutes) as disrupted_minutes,
               100.0 * sum(disrupted_minutes) / nullif(sum(open_minutes), 0) as pct_disrupted,
               count(distinct local_date) as n_days
        from marts.mart_line_reliability_hourly
        where local_date between ? and ? {_day_filter(daytype)}
        group by all""", [start, end])


def daily_trend(db, line_id: str, start: date, end: date, daytype: str) -> pd.DataFrame:
    return query(db, f"""
        with line as (
            select local_date, 100.0 * sum(disrupted_minutes) / nullif(sum(open_minutes), 0)
                   as pct_disrupted, sum(open_minutes) as open_minutes
            from marts.mart_line_reliability_daily
            where line_id = ? and local_date between ? and ? {_day_filter(daytype)}
            group by 1),
        net as (
            select local_date, 100.0 * sum(disrupted_minutes) / nullif(sum(open_minutes), 0)
                   as pct_disrupted
            from marts.mart_line_reliability_daily
            where local_date between ? and ? {_day_filter(daytype)} group by 1)
        select l.local_date, l.pct_disrupted as line_pct, n.pct_disrupted as network_pct,
               l.open_minutes
        from line l join net n using (local_date) order by 1""", [line_id, start, end, start, end])


def events(db, start: date, end: date, limit: int = 300) -> pd.DataFrame:
    return query(db, """
        select line_name, mode_name, start_utc, end_utc, start_london, duration_minutes,
               peak_disruption_level, worst_status, reason, is_ongoing
        from marts.mart_disruption_events
        where start_local_date between ? and ? order by start_utc desc limit ?""",
                 [start, end, limit])


def coverage_daily(db) -> pd.DataFrame:
    return query(db, "select * from marts.mart_data_coverage_daily order by local_date")


def gaps(db) -> pd.DataFrame:
    return query(db, "select * from marts.mart_collection_gaps order by gap_start_utc desc")


def service_by_hour(db, line_id: str, start: date, end: date) -> pd.DataFrame:
    return query(db, """
        select local_hour,
               sum(avg_vehicles_tracked * n_arrival_polls) / nullif(sum(n_arrival_polls), 0)
                   as avg_vehicles,
               sum(n_arrival_polls) as n_arrival_polls
        from marts.mart_service_level_hourly
        where line_id = ? and local_date between ? and ? group by 1 order by 1""",
                 [line_id, start, end])
