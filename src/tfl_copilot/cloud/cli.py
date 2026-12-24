"""``tfl-cloud``: commands run by the GitHub Actions workflows (and by you, to check things).

    tfl-cloud data-sync   check out the `data` branch into ./data_branch (creates it first time)
    tfl-cloud data-push   commit what changed there and push, retrying if another job pushed
    tfl-cloud compact     fold complete days of tiny files into one file per day
    tfl-cloud build       dbt build + tests + risk model -> small dashboard database
    tfl-cloud publish     upload that database to the `data-latest` release
    tfl-cloud status      how fresh is the data?
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

from ..config import REPO_ROOT
from . import gitdata
from .compact import compact_days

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
        stamps = [m.group(1) for p in day.rglob("*") if (m := _STAMP.search(p.name))]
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
    last = latest_poll(Path(ns.data_dir))
    if last is None:
        print("no polls found in the data branch")
        return 1
    age = (datetime.now(UTC) - last).total_seconds() / 60
    print(f"last poll: {last:%Y-%m-%d %H:%M} UTC ({age:.0f} min ago)")
    if ns.max_age_minutes and age > ns.max_age_minutes:
        print(f"STALE: no new data for more than {ns.max_age_minutes} minutes. Check the "
              "Collector workflow runs in the Actions tab.", file=sys.stderr)
        return 1
    return 0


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
    c.add_argument("--max-age-minutes", type=int, default=None)
    ns = ap.parse_args(argv)
    try:
        return ns.fn(ns)
    except gitdata.GitError as exc:
        print(f"git error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
