"""Command line entry point: ``uv run python -m tfl_copilot.collector`` / ``tfl-collect``."""

from __future__ import annotations

import argparse
import logging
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
    p.add_argument("--r2", action="store_true",
                   help="write to the Cloudflare R2 bucket described by the R2_* environment "
                        "variables (see .env.example) instead of local files")
    p.add_argument("--s3-bucket", default=None, help="write to S3 instead (untested, optional)")
    p.add_argument("--s3-prefix", default="tfl-raw")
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

    if args.r2:
        from ..cloud.r2 import ConfigError, R2Config, make_client

        try:
            r2 = R2Config.from_env()
        except ConfigError as exc:
            print(f"{exc}. Set them as environment variables / GitHub secrets.", file=sys.stderr)
            return 2
        store = S3Store(r2.bucket, r2.raw_prefix, client=make_client(r2))
    elif args.s3_bucket:
        store = S3Store(args.s3_bucket, args.s3_prefix)
    else:
        store = LocalStore(args.out or get_source("real").raw_dir)
    client = TflClient(app_key=tfl_app_key())

    if not args.loop:
        if args.arrivals_every_minutes is not None:
            want_arrivals = arrivals_due(utc_now(), args.arrivals_every_minutes,
                                         args.slot_minutes)
        else:
            want_arrivals = args.arrivals_every != 0
        res = poll_once(client, store, with_arrivals=want_arrivals)
        print(f"poll {res.poll_id}: status_rows={res.n_status_rows} "
              f"arrival_rows={res.n_arrival_rows} ok={res.ok}")
        for err in res.errors:
            print("  error:", err, file=sys.stderr)
        return 0 if res.ok else 1

    stop = threading.Event()
    try:
        run_loop(client, store, args.interval, args.max_polls, args.arrivals_every, stop)
    except KeyboardInterrupt:
        stop.set()
        print("\nstopped by user", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
