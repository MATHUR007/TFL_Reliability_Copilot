import pytest

from tfl_copilot.agent.sql_guard import ALLOWED_TABLES, validate_sql

GOOD = [
    "SELECT * FROM marts.mart_current_status",
    "select line_name from dim_line",
    "WITH a AS (SELECT * FROM mart_current_status) SELECT * FROM a",
    "SELECT line_id, SUM(disrupted_minutes) FROM mart_line_reliability_daily GROUP BY 1",
    "SELECT a.line_id FROM dim_line a JOIN mart_current_status b USING (line_id)",
    "SELECT line_name FROM dim_line UNION ALL SELECT line_name FROM dim_line",
    "select 'a;b' as x from dim_line",
    "select * from mart_current_status -- ; drop table dim_line",
    "FROM dim_line",
]

BAD = {
    "multiple_statements": ["select 1; select 2", "select * from dim_line; drop table dim_line"],
    "not_select": ["drop table dim_line", "delete from dim_line", "update dim_line set a=1",
                   "insert into dim_line values (1)", "create table x as select 1",
                   "copy (select 1) to 'x.csv'", "attach 'x.db'", "pragma database_list",
                   "set enable_external_access=true", "install httpfs", "load httpfs",
                   "describe dim_line", "show tables", "call pragma_version()"],
    "table_function": ["select * from read_csv('C:/x.csv')", "select * from read_parquet('x')",
                       "select * from glob('*')", "select * from duckdb_tables()",
                       "select * from range(10)", "select * from dim_line, read_json('x') j"],
    "table_not_allowed": ["select * from 'C:/x.csv'", "select * from mart_secret",
                          "select * from dim_line d join users u on 1=1"],
    "schema_not_allowed": ["select * from information_schema.tables", "select * from main.t",
                           "select * from raw.line_status",
                           "select * from ml.ml_disruption_examples",
                           "select * from staging.stg_line_status"],
    "forbidden_function": ["select getenv('PATH')", "select current_setting('x')",
                           "select read_text('x')", "select * from dim_line where "
                           "line_id = getenv('X')"],
    "catalog_access": ["select * from other.marts.dim_line"],
    "empty": ["", "   ", ";"],
    "parse_error": ["select from where"],
}


@pytest.mark.parametrize("sql", GOOD)
def test_good_queries_pass(sql):
    r = validate_sql(sql)
    assert r.ok, r.reason
    assert "LIMIT 200" in r.sql


@pytest.mark.parametrize("code,sql", [(c, s) for c, ss in BAD.items() for s in ss])
def test_bad_queries_blocked_with_reason(code, sql):
    r = validate_sql(sql)
    assert not r.ok and r.reason
    assert r.code == code, f"{sql!r} -> {r.code}"


def test_comments_are_stripped_from_executed_sql():
    r = validate_sql("select * from dim_line -- ; drop table x")
    assert r.ok and "drop" not in r.sql.lower()


def test_tables_are_qualified_with_marts_schema():
    r = validate_sql("select * from dim_line d join mart_current_status s using (line_id)")
    assert "marts.dim_line" in r.sql and "marts.mart_current_status" in r.sql


def test_cte_name_may_not_smuggle_a_forbidden_table():
    r = validate_sql("with x as (select * from raw.line_status) select * from x")
    assert not r.ok and r.code == "schema_not_allowed"


def test_cte_shadowing_does_not_hide_real_forbidden_table():
    r = validate_sql("with dim_line as (select 1 as a) select * from users")
    assert not r.ok


def test_limit_is_capped_and_added():
    assert validate_sql("select * from dim_line limit 100000", max_rows=50).sql.endswith("LIMIT 50")
    assert validate_sql("select * from dim_line limit 5", max_rows=50).sql.endswith("LIMIT 5")
    assert validate_sql("select * from dim_line", max_rows=50).sql.endswith("LIMIT 50")


def test_very_long_sql_rejected():
    assert validate_sql("select " + "1," * 5000 + "1").code == "too_long"


def test_unicode_and_quote_tricks_do_not_bypass_table_allowlist():
    for sql in ['select * from "dim_line; drop table x"', "select * from `x`",
                "select * from dim_line\u202e"]:
        r = validate_sql(sql)
        assert (not r.ok) or "drop" not in r.sql.lower().replace("-- ", "")


def test_allowlist_is_only_marts():
    assert all(t.startswith(("mart_", "dim_")) for t in ALLOWED_TABLES)


@pytest.mark.parametrize("sql", ["export database 'x'", "selec * frm x", "vacuum", "checkpoint",
                                 "begin; select 1; commit", "select * from dim_line; --"
                                 " ; attach 'x'"])
def test_other_oddities_are_blocked_whatever_the_reason(sql):
    assert not validate_sql(sql).ok
