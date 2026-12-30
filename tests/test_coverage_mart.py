"""Coverage per London day on SPARSE data, through the real dbt models."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import duckdb
import pytest

from tfl_copilot.cloud.publish import work_source
from tfl_copilot.collector.collect import poll_once
from tfl_copilot.collector.storage import LocalStore
from tfl_copilot.collector.tfl_client import FetchResult

pytestmark = pytest.mark.slow

STATUS = [{"id": "victoria", "name": "Victoria", "modeName": "tube",
           "lineStatuses": [{"statusSeverity": 10, "statusSeverityDescription": "Good Service"}]}]


class FakeTfl:
    def line_status(self, modes):
        return FetchResult(STATUS, 200, 1, 5)

    def arrivals(self, line_ids):
        return FetchResult([{"id": "p", "lineId": "victoria", "vehicleId": "v1"}], 200, 1, 5)


def t(day, hour, minute=0):
    return datetime(2026, 3, day, hour, minute, tzinfo=UTC)


@pytest.fixture(scope="module")
def db(tmp_path_factory):
    from tfl_copilot.cloud.publish import run_dbt_in_subprocess

    base = tmp_path_factory.mktemp("sparse")
    store = LocalStore(base / "data" / "raw", compress_all=True)
    times = [t(26, 18)]                                   # one poll, then nothing on the 27th
    times += [t(28, 10) + timedelta(minutes=5 * i) for i in range(12)]   # a full hour on the 28th
    times += [t(28, 23, 55), t(29, 0, 5), t(30, 6)]       # 29 March 2026: clocks go forward
    for when in times:
        poll_once(FakeTfl(), store, with_arrivals=True, now=lambda w=when: w, aggregate=True)
    assert run_dbt_in_subprocess(base / "data", base / "work") == 0  # models AND dbt tests
    con = duckdb.connect(str(work_source(base / "data", base / "work").db_path), read_only=True)
    yield con
    con.close()


def rows(db):
    q = ("select local_date, n_status_polls, covered_minutes, unobserved_minutes, coverage_pct, "
         "longest_gap_minutes from marts.mart_data_coverage_daily order by 1")
    return {r[0]: r[1:] for r in db.execute(q).fetchall()}


def test_every_day_has_a_row_and_adds_up_to_the_length_of_that_day(db):
    r = rows(db)
    assert list(r) == [date(2026, 3, d) for d in (26, 27, 28, 29, 30)]
    window = {d.day: round(v[1] + v[2]) for d, v in r.items()}
    # first day from 18:00; 30 March London (BST) starts 29th 23:00 UTC, last poll at 06:00 UTC
    assert window == {26: 360, 27: 1440, 28: 1440, 29: 1380, 30: 420}


def test_a_day_without_polls_is_zero_percent_not_missing(db):
    polls, covered, unobserved, pct, longest = rows(db)[date(2026, 3, 27)]
    assert (polls, covered, pct) == (0, 0.0, 0.0) and unobserved == pytest.approx(1440)
    assert longest == pytest.approx(40 * 60)  # the gap that spans the whole day


def test_sparse_days_are_reported_as_mostly_unobserved(db):
    r = rows(db)
    # 26th: one poll vouches for 15 of the 360 minutes since collection began
    assert r[date(2026, 3, 26)][3] == pytest.approx(100 * 15 / 360)
    # 28th: 12 polls 5 minutes apart (55 + 15) plus the 23:55 poll (10 minutes to the next)
    assert r[date(2026, 3, 28)][1] == pytest.approx(75)
    assert r[date(2026, 3, 28)][3] == pytest.approx(100 * 75 / 1440)


def test_handover_between_two_runs_beyond_15_minutes_is_unobserved(db):
    # 00:05 to 06:00 next day: the poll speaks for 15 minutes, the rest is unobserved
    got = db.execute("select observed_minutes, unobserved_minutes from "
                     "intermediate.int_line_poll_intervals where polled_at_utc = "
                     "TIMESTAMP '2026-03-29 00:05:00'").fetchone()
    assert got[0] == pytest.approx(15) and got[1] == pytest.approx(29 * 60 + 55 - 15)
