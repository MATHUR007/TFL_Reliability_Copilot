"""`tfl-cloud collect` and `status` against a LOCAL BARE REPOSITORY, with a fake TfL."""

from __future__ import annotations

import shutil
import signal
import subprocess
from datetime import UTC, datetime, timedelta

import pytest

from tfl_copilot.cloud import cli, gitdata
from tfl_copilot.cloud.compact import compact_days, read_rows
from tfl_copilot.collector.storage import LocalStore
from tfl_copilot.collector.tfl_client import FetchResult

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")

STATUS = [{"id": "victoria", "name": "Victoria", "modeName": "tube",
           "lineStatuses": [{"statusSeverity": 10, "statusSeverityDescription": "Good Service"}]}]


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                          encoding="utf-8", check=True).stdout.strip()


@pytest.fixture
def work(tmp_path):
    bare = tmp_path / "remote.git"
    git("init", "--bare", "--quiet", str(bare))
    d = tmp_path / "data_branch"
    gitdata.ensure_checkout(d, bare.as_uri())
    return d, bare.as_uri()


class FakeTfl:
    signal_during_arrivals = False

    def __init__(self, app_key=None):
        pass

    def line_status(self, modes):
        return FetchResult(STATUS, 200, 1, 5)

    def arrivals(self, line_ids):
        if self.signal_during_arrivals:
            signal.raise_signal(signal.SIGTERM)
        return FetchResult([{"id": "p", "lineId": "victoria", "vehicleId": "v1"}], 200, 1, 5)


def published(uri, tmp_path):
    d = tmp_path / "peek"
    shutil.rmtree(d, ignore_errors=True)
    git("clone", "--quiet", "--branch", "data", uri, str(d))
    return d


def test_collect_cli_polls_and_pushes(work, tmp_path, monkeypatch):
    d, uri = work
    monkeypatch.setattr(cli, "TflClient", FakeTfl)
    monkeypatch.setattr(cli, "arrivals_due", lambda *a: True)
    assert cli.main(["collect", "--dir", str(d), "--duration-minutes", "0.01"]) == 0
    raw = published(uri, tmp_path) / "raw"
    for ds in ("line_status", "poll_log", "arrivals"):
        assert len(list((raw / ds).rglob("part-*.jsonl.gz"))) == 1, ds


def test_cancelled_mid_poll_still_pushes_what_was_written(work, tmp_path, monkeypatch):
    d, uri = work
    monkeypatch.setattr(cli, "TflClient", type("T", (FakeTfl,), {"signal_during_arrivals": True}))
    monkeypatch.setattr(cli, "arrivals_due", lambda *a: True)
    assert cli.main(["collect", "--dir", str(d)]) == 0
    raw = published(uri, tmp_path) / "raw"
    (status,) = (raw / "line_status").rglob("part-*.jsonl.gz")
    assert read_rows(status)[0]["line_id"] == "victoria"
    assert not list(raw.rglob("_tmp-*"))


def test_collect_rejects_runs_longer_than_a_job_and_missing_checkout(tmp_path, work):
    d, _ = work
    with pytest.raises(SystemExit, match="at most 340"):
        cli.main(["collect", "--dir", str(d), "--duration-minutes", "400"])
    with pytest.raises(SystemExit, match="data-sync"):
        cli.main(["collect", "--dir", str(tmp_path / "nothing")])


def test_a_commit_that_failed_to_push_is_sent_later_even_with_no_new_files(work, tmp_path):
    d, uri = work
    gitdata.commit_and_push(d, "seed", uri)
    (d / "a.txt").write_text("a")
    git("remote", "set-url", "origin", (tmp_path / "offline.git").as_uri(), cwd=d)
    with pytest.raises(gitdata.GitError):
        gitdata.commit_and_push(d, "while offline", uri)
    git("remote", "set-url", "origin", uri, cwd=d)
    assert gitdata.commit_and_push(d, "back online", uri) == "pushed"
    assert (published(uri, tmp_path) / "a.txt").exists()
    assert gitdata.commit_and_push(d, "nothing left", uri) == "nothing"


def test_push_after_the_warehouse_compacted_underneath_keeps_both(work, tmp_path):
    d, uri = work
    now = datetime.now(UTC)
    yesterday = now - timedelta(days=1)
    store = LocalStore(d / "raw", compress_all=True)
    store.write("line_status", [{"poll_id": "old"}], yesterday, "old")
    gitdata.commit_and_push(d, "collector", uri)
    warehouse = tmp_path / "warehouse_checkout"
    gitdata.ensure_checkout(warehouse, uri)
    compact_days(warehouse / "raw")
    gitdata.commit_and_push(warehouse, "compact", uri)
    store.write("line_status", [{"poll_id": "new"}], now, "new")  # collector still running
    assert gitdata.commit_and_push(d, "collector", uri, sleep=lambda s: None) == "pushed"
    raw = published(uri, tmp_path) / "raw" / "line_status"
    assert (raw / f"dt={yesterday:%Y-%m-%d}" / "compacted.jsonl.gz").exists()
    assert not list((raw / f"dt={yesterday:%Y-%m-%d}").rglob("part-*"))
    assert len(list((raw / f"dt={now:%Y-%m-%d}").rglob("part-*"))) == 1


def put_poll(data_dir, minutes_old):
    ts = datetime.now(UTC) - timedelta(minutes=minutes_old)
    LocalStore(data_dir / "raw", compress_all=True).write("line_status", [{"a": 1}], ts, "p")
    return ts


@pytest.mark.parametrize("minutes_old, code, state", [
    (10, 0, "fresh"), (200, 0, "old"), (470, 0, "old"), (500, 1, "STUCK")])
def test_status_warns_on_old_data_and_fails_only_when_stuck(tmp_path, monkeypatch, capsys,
                                                             minutes_old, code, state):
    put_poll(tmp_path, minutes_old)
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    args = ["status", "--data-dir", str(tmp_path), "--warn-age-minutes", "90",
            "--max-age-minutes", "480"]
    assert cli.main(args) == code
    assert f"Data freshness: {state}" in summary.read_text(encoding="utf-8")
    out = capsys.readouterr().out
    assert ("::warning" in out) == (state == "old") and ("::error" in out) == (state == "STUCK")


def test_latest_poll_is_found_after_the_newest_day_was_compacted(tmp_path):
    older = put_poll(tmp_path, 3 * 24 * 60)
    newest = put_poll(tmp_path, 24 * 60 + 5)
    compact_days(tmp_path / "raw")  # both days are complete: no part files are left
    assert not list((tmp_path / "raw").rglob("part-*"))
    assert cli.latest_poll(tmp_path) == newest.replace(microsecond=0) != older


def test_status_fails_when_there_is_no_data_at_all(tmp_path):
    assert cli.main(["status", "--data-dir", str(tmp_path)]) == 1
