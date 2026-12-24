"""Run validated SQL against DuckDB with the tightest settings we can.

* ``read_only=True``                 - the file cannot be modified through this connection
* ``enable_external_access=false``   - no reading files/URLs, no attaching other databases
* autoload/autoinstall extensions off
* ``max_memory`` / ``threads``       - bounded resources
* ``lock_configuration``             - the query cannot change any of the above
* wall-clock timeout via ``Connection.interrupt()`` on a timer
* ``fetchmany(max_rows + 1)``        - hard row ceiling, even if the guard were bypassed
"""

from __future__ import annotations

import contextlib
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import duckdb


class QueryTimeout(RuntimeError):
    pass


class QueryFailed(RuntimeError):
    pass


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[tuple]
    truncated: bool
    elapsed_ms: int


def open_readonly(db_path: Path | str, memory_limit: str = "1GB", threads: int = 2):
    con = duckdb.connect(
        str(db_path),
        read_only=True,
        config={
            "enable_external_access": False,
            "autoinstall_known_extensions": False,
            "autoload_known_extensions": False,
            "max_memory": memory_limit,
            "threads": threads,
        },
    )
    # the query cannot undo the settings above. DuckDB shares one instance per file in-process,
    # so a second connection may find the configuration already locked: that is fine.
    with contextlib.suppress(duckdb.InvalidInputException):
        con.execute("SET lock_configuration = true")
    return con


def run_select(
    db_path: Path | str,
    sql: str,
    max_rows: int = 200,
    timeout_s: float = 10.0,
) -> QueryResult:
    con = open_readonly(db_path)
    timer = threading.Timer(timeout_s, con.interrupt)
    started = time.perf_counter()
    timer.start()
    try:
        cur = con.execute(sql)
        columns = [d[0] for d in cur.description]
        rows = cur.fetchmany(max_rows + 1)
    except duckdb.InterruptException as exc:
        raise QueryTimeout(f"Query exceeded the {timeout_s:.0f}s time limit.") from exc
    except duckdb.Error as exc:
        raise QueryFailed(str(exc)) from exc
    finally:
        timer.cancel()
        con.close()
    truncated = len(rows) > max_rows
    return QueryResult(columns, rows[:max_rows], truncated,
                       int((time.perf_counter() - started) * 1000))
