"""``tfl-cloud``: commands run by the GitHub Actions workflows (and by you, to check things).

    tfl-cloud data-sync   check out the `data` branch into ./data_branch (creates it first time)
    tfl-cloud collect     poll TfL for hours, committing and pushing as it goes
    tfl-cloud data-push   commit what changed there and push, retrying if another job pushed
    tfl-cloud compact     fold complete days of tiny files into one file per day
    tfl-cloud build       dbt build + tests + risk model -> small dashboard database
    tfl-cloud publish     upload that database to the `data-latest` release
    tfl-cloud status      how fresh is the data?
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

from ..collector.collect import arrivals_due, poll_once, utc_now
from ..collector.storage import LocalStore
from ..collector.tfl_client import TflClient
from ..config import DEFAULT_POLL_INTERVAL_S, MIN_POLL_INTERVAL_S, REPO_ROOT, tfl_app_key
from . import gitdata, long_collect
from .compact import SOURCES, compact_days

_STAMP = re.compile(r"part-(\d{8}T\d{6}Z)-")


def _remote(ns: argparse.Namespace) -> str:
    if getattr(ns, "remote", None):
        return ns.remote
    server, repo = os.environ.get("GITHUB_SERVER_URL"), os.environ.get("GITHUB_REPOSITORY")
    if server and repo:
        return f"{server}/{repo}.git"
    raise SystemExit("No remote: pass --remote or run inside GitHub Actions.")


def _token() -> str | None:
    return os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or None


def latest_poll(data_dir: Path) -> datetime | None:
    stamps: list[str] = []
    ls = Path(data_dir) / "raw" / "line_status"
    for day in sorted(ls.glob("dt=*"), reverse=True):
        names = [p.name for p in day.rglob("*")]
        if (day / SOURCES).exists():  # a compacted day lists the files it was made from
            names += json.loads((day / SOURCES).read_text(encoding="utf-8"))
        stamps = [m.group(1) for n in names if (m := _STAMP.search(n))]
        if stamps:
            break
    if not stamps:
        return None
    return datetime.strptime(max(stamps), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)


def cmd_data_sync(ns: argparse.Namespace) -> int:
    remote = _remote(ns)
    gitdata.mask_in_actions_logs(remote, _token())
    how = gitdata.ensure_checkout(Path(ns.dir), remote, ns.branch, _token())
    print(f"data branch '{ns.branch}': {how} in {ns.dir}")
    return 0


def cmd_data_push(ns: argparse.Namespace) -> int:
    if ns.remote or _token():
        gitdata.mask_in_actions_logs(ns.remote or gitdata.run_git(
            ["remote", "get-url", "origin"], cwd=Path(ns.dir)).stdout.strip(), _token())
    out = gitdata.commit_and_push(Path(ns.dir), ns.message, ns.remote, ns.branch, _token())
    print(f"data branch: {out}")
    return 0


def _step_summary(markdown: str) -> None:
    """Show a short report on the workflow run's page (no-op outside GitHub Actions)."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(markdown + "\n")


def _annotate(level: str, title: str, text: str) -> None:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::{level} title={title}::{text[:300]}", flush=True)


def cmd_collect(ns: argparse.Namespace) -> int:
    if not 0 < ns.duration_minutes <= long_collect.MAX_DURATION_MIN:
        raise SystemExit(f"--duration-minutes must be above 0 and at most "
                         f"{long_collect.MAX_DURATION_MIN} (a GitHub job stops at 360)")
    if ns.interval_seconds < MIN_POLL_INTERVAL_S:
        raise SystemExit(f"--interval-seconds must be >= {MIN_POLL_INTERVAL_S}")
    if ns.push_every_minutes <= 0:
        raise SystemExit("--push-every-minutes must be above 0")
    directory = Path(ns.dir)
    if not (directory / ".git").exists():
        raise SystemExit(f"{directory} is not a git working copy; run `tfl-cloud data-sync` first")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    remote = ns.remote or gitdata.run_git(["remote", "get-url", "origin"],
                                          cwd=directory).stdout.strip()
    gitdata.mask_in_actions_logs(remote, _token())
    client = TflClient(app_key=tfl_app_key())
    store = LocalStore(directory / "raw", compress_all=True)
    slot = max(1, math.ceil(ns.interval_seconds / 60))  # one arrivals poll per window

    def poll():
        want = arrivals_due(utc_now(), ns.arrivals_every_minutes, slot)
        return poll_once(client, store, with_arrivals=want, aggregate=True)

    def push():
        return gitdata.commit_and_push(directory, f"collect {utc_now():%Y-%m-%dT%H:%MZ}",
                                       ns.remote, ns.branch, _token())

    stop = long_collect.StopSignal()
    with stop.installed():
        summary = long_collect.run_long(
            poll, push, duration_s=ns.duration_minutes * 60, interval_s=ns.interval_seconds,
            push_every_s=ns.push_every_minutes * 60, stop=stop)
    print(f"collector: {summary.text()}")
    _step_summary(f"### Collector\n{summary.text()}")
    if summary.failed_polls:
        _annotate("warning", "TfL API error",
                  f"{summary.failed_polls} of {summary.polls} polls; last: {summary.errors[-1]}")
    return 0 if (ns.tolerate_api_errors or not summary.failed_polls) else 1


def cmd_compact(ns: argparse.Namespace) -> int:
    stats = compact_days(Path(ns.dir) / "raw")
    print(stats.summary())
    return 0


