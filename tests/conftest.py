"""Shared fixtures.

The SYNTHETIC warehouse (28 days, deterministic) is built once and reused. It lives in
data_synthetic/ - never mixed with real data. A lock file makes parallel pytest processes
wait for one builder instead of racing.
"""

from __future__ import annotations

import os
import time

import pytest

from tfl_copilot.config import REPO_ROOT, get_source


@pytest.fixture(scope="session")
def synth():
    from tfl_copilot.eval.synthetic import ensure_synthetic_warehouse

    src = get_source("synthetic")
    lock = REPO_ROOT / "data_synthetic.build.lock"
    deadline = time.time() + 600
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            break
        except FileExistsError:
            if time.time() > deadline:
                raise RuntimeError(
                    "timed out waiting for another process to build the fixture") from None
            time.sleep(1)
    try:
        ensure_synthetic_warehouse()
    finally:
        lock.unlink(missing_ok=True)
    return src


@pytest.fixture(scope="session")
def cloud_published(synth, tmp_path_factory):
    """The synthetic raw files pushed through the WHOLE cloud path without any network:

    import into the data-branch layout -> compact complete days (the last day stays raw) ->
    dbt build + tests -> risk model -> small export -> "release" folder.

    Returns a dict: release_dir (holds dashboard.duckdb + latest.json), data_dir, meta, last_day.
    """
    from datetime import date

    from tfl_copilot.cloud.compact import compact_days
    from tfl_copilot.cloud.import_local import import_local_raw
    from tfl_copilot.cloud.publish import build_dashboard_db, publish_release

    base = tmp_path_factory.mktemp("cloud")
    data_dir, work, release = base / "data_branch", base / "cloud_work", base / "release"
    import_local_raw(synth.raw_dir, data_dir)
    days = sorted(p.name[3:] for p in (data_dir / "raw" / "line_status").glob("dt=*"))
    last = date.fromisoformat(days[-1])
    compact_days(data_dir / "raw", today=last)  # last day is "today": stays uncompacted
    meta = build_dashboard_db(data_dir, work, train=True)
    publish_release(work, dest_dir=release)
    return {"release_dir": release, "data_dir": data_dir, "meta": meta, "last_day": last,
            "work_dir": work}
