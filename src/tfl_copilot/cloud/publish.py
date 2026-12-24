"""The warehouse job: compact -> fetch -> dbt build -> train -> export a small DB -> upload.

The published file (``published/dashboard.duckdb``) holds ONLY what the dashboard and the SQL
agent read: the ``marts`` schema, ``main.data_origin``, ``main.build_info`` and the risk-model
status document (``main.model_status``). No raw rows, no intermediate tables, no ML examples -
so it stays small and nothing sensitive can leak through the agent.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb

from ..config import get_source
from .compact import Compactor
from .objstore import ObjectStore
from .r2 import R2Config


class BuildFailed(RuntimeError):
    pass


def export_dashboard_db(full_db: Path, dest: Path, model_doc: dict[str, Any],
                        build_info: dict[str, Any], origin: str = "real") -> dict[str, Any]:
    """Copy marts + stamps into a fresh, small DuckDB file. Returns metadata for latest.json."""
    dest = Path(dest)
    if dest.exists():
        dest.unlink()
    con = duckdb.connect(str(dest))
    try:
        con.execute("ATTACH ? AS src (READ_ONLY)", [str(full_db)])
        con.execute("CREATE SCHEMA marts")
        tables = [r[0] for r in con.execute(
            "select table_name from information_schema.tables "
            "where table_catalog = 'src' and table_schema = 'marts' order by 1").fetchall()]
        counts = {}
        for t in tables:
            con.execute(f'CREATE TABLE marts."{t}" AS SELECT * FROM src.marts."{t}"')
            counts[t] = con.execute(f'select count(*) from marts."{t}"').fetchone()[0]
        con.execute("CREATE TABLE main.data_origin AS SELECT ? AS source, ? AS label, "
                    "current_timestamp AS built_at",
                    [origin, "REAL TfL DATA" if origin == "real" else "SYNTHETIC DEMO DATA"])
        con.execute("CREATE TABLE main.build_info AS SELECT ? AS info", [json.dumps(build_info)])
        con.execute("CREATE TABLE main.model_status AS SELECT ? AS doc",
                    [json.dumps(model_doc, default=str)])
        span = con.execute("select min(first_poll_utc), max(last_poll_utc) "
                           "from marts.mart_data_coverage_daily").fetchone()
        con.execute("DETACH src")
        con.execute("CHECKPOINT")
    finally:
        con.close()
    data = dest.read_bytes()
    return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "tables": counts,
            "data_first_utc": span[0].isoformat() if span and span[0] else None,
            "data_last_utc": span[1].isoformat() if span and span[1] else None}


def build_and_publish(store: ObjectStore, cfg: R2Config, work_dir: Path,
                      publish: bool = True, train: bool = True, rescan_all: bool = False,
                      compactor: Compactor | None = None) -> dict[str, Any]:
    from ..ml.train import train_and_report
    from ..warehouse.build import run_dbt, write_origin

    work_dir = Path(work_dir)
    if work_dir.exists():
        shutil.rmtree(work_dir)  # only ever our own scratch folder (guarded below)
    work_dir.mkdir(parents=True)
    comp = compactor or Compactor(store, cfg)
    cstats = comp.run(rescan_all=rescan_all)
    fetched = comp.fetch_for_build(work_dir)

    os.environ["TFL_DATA_DIR"] = str(work_dir)  # route the "real" source into the scratch dir
    src = get_source("real")
    if run_dbt(src, ["build"]) != 0:
        raise BuildFailed("dbt build failed (a model or data test); nothing was published.")
    write_origin(src)

    model_doc = (train_and_report(src, write=False) if train
                 else {"status": "insufficient_data", "reasons": ["training skipped"],
                       "minimum": {}, "observed": {}})
    build_info = {
        "built_at_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "git_sha": os.environ.get("GITHUB_SHA", "")[:12] or None,
        "run_url": (f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}"
                    f"/actions/runs/{os.environ['GITHUB_RUN_ID']}"
                    if os.environ.get("GITHUB_RUN_ID") and os.environ.get("GITHUB_REPOSITORY")
                    and os.environ.get("GITHUB_SERVER_URL") else None),
        "compaction": cstats.summary(), "inputs": fetched,
    }
    out_db = work_dir / "dashboard.duckdb"
    meta = export_dashboard_db(src.db_path, out_db, model_doc, build_info)
    meta["build_info"] = build_info
    if publish:
        store.put(cfg.db_key, out_db.read_bytes(), "application/octet-stream")
        store.put(cfg.meta_key, json.dumps(meta, indent=1).encode(), "application/json")
    meta["published"] = publish
    return meta
