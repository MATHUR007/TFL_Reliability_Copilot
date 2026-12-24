"""The warehouse job: build the DuckDB from the data branch and export the small public file.

The published file (``dashboard.duckdb``) holds ONLY what the dashboard and the SQL agent read:
the ``marts`` schema, ``main.data_origin``, ``main.build_info`` and the risk-model status
document (``main.model_status``). No raw rows, no intermediate tables, no ML examples - so it
stays small and nothing sensitive can leak through the agent.

Where it is published: a GitHub **Release** asset (tag ``data-latest``) that is overwritten on
every build, NOT a commit. A 1-5 MB binary committed 8 times a day would add ~10-40 MB a day to
the repository's history for ever; release assets live outside git history, and GitHub's docs
state no limit on release size or bandwidth (each file must be under 2 GiB).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb

from ..config import DataSource

RELEASE_TAG = "data-latest"
DB_NAME = "dashboard.duckdb"
META_NAME = "latest.json"


class BuildFailed(RuntimeError):
    pass


def work_source(data_dir: Path, work_dir: Path) -> DataSource:
    """Raw files come from the data branch checkout; everything built goes to the scratch dir."""
    work_dir = Path(work_dir)
    return DataSource("real", Path(data_dir) / "raw", work_dir / "warehouse" / "tfl_real.duckdb",
                      work_dir / "reports")


def run_dbt_in_subprocess(data_dir: Path, work_dir: Path) -> int:
    """dbt runs in its own process: dbt-duckdb keeps the database file open for the life of
    the process, which would block the read-only opens that training and export need."""
    return subprocess.run(
        [sys.executable, "-m", "tfl_copilot.cloud.cli", "dbt", "--data-dir", str(data_dir),
         "--work-dir", str(work_dir)], check=False).returncode


def export_dashboard_db(full_db: Path, dest: Path, model_doc: dict[str, Any],
                        build_info: dict[str, Any], origin: str = "real") -> dict[str, Any]:
    """Copy marts + stamps into a fresh, small DuckDB file. Returns metadata for latest.json."""
    dest = Path(dest)
    if dest.exists():
        dest.unlink()
    con = duckdb.connect(str(full_db))
    try:
        con.execute(f"ATTACH '{dest.as_posix()}' AS out")
        con.execute("CREATE SCHEMA out.marts")
        tables = [r[0] for r in con.execute(
            "select table_name from information_schema.tables "
            "where table_catalog = current_database() and table_schema = 'marts' "
            "and table_type = 'BASE TABLE' order by 1").fetchall()]
        counts = {}
        for t in tables:
            con.execute(f'CREATE TABLE out.marts."{t}" AS SELECT * FROM marts."{t}"')
            counts[t] = con.execute(f'select count(*) from out.marts."{t}"').fetchone()[0]
        con.execute("CREATE TABLE out.main.data_origin AS SELECT ? AS source, ? AS label, "
                    "current_timestamp AS built_at",
                    [origin, "REAL TfL DATA" if origin == "real" else "SYNTHETIC DEMO DATA"])
        con.execute("CREATE TABLE out.main.build_info AS SELECT ? AS info",
                    [json.dumps(build_info)])
        con.execute("CREATE TABLE out.main.model_status AS SELECT ? AS doc",
                    [json.dumps(model_doc, default=str)])
        span = con.execute("select min(first_poll_utc), max(last_poll_utc) "
                           "from out.marts.mart_data_coverage_daily").fetchone()
        con.execute("CHECKPOINT out")
        con.execute("DETACH out")
    finally:
        con.close()
    data = dest.read_bytes()
    return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "tables": counts,
            "data_first_utc": span[0].isoformat() if span and span[0] else None,
            "data_last_utc": span[1].isoformat() if span and span[1] else None}


def build_dashboard_db(data_dir: Path, work_dir: Path, train: bool = True) -> dict[str, Any]:
    """dbt build (+ tests) -> risk model -> small DB + latest.json in ``work_dir``.

    Raises :class:`BuildFailed` (so nothing is published) if any dbt model or test fails.
    """
    from ..ml.train import MINIMUM, train_and_report

    work_dir = Path(work_dir)
    if work_dir.exists():
        if not (work_dir / ".tfl_cloud_work").exists():
            raise BuildFailed(f"Refusing to delete {work_dir}: it is not a folder this tool made.")
        shutil.rmtree(work_dir)  # only ever our own scratch folder
    work_dir.mkdir(parents=True)
    (work_dir / ".tfl_cloud_work").write_text("scratch folder created by tfl-cloud\n")

    src = work_source(data_dir, work_dir)
    if run_dbt_in_subprocess(data_dir, work_dir) != 0:
        raise BuildFailed("dbt build failed (a model or data test); nothing was published.")
    model_doc = (train_and_report(src, write=False) if train
                 else {"status": "insufficient_data", "reasons": ["training skipped"],
                       "minimum": asdict(MINIMUM),
                       "observed": {"span_days": 0.0, "labelled_examples": 0}})
    run_url = None
    if all(os.environ.get(k) for k in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID")):
        run_url = (f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}"
                   f"/actions/runs/{os.environ['GITHUB_RUN_ID']}")
    build_info = {"built_at_utc": datetime.now(UTC).isoformat(timespec="seconds"),
                  "git_sha": os.environ.get("GITHUB_SHA", "")[:12] or None, "run_url": run_url}
    meta = export_dashboard_db(src.db_path, work_dir / DB_NAME, model_doc, build_info)
    meta["build_info"] = build_info
    (work_dir / META_NAME).write_text(json.dumps(meta, indent=1), encoding="utf-8")
    return meta


def publish_release(work_dir: Path, repo: str | None = None, tag: str = RELEASE_TAG,
                    dest_dir: Path | None = None,
                    run: Any = subprocess.run) -> list[list[str]]:
    """Upload ``dashboard.duckdb`` then ``latest.json`` to the release (overwriting).

    The DB goes first: the dashboard reads latest.json to learn which DB to fetch, so it can
    never see a pointer to a file that is not there yet. ``dest_dir`` copies the files into a
    folder instead (used by local dry runs). Returns the commands that were run.
    """
    work_dir = Path(work_dir)
    files = [work_dir / DB_NAME, work_dir / META_NAME]
    for f in files:
        if not f.exists():
            raise BuildFailed(f"{f.name} is missing; run `tfl-cloud build` first.")
    if dest_dir is not None:
        Path(dest_dir).mkdir(parents=True, exist_ok=True)
        for f in files:
            shutil.copyfile(f, Path(dest_dir) / f.name)
        return []
    if not repo:
        raise BuildFailed("Repository not set (GITHUB_REPOSITORY / --repo).")
    cmds = [["gh", "release", "view", tag, "--repo", repo]]
    created = [["gh", "release", "create", tag, "--repo", repo, "--prerelease",
                "--title", "Dashboard data (auto-updated, do not use)",
                "--notes", "Rebuilt automatically by the Warehouse workflow. The Streamlit "
                           "dashboard downloads dashboard.duckdb and latest.json from here."]]
    ran: list[list[str]] = []
    exists = run(cmds[0], capture_output=True, text=True, check=False).returncode == 0
    ran.append(cmds[0])
    if not exists:
        run(created[0], check=True)
        ran.append(created[0])
    for f in files:
        cmd = ["gh", "release", "upload", tag, str(f), "--repo", repo, "--clobber"]
        run(cmd, check=True)
        ran.append(cmd)
    return ran
