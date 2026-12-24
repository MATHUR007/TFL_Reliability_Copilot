"""Command line entry point: ``uv run python -m tfl_copilot.collector`` / ``tfl-collect``."""

from __future__ import annotations

import argparse
import logging
import os
import sys
import threading

from ..config import (
    DEFAULT_POLL_INTERVAL_S,
    MIN_POLL_INTERVAL_S,
    get_source,
    tfl_app_key,
)
from .collect import arrivals_due, poll_once, run_loop, utc_now
from .storage import LocalStore, S3Store
from .tfl_client import TflClient


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="tfl-collect", description="Poll TfL and append raw files.")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="one poll, then exit (default)")
    mode.add_argument("--loop", action="store_true", help="poll until Ctrl+C")
    p.add_argument("--interval", type=int, default=DEFAULT_POLL_INTERVAL_S,
                   help=f"seconds between polls in loop mode (min {MIN_POLL_INTERVAL_S})")
    p.add_argument("--max-polls", type=int, default=None, help="stop after N polls (loop mode)")
    p.add_argument("--arrivals-every", type=int, default=2,
                   help="fetch arrivals every N polls (0 = never). Default 2")
    p.add_argument("--arrivals-every-minutes", type=int, default=None,
                   help="--once only: fetch arrivals in the first --slot-minutes of every N "
                        "minutes of the UTC clock (stateless thinning for scheduled runs)")
    p.add_argument("--slot-minutes", type=int, default=10,
                   help="nominal gap between scheduled runs, used with --arrivals-every-minutes")
    p.add_argument("--out", default=None, help="raw output directory (default data/raw)")
    p.add_argument("--tolerate-api-errors", action="store_true",
                   help="--once only: exit 0 when TfL itself failed (the failure is still "
                        "recorded in the poll log). Storage/config errors always fail. Used by "
                        "the scheduled workflow so a TfL outage does not send an email per run")
    p.add_argument("--gzip-all", action="store_true",
                   help="gzip every raw file (the cloud collector: files live in a git branch)")
    p.add_argument("--aggregate-arrivals", action="store_true",
                   help="store arrivals as per-(poll, line) counts instead of every prediction "
                        "(the cloud collector: keeps the git branch small)")
    p.add_argument("--s3-bucket", default=None,
                   help="write to an S3 bucket instead (optional upgrade path; untested)")
    p.add_argument("--s3-prefix", default="tfl-raw")
    p.add_argument("--s3-endpoint", default=None,
                   help="S3-compatible endpoint URL (e.g. Cloudflare R2); optional upgrade path")
    p.add_argument("-v", "--verbose", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    if args.interval < MIN_POLL_INTERVAL_S:
        print(f"--interval must be >= {MIN_POLL_INTERVAL_S}s (be polite to the TfL API)",
              file=sys.stderr)
        return 2

    if args.s3_bucket:
        store = S3Store(args.s3_bucket, args.s3_prefix, endpoint_url=args.s3_endpoint)
    else:
        store = LocalStore(args.out or get_source("real").raw_dir, compress_all=args.gzip_all)
    client = TflClient(app_key=tfl_app_key())

    if not args.loop:
        if args.arrivals_every_minutes is not None:
            want_arrivals = arrivals_due(utc_now(), args.arrivals_every_minutes,
                                         args.slot_minutes)
        else:
            want_arrivals = args.arrivals_every != 0
        res = poll_once(client, store, with_arrivals=want_arrivals,
                        aggregate=args.aggregate_arrivals)
        print(f"poll {res.poll_id}: status_rows={res.n_status_rows} "
              f"arrival_rows={res.n_arrival_rows} ok={res.ok}")
        for err in res.errors:
            print("  error:", err, file=sys.stderr)
            if args.tolerate_api_errors and os.environ.get("GITHUB_ACTIONS") == "true":
                print(f"::warning title=TfL API error::{err[:200]}")  # visible on the run page
        return 0 if (res.ok or args.tolerate_api_errors) else 1

    stop = threading.Event()
    try:
        run_loop(client, store, args.interval, args.max_polls, args.arrivals_every, stop)
    except KeyboardInterrupt:
        stop.set()
        print("\nstopped by user", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