def cmd_dbt(ns: argparse.Namespace) -> int:
    """Internal: run dbt on the scratch folder (called by `build` in a child process)."""
    from ..warehouse.build import run_dbt, write_origin
    from .publish import work_source

    work = Path(ns.work_dir)
    src = work_source(Path(ns.data_dir), work)
    rc = run_dbt(src, ["build"], target_path=work / "dbt_target")
    if rc == 0:
        write_origin(src)
    return rc


def cmd_build(ns: argparse.Namespace) -> int:
    from .publish import BuildFailed, build_dashboard_db

    try:
        meta = build_dashboard_db(Path(ns.data_dir), Path(ns.work_dir), train=not ns.no_train)
    except BuildFailed as exc:
        print(f"BUILD FAILED: {exc}", file=sys.stderr)
        return 1
    lines = ["### Warehouse build", f"* database size: {meta['bytes']:,} bytes",
             f"* data span (UTC): {meta['data_first_utc']} to {meta['data_last_utc']}"]
    print("\n".join(lines))
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    return 0


def cmd_publish(ns: argparse.Namespace) -> int:
    from .publish import BuildFailed, publish_release

    try:
        publish_release(Path(ns.work_dir), os.environ.get("GITHUB_REPOSITORY") or ns.repo,
                        dest_dir=Path(ns.dest_dir) if ns.dest_dir else None)
    except BuildFailed as exc:
        print(f"PUBLISH FAILED: {exc}", file=sys.stderr)
        return 1
    print("published" + (f" to {ns.dest_dir}" if ns.dest_dir else " to the data-latest release"))
    return 0


def cmd_status(ns: argparse.Namespace) -> int:
    """How old is the newest data? Old data is only a warning; "stuck" data fails."""
    last = latest_poll(Path(ns.data_dir))
    if last is None:
        print("no polls found in the data branch")
        _annotate("error", "No data", "no polls found in the data branch")
        return 1
    age = (datetime.now(UTC) - last).total_seconds() / 60
    line = f"last poll: {last:%Y-%m-%d %H:%M} UTC ({age:.0f} min ago)"
    print(line)
    state, code = "fresh", 0
    if ns.max_age_minutes and age > ns.max_age_minutes:
        state, code = "STUCK", 1
        why = (f"no new data for more than {ns.max_age_minutes} minutes. Check the Collector "
               "workflow runs in the Actions tab.")
        print(f"STUCK: {why}", file=sys.stderr)
        _annotate("error", "Collection is stuck", f"{line}: {why}")
    elif ns.warn_age_minutes and age > ns.warn_age_minutes:
        state = "old"
        why = (f"older than {ns.warn_age_minutes} minutes, so no collector run is active or its "
               "pushes are failing. The dashboard is still published.")
        print(f"note: data is {why}")
        _annotate("warning", "Data is not fresh", f"{line}: {why}")
    _step_summary(f"### Data freshness: {state}\n{line}. Warns after "
                  f"{ns.warn_age_minutes or '-'} min, fails after {ns.max_age_minutes or '-'} min.")
    return code


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tfl-cloud", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name: str, fn, help_: str = ""):
        c = sub.add_parser(name, help=help_)
        c.set_defaults(fn=fn)
        return c

    c = add("data-sync", cmd_data_sync)
    c.add_argument("--dir", default="data_branch")
    c.add_argument("--branch", default=gitdata.DATA_BRANCH)
    c.add_argument("--remote", default=None)
    c = add("collect", cmd_collect, "poll for hours, committing and pushing as it goes")
    c.add_argument("--dir", default="data_branch")
    c.add_argument("--branch", default=gitdata.DATA_BRANCH)
    c.add_argument("--remote", default=None)
    c.add_argument("--duration-minutes", type=float, default=long_collect.DEFAULT_DURATION_MIN)
    c.add_argument("--interval-seconds", type=int, default=DEFAULT_POLL_INTERVAL_S)
    c.add_argument("--push-every-minutes", type=float,
                   default=long_collect.DEFAULT_PUSH_EVERY_MIN)
    c.add_argument("--arrivals-every-minutes", type=int, default=30, help="0 = never")
    c.add_argument("--tolerate-api-errors", action="store_true",
                   help="exit 0 even if TfL failed for some polls (each failure is still "
                        "recorded in the poll log)")
    c = add("data-push", cmd_data_push)
    c.add_argument("--dir", default="data_branch")
    c.add_argument("--branch", default=gitdata.DATA_BRANCH)
    c.add_argument("--remote", default=None)
    c.add_argument("--message", default="update data")
    c = add("compact", cmd_compact)
    c.add_argument("--dir", default="data_branch")
    c = add("dbt", cmd_dbt, "internal: used by `build`")
    c.add_argument("--data-dir", required=True)
    c.add_argument("--work-dir", required=True)
    c = add("build", cmd_build)
    c.add_argument("--data-dir", default="data_branch")
    c.add_argument("--work-dir", default=str(REPO_ROOT / "cloud_work"))
    c.add_argument("--no-train", action="store_true")
    c = add("publish", cmd_publish)
    c.add_argument("--work-dir", default=str(REPO_ROOT / "cloud_work"))
    c.add_argument("--repo", default=None, help="owner/name (default: $GITHUB_REPOSITORY)")
    c.add_argument("--dest-dir", default=None, help="copy files here instead (dry runs)")
    c = add("status", cmd_status)
    c.add_argument("--data-dir", default="data_branch")
    c.add_argument("--warn-age-minutes", type=int, default=None,
                   help="warn (but succeed) when the newest poll is older than this")
    c.add_argument("--max-age-minutes", type=int, default=None,
                   help="fail when the newest poll is older than this")
    ns = ap.parse_args(argv)
    try:
        return ns.fn(ns)
    except gitdata.GitError as exc:
        print(f"git error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
