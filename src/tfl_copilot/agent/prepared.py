"""Prepared (canned) questions: vetted SQL that runs with NO language model.

They keep the demo useful when there is no API key, when the shared AI budget is used up, or
when Groq is rate limiting. They go through exactly the same guard and read-only executor as
model-written SQL, and they are tested against the fixture so they cannot silently rot.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from .executor import QueryFailed, QueryTimeout, run_select
from .graph import AgentResult
from .sql_guard import validate_sql


@dataclass(frozen=True)
class Prepared:
    id: str
    question: str
    sql: str


PREPARED: tuple[Prepared, ...] = (
    Prepared("share_disrupted", "Which lines spent the largest share of their open time disrupted?",
             "SELECT line_name, "
             "ROUND(100.0 * SUM(disrupted_minutes) / NULLIF(SUM(open_minutes), 0), 1)"
             " AS pct_disrupted, ROUND(SUM(open_minutes) / 60.0, 1) AS open_hours "
             "FROM mart_line_reliability_daily GROUP BY line_name "
             "HAVING SUM(open_minutes) > 0 ORDER BY pct_disrupted DESC, line_name LIMIT 10"),
    Prepared("current_status", "What is the current status of every line?",
             "SELECT line_name, mode_name, status_severity_description, status_class, "
             "observed_at_utc FROM mart_current_status ORDER BY mode_name, line_name"),
    Prepared("events_summary", "How many disruption events have been recorded, and how long do "
             "they last?",
             "SELECT COUNT(*) AS n_events, ROUND(AVG(duration_minutes), 1) AS avg_minutes, "
             "MAX(duration_minutes) AS longest_minutes FROM mart_disruption_events"),
    Prepared("coverage", "How complete is the data collection, day by day?",
             "SELECT local_date, ROUND(coverage_pct, 1) AS coverage_pct, n_status_polls, "
             "ROUND(unobserved_minutes, 0) AS unobserved_minutes FROM mart_data_coverage_daily "
             "ORDER BY local_date DESC LIMIT 14"),
    Prepared("worst_hours", "Which hours of the day are most often disrupted?",
             "SELECT local_hour, "
             "ROUND(100.0 * SUM(disrupted_minutes) / NULLIF(SUM(open_minutes), 0), 1)"
             " AS pct_disrupted, ROUND(SUM(open_minutes), 0) AS open_minutes "
             "FROM mart_reliability_by_hour_of_day GROUP BY local_hour "
             "HAVING SUM(open_minutes) > 0 ORDER BY pct_disrupted DESC, local_hour LIMIT 8"),
    Prepared("longest_events", "What were the longest disruptions?",
             "SELECT line_id, start_london, duration_minutes, worst_status "
             "FROM mart_disruption_events ORDER BY duration_minutes DESC, start_utc LIMIT 5"),
)


def run_prepared(db_path: Path | str, item: Prepared) -> AgentResult:
    started = time.perf_counter()
    base = dict(question=item.question, sql=None, provider="prepared (no AI)",
                latency_s=0.0)
    g = validate_sql(item.sql)
    if not g.ok:  # a bug in this file, not user input
        return AgentResult(status="error", reason=f"Prepared query rejected: {g.reason}", **base)
    try:
        qr = run_select(db_path, g.sql or "")
    except (QueryTimeout, QueryFailed) as exc:
        return AgentResult(status="error", reason=str(exc)[:300], **{**base, "sql": g.sql})
    base.update(sql=g.sql, latency_s=time.perf_counter() - started)
    if not qr.rows:
        return AgentResult(status="no_data", reason="This query returned no rows yet - the "
                           "collected data does not cover it.", **base)
    return AgentResult(
        status="answered", columns=qr.columns, rows=qr.rows, truncated=qr.truncated,
        answer="**Prepared query - no AI involved.** The table below is the exact result of the "
               "SQL shown; nothing was summarised or estimated.", **base)
