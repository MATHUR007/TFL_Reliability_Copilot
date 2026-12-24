"""``tfl-cloud``: commands run by the GitHub Actions workflows (and by you, to check things).

    tfl-cloud check                 can I reach the bucket with these credentials?
    tfl-cloud compact               fold complete days of raw files into daily files
    tfl-cloud build                 compact + dbt build + risk model + publish the dashboard DB
    tfl-cloud status                how fresh is the raw data / the published database?
    tfl-cloud upload-raw            one-off upload of local data/raw (see scripts/)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

from ..config import REPO_ROOT
from .compact import Compactor
from .objstore import ObjectStore
from .r2 import ConfigError, R2Config, make_client

_STAMP = re.compile(r"part-(\d{8}T\d{6}Z)-")


def _store() -> tuple[ObjectStore, R2Config]:
    cfg = R2Config.from_env()
    return ObjectStore(make_client(cfg), cfg.bucket), cfg


def latest_raw_poll(store: ObjectStore, cfg: R2Config) -> datetime | None:
    days = sorted(store.list_prefixes(f"{cfg.raw_prefix}/line_status/"))
    for pref in reversed(days):
        stamps = [m.group(1) for o in store.list(pref) if (m := _STAMP.search(o.key))]
        if stamps:
            return datetime.strptime(max(stamps), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    return None


def _summary(lines: list[str]) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")


def cmd_check(ns: argparse.Namespace) -> int:
    store, cfg = _store()
    n = len(store.list(f"{cfg.raw_prefix}/")[:1])
    print(f"bucket reachable; raw objects present: {'yes' if n else 'none yet'}")
    if ns.write:
        store.put("_healthcheck/ping.txt", b"ok")
        print("write test OK (object _healthcheck/ping.txt)")
    return 0


def cmd_compact(ns: argparse.Namespace) -> int:
    store, cfg = _store()
    stats = Compactor(store, cfg).run(rescan_all=ns.rescan_all)
    print(stats.summary())
    return 0


def cmd_build(ns: argparse.Namespace) -> int:
    from .publish import BuildFailed, build_and_publish

    store, cfg = _store()
    try:
        meta = build_and_publish(store, cfg, Path(ns.work_dir), publish=not ns.no_publish,
                                 train=not ns.no_train, rescan_all=ns.rescan_all)
    except BuildFailed as exc:
        print(f"BUILD FAILED: {exc}", file=sys.stderr)
        return 1
    lines = ["### Warehouse build", f"* published: {meta['published']}",
             f"* size: {meta['bytes']:,} bytes",
             f"* data span (UTC): {meta['data_first_utc']} to {meta['data_last_utc']}",
             f"* compaction: {meta['build_info']['compaction']}",
             f"* inputs: {meta['build_info']['inputs']}"]
    print("\n".join(lines))
    _summary(lines)
    return 0


def cmd_status(ns: argparse.Namespace) -> int:
    store, cfg = _store()
    now = datetime.now(UTC)
    last = latest_raw_poll(store, cfg)
    rc = 0
    if last is None:
        print("no raw polls found in the bucket")
        rc = 1
    else:
        age = (now - last).total_seconds() / 60
        print(f"last raw poll: {last:%Y-%m-%d %H:%M} UTC ({age:.0f} min ago)")
        if ns.max_age_minutes and age > ns.max_age_minutes:
            print(f"STALE: no new data for more than {ns.max_age_minutes} minutes. "
                  "Check the Collector workflow runs in the Actions tab.", file=sys.stderr)
            rc = 1
    if store.head(cfg.meta_key):
        meta = json.loads(store.get(cfg.meta_key))
        print(f"published database: built {meta['build_info']['built_at_utc']}, "
              f"{meta['bytes']:,} bytes, data to {meta['data_last_utc']}")
    else:
        print("published database: not yet published")
    return rc


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tfl-cloud", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--write", action="store_true", help="also write one tiny test object")
    c.set_defaults(fn=cmd_check)
    c = sub.add_parser("compact")
    c.add_argument("--rescan-all", action="store_true", help="re-list every day, not just recent")
    c.set_defaults(fn=cmd_compact)
    c = sub.add_parser("build")
    c.add_argument("--work-dir", default=str(REPO_ROOT / "cloud_work"))
    c.add_argument("--no-publish", action="store_true", help="build but do not upload")
    c.add_argument("--no-train", action="store_true")
    c.add_argument("--rescan-all", action="store_true")
    c.set_defaults(fn=cmd_build)
    c = sub.add_parser("status")
    c.add_argument("--max-age-minutes", type=int, default=None,
                   help="exit 1 if the newest raw poll is older than this")
    c.set_defaults(fn=cmd_status)
    c = sub.add_parser("upload-raw")
    c.add_argument("--src", default=None)
    c.add_argument("--dry-run", action="store_true")
    ns = ap.parse_args(argv)
    if ns.cmd == "upload-raw":
        from .upload import main as upload_main

        return upload_main((["--src", ns.src] if ns.src else [])
                           + (["--dry-run"] if ns.dry_run else []))
    try:
        return ns.fn(ns)
    except ConfigError as exc:
        print(f"{exc}. Set them as environment variables (GitHub secrets in the workflows, "
              ".env locally).", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
