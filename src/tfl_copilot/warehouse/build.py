"""Run dbt for one data source (real or synthetic) with the right paths wired in.

``tfl-warehouse --source real build``      -> seeds + models + tests on real collected data
``tfl-warehouse --source synthetic build`` -> same project on the synthetic fixture

The raw files are never touched. The DuckDB file is written by dbt only; the collector never
opens it (so DuckDB's single-writer lock is never contested by the collector).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from ..config import DBT_DIR, EXPECTED_POLL_MINUTES, MAX_GAP_MINUTES, DataSource, get_source


class NoRawDataError(RuntimeError):
    pass


def has_raw_status(source: DataSource) -> bool:
    d = source.raw_dir / "line_status"
    return d.exists() and any(d.rglob("*.jsonl*"))


def run_dbt(source: DataSource, args: list[str], target_path: Path | None = None) -> int:
    """Invoke dbt in-process with project/profile/target dirs for ``source``."""
    from dbt.cli.main import dbtRunner

    if not has_raw_status(source):
        raise NoRawDataError(
            f"No raw status files under {source.raw_dir / 'line_status'}. "
            + ("Run the collector first: uv run python -m tfl_copilot.collector --once"
               if not source.is_synthetic
               else "Generate fixtures first: uv run tfl-synth")
        )
    source.db_path.parent.mkdir(parents=True, exist_ok=True)
    os.environ["TFL_DUCKDB_PATH"] = str(source.db_path)
    variables = {
        "raw_dir": source.raw_dir.as_posix(),
        "expected_poll_minutes": int(os.environ.get("TFL_EXPECTED_POLL_MINUTES",
                                                    EXPECTED_POLL_MINUTES)),
        "max_gap_minutes": int(os.environ.get("TFL_MAX_GAP_MINUTES", MAX_GAP_MINUTES)),
    }
    cmd = [
        *args,
        "--project-dir", str(DBT_DIR),
        "--profiles-dir", str(DBT_DIR),
        "--target", source.name,
        "--target-path", str(target_path or DBT_DIR / f"target_{source.name}"),
        "--vars", json.dumps(variables),
    ]
    result = dbtRunner().invoke(cmd)
    if result.exception is not None:
        print(f"dbt failed: {result.exception}", file=sys.stderr)
        return 1
    return 0 if result.success else 1


def write_origin(source: DataSource) -> None:
    """Stamp the database with where its data came from (checked by the dashboard)."""
    import duckdb

    con = duckdb.connect(str(source.db_path))
    try:
        con.execute("create or replace table main.data_origin as select ? as source, ? as label, "
                    "current_timestamp as built_at", [source.name, source.label])
    finally:
        con.close()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="tfl-warehouse", description=__doc__)
    p.add_argument("--source", choices=["real", "synthetic"], default="real")
    p.add_argument("command", nargs="?", default="build",
                   choices=["build", "run", "test", "seed", "docs"],
                   help="dbt command (docs = `dbt docs generate`)")
    p.add_argument("--select", default=None, help="dbt node selection")
    ns = p.parse_args(argv)

    source = get_source(ns.source)
    if source.is_synthetic:
        print("NOTE: building the SYNTHETIC warehouse - computer-generated demo data.")
    args = ["docs", "generate"] if ns.command == "docs" else [ns.command]
    if ns.select:
        args += ["--select", ns.select]
    try:
        code = run_dbt(source, args)
        if code == 0 and ns.command in ("build", "run"):
            write_origin(source)
        return code
    except NoRawDataError as exc:
        print(exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
