"""Check the dbt marts against an INDEPENDENT pandas computation from the raw files."""

import json
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
import pytest

MAX_GAP = 15.0
CLASS = {20: "closed", 10: "good", 18: "good", 9: "disrupted", 7: "disrupted", 3: "disrupted",
         6: "disrupted", 2: "disrupted", 5: "planned"}
RANK = {"closed": 0, "good": 1, "planned": 3, "disrupted": 6}


def load_raw(raw_dir: Path) -> pd.DataFrame:
    rows = []
    for f in sorted((raw_dir / "line_status").rglob("*.jsonl")):
        rows += [json.loads(line) for line in f.read_text().splitlines()]
    df = pd.DataFrame(rows)
    df["ts"] = pd.to_datetime(df["polled_at_utc"], utc=True)
    df["cls"] = df["status_severity"].map(CLASS)
    df["rank"] = df["cls"].map(RANK)
    worst = df.sort_values("rank").groupby(["poll_id", "line_id"]).tail(1)
    polls = worst[["poll_id", "ts"]].drop_duplicates().sort_values("ts")
    nxt = polls["ts"].shift(-1)
    gap = (nxt - polls["ts"]).dt.total_seconds() / 60
    polls["covered"] = np.where(gap.isna(), 0.0, np.minimum(gap, MAX_GAP))
    # split each covered interval at the next hour boundary (independent of the SQL version)
    polls["end"] = polls["ts"] + pd.to_timedelta(polls["covered"], unit="min")
    polls["hour_end"] = polls["ts"].dt.floor("h") + pd.Timedelta(hours=1)
    first = polls.assign(bucket=polls["ts"],
                         minutes=(polls[["end", "hour_end"]].min(axis=1) - polls["ts"])
                         .dt.total_seconds() / 60)
    crossing = polls[polls["end"] > polls["hour_end"]]
    second = crossing.assign(bucket=crossing["hour_end"],
                             minutes=(crossing["end"] - crossing["hour_end"])
                             .dt.total_seconds() / 60)
    pieces = pd.concat([first, second])[["poll_id", "bucket", "minutes"]]
    out = worst.merge(pieces, on="poll_id")
    out["covered"] = out["minutes"]
    local = out["bucket"].dt.tz_convert("Europe/London")
    out["local_date"] = local.dt.date
    out["local_hour"] = local.dt.hour
    return out


@pytest.fixture(scope="module")
def raw(synth):
    return load_raw(synth.raw_dir)


@pytest.fixture(scope="module")
def con(synth):
    c = duckdb.connect(str(synth.db_path), read_only=True)
    yield c
    c.close()


def test_pct_disrupted_matches_independent_calculation(raw, con):
    for line in ["northern", "waterloo-city", "dlr", "metropolitan"]:
        d = raw[raw["line_id"] == line]
        opened = d[d["cls"] != "closed"]["covered"].sum()
        dis = d[d["cls"] == "disrupted"]["covered"].sum()
        mart = con.execute("select 100.0*sum(disrupted_minutes)/sum(open_minutes) "
                           "from marts.mart_line_reliability_daily where line_id = ?",
                           [line]).fetchone()[0]
        assert mart == pytest.approx(100 * dis / opened, rel=1e-9), line


def test_hourly_observed_minutes_match_per_london_hour_including_dst(raw, con):
    expected = (raw[raw["line_id"] == "central"].groupby(["local_date", "local_hour"])["covered"]
                .sum())
    mart = con.execute("select local_date, local_hour, observed_minutes from "
                       "marts.mart_line_reliability_hourly where line_id = 'central'").df()
    mart_s = mart.set_index([mart["local_date"].dt.date, "local_hour"])["observed_minutes"]
    pd.testing.assert_series_equal(mart_s.sort_index(), expected.sort_index(),
                                   check_names=False, check_exact=False, rtol=1e-9)


def test_spring_forward_day_has_no_01_00_local_hour(con):
    hours = {r[0] for r in con.execute(
        "select local_hour from marts.mart_line_reliability_hourly "
        "where line_id = 'central' and local_date = DATE '2026-03-29'").fetchall()}
    assert 1 not in hours and 0 in hours and 2 in hours  # the clocks skipped 01:00-02:00


def test_closed_hours_are_not_disruption(con):
    n = con.execute("select count(*) from marts.mart_line_reliability_hourly "
                    "where open_minutes = 0 and pct_disrupted is not null").fetchone()[0]
    assert n == 0
    # overnight (local 02:00) nothing is ever open or disrupted
    row = con.execute("select sum(open_minutes), sum(disrupted_minutes) from "
                      "marts.mart_line_reliability_hourly where local_hour = 2").fetchone()
    assert row[0] == 0 and row[1] == 0


def test_waterloo_city_is_closed_on_sundays(con):
    open_min = con.execute("select coalesce(sum(open_minutes),0) from "
                           "marts.mart_line_reliability_daily where line_id = 'waterloo-city' "
                           "and day_of_week = 7").fetchone()[0]
    # a poll made just before midnight Saturday holds its status for <= 15 min, so a sliver
    # (here a few minutes in total across all Sundays) can spill past midnight by design
    assert open_min < 5


def test_the_three_designed_outages_are_detected_as_gaps(con):
    gaps = con.execute("select gap_minutes from marts.mart_collection_gaps "
                       "order by gap_start_utc").fetchall()
    mins = [g[0] for g in gaps]
    assert len(mins) == 3
    assert 350 < mins[0] < 380 and 35 < mins[1] < 45 and 1490 < mins[2] < 1520


def test_gaps_are_unobserved_not_good_or_bad(con):
    # on the day of the 6h outage the observed minutes fall short of 24h by about that gap
    row = con.execute("select coverage_pct, unobserved_minutes from "
                      "marts.mart_data_coverage_daily where local_date = DATE '2026-03-21'"
                      ).fetchone()
    assert row[0] < 80 and 340 < row[1] < 360
    # no hourly row claims more observed minutes than an hour
    assert con.execute("select max(observed_minutes) from "
                       "marts.mart_line_reliability_hourly").fetchone()[0] <= 60.0001


def test_events_never_cross_a_collection_gap(con):
    # the 25h outage starts 2026-04-04 ~11:54 UTC: no event may span it
    n = con.execute("select count(*) from marts.mart_disruption_events where start_utc < "
                    "TIMESTAMP '2026-04-04 11:50:00' and end_utc > TIMESTAMP '2026-04-04 13:00:00'"
                    ).fetchone()[0]
    assert n == 0


def test_ml_labels_are_null_when_future_window_not_observed(con):
    # rows in the final hour of data cannot have a full 60 min look-ahead
    # the last poll of the dataset has no future at all; the last 40 minutes cannot have 50
    # observed future minutes, so any still-open row there must be unlabelled
    n = con.execute("select count(*) from ml.ml_disruption_examples where polled_at_utc > "
                    "(select max(polled_at_utc) from intermediate.int_line_poll_intervals) "
                    "- interval 40 minute and label_onset_next_60m is not null").fetchone()[0]
    assert n == 0


def test_data_origin_is_stamped_synthetic(con):
    assert con.execute("select source, label from main.data_origin").fetchone() == (
        "synthetic", "SYNTHETIC DEMO DATA")
