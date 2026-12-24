"""SQL guard: treat model-written SQL as UNTRUSTED input.

Defence in depth - the guard is only the first of five layers:
  1. this parser-based guard (single SELECT, allow-listed tables, no file/system functions)
  2. the SQL that actually runs is re-generated from the parsed tree, not the raw string
  3. read-only DuckDB connection
  4. DuckDB ``enable_external_access = false`` (cannot read files / URLs / extensions)
  5. row limit, memory limit and a wall-clock timeout (see executor.py)

We use a real SQL parser (sqlglot) instead of regexes/keyword matching because attackers hide
statements in comments, string literals, quoting tricks and Unicode.
"""

from __future__ import annotations

from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

# The only tables the agent may read. All live in the `marts` schema.
ALLOWED_TABLES: frozenset[str] = frozenset({
    "dim_line",
    "mart_current_status",
    "mart_line_reliability_hourly",
    "mart_line_reliability_daily",
    "mart_reliability_by_hour_of_day",
    "mart_disruption_events",
    "mart_collection_gaps",
    "mart_data_coverage_daily",
    "mart_service_level_hourly",
})
ALLOWED_SCHEMAS = frozenset({"", "marts"})

MAX_SQL_CHARS = 6000
DEFAULT_MAX_ROWS = 200

# Node types that mean "this is not a plain read".
_FORBIDDEN_NODES = {
    "Insert", "Update", "Delete", "Create", "Drop", "Alter", "AlterTable", "Copy", "Command",
    "Set", "Use", "Pragma", "Attach", "Detach", "Install", "LoadData", "Merge", "Transaction",
    "Commit", "Rollback", "TruncateTable", "Grant", "Revoke", "Export", "Into", "Describe",
    "Show", "Analyze", "Kill", "Declare", "Execute", "Summarize",
}
# Function-name prefixes / names that touch files, settings, the network or other tables.
_FORBIDDEN_FUNC_PREFIXES = (
    "read_", "glob", "pragma_", "duckdb_", "query", "sniff_", "parquet_", "iceberg_", "delta_",
    "load_", "install", "write_", "to_parquet", "to_csv", "copy", "which_secret", "getenv",
    "current_setting", "getvariable", "system", "exec", "http", "s3_", "list_files", "scan_",
    "arrow_scan", "from_json_file", "sqlite_", "postgres_", "mysql_", "checkpoint", "force_",
    "pg_", "information_schema", "read",
)


@dataclass(frozen=True)
class GuardResult:
    ok: bool
    sql: str | None = None  # normalised SQL that is safe to run (only when ok)
    reason: str | None = None  # human-readable reason (only when not ok)
    code: str | None = None  # machine-readable category, handy for the eval report


def _fail(code: str, reason: str) -> GuardResult:
    return GuardResult(False, None, reason, code)


def validate_sql(
    sql: str,
    allowed_tables: frozenset[str] = ALLOWED_TABLES,
    max_rows: int = DEFAULT_MAX_ROWS,
) -> GuardResult:
    if sql is None or not str(sql).strip():
        return _fail("empty", "No SQL was produced.")
    sql = str(sql).strip()
    if len(sql) > MAX_SQL_CHARS:
        return _fail("too_long", f"SQL is longer than {MAX_SQL_CHARS} characters.")
    if "\x00" in sql:
        return _fail("bad_chars", "SQL contains NUL characters.")

    try:
        statements = sqlglot.parse(sql, read="duckdb")
    except SqlglotError as exc:
        return _fail("parse_error", f"Not valid DuckDB SQL: {str(exc)[:200]}")
    statements = [s for s in statements if s is not None]
    if len(statements) == 0:
        return _fail("empty", "No SQL statement found.")
    if len(statements) > 1:
        return _fail("multiple_statements", "Only a single SQL statement is allowed.")
    tree = statements[0]

    if not isinstance(tree, exp.Select | exp.SetOperation):
        return _fail("not_select", f"Only SELECT queries are allowed (got {type(tree).__name__}).")

    cte_names = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}

    for node in tree.walk():
        name = type(node).__name__
        if name in _FORBIDDEN_NODES:
            return _fail("forbidden_statement", f"{name} is not allowed in a read-only query.")
        if isinstance(node, exp.Placeholder | exp.Parameter):
            return _fail("parameters", "Query parameters / placeholders are not allowed.")
        if isinstance(node, exp.Table):
            if not isinstance(node.this, exp.Identifier):
                return _fail("table_function",
                             "Table functions and file/URL sources are not allowed.")
            table = node.name.lower()
            schema = (node.args["db"].name.lower() if node.args.get("db") else "")
            catalog = node.args.get("catalog")
            if catalog is not None and catalog.name:
                return _fail("catalog_access", "Cross-database references are not allowed.")
            if table in cte_names and not schema:
                continue  # reference to a CTE defined in this same query
            if schema not in ALLOWED_SCHEMAS:
                return _fail("schema_not_allowed", f"Schema '{schema}' is not allowed.")
            if table not in allowed_tables:
                return _fail("table_not_allowed",
                             f"Table '{node.name}' is not in the allow-list: "
                             f"{', '.join(sorted(allowed_tables))}.")
        if isinstance(node, exp.Func):
            fname = (node.name if isinstance(node, exp.Anonymous) else node.sql_name()).lower()
            if fname.startswith(_FORBIDDEN_FUNC_PREFIXES) or "." in fname:
                return _fail("forbidden_function", f"Function '{fname}' is not allowed.")
        if isinstance(node, exp.Select) and node.args.get("into"):
            return _fail("forbidden_statement", "SELECT ... INTO is not allowed.")

    # Qualify every real table with the marts schema (connections have no search_path set).
    for node in tree.find_all(exp.Table):
        if node.name.lower() in cte_names and not node.args.get("db"):
            continue
        node.set("db", exp.to_identifier("marts"))

    # Row limit: cap (or add) LIMIT on the outermost query.
    limit_node = tree.args.get("limit")
    cap = max_rows
    try:
        current = int(limit_node.expression.name) if limit_node is not None else None
    except (ValueError, AttributeError):
        current = None
    if current is None or current > cap:
        tree = tree.limit(cap, copy=False)

    return GuardResult(True, tree.sql(dialect="duckdb", comments=False), None, None)
