"""The execution layer must hold even if the SQL guard were bypassed: these tests call the
executor directly with hostile SQL."""

import pytest

from tfl_copilot.agent.executor import QueryFailed, QueryTimeout, run_select


@pytest.mark.parametrize("sql", [
    "insert into marts.dim_line select * from marts.dim_line",
    "delete from marts.dim_line",
    "drop table marts.dim_line",
    "create table marts.x as select 1",
    "update marts.dim_line set line_name = 'x'",
])
def test_connection_is_read_only(synth, sql):
    with pytest.raises(QueryFailed):
        run_select(synth.db_path, sql)


@pytest.mark.parametrize("sql", [
    "select * from read_csv('C:/Windows/win.ini')",
    "select * from read_text('C:/Windows/win.ini')",
    "select * from glob('C:/*')",
    "copy (select 1) to 'C:/Users/Public/x.csv'",
    "attach 'C:/Users/Public/x.duckdb' as x",
    "install httpfs",
])
def test_external_access_is_disabled(synth, sql):
    with pytest.raises(QueryFailed):
        run_select(synth.db_path, sql)


def test_configuration_is_locked(synth):
    with pytest.raises(QueryFailed):
        run_select(synth.db_path, "set enable_external_access = true")


def test_row_cap_applies(synth):
    r = run_select(synth.db_path, "select * from marts.mart_line_reliability_hourly",
                   max_rows=5)
    assert len(r.rows) == 5 and r.truncated


def test_timeout_interrupts_runaway_query(synth):
    sql = ("select count(*) from marts.mart_line_reliability_hourly a, "
           "marts.mart_line_reliability_hourly b, marts.mart_line_reliability_hourly c")
    with pytest.raises(QueryTimeout):
        run_select(synth.db_path, sql, timeout_s=1.0)


def test_normal_query_works(synth):
    r = run_select(synth.db_path, "select count(*) as n from marts.dim_line")
    assert r.columns == ["n"] and r.rows == [(19,)]
