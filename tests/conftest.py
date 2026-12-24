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
