"""``tfl-ask "question"`` - ask the agent from the terminal."""

from __future__ import annotations

import argparse
import sys

from ..config import get_source
from .graph import Agent
from .llm import NO_KEY_MESSAGE, get_provider


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="tfl-ask")
    p.add_argument("question")
    p.add_argument("--source", choices=["real", "synthetic"], default="real")
    ns = p.parse_args(argv)
    provider = get_provider()
    if provider is None:
        print(NO_KEY_MESSAGE, file=sys.stderr)
        return 2
    src = get_source(ns.source)
    if src.is_synthetic:
        print("[SYNTHETIC demo data - not real TfL observations]")
    res = Agent(provider, src.db_path).ask(ns.question)
    print(f"status: {res.status}")
    if res.status == "api_error":
        print("The model API failed - this is NOT an answer about your data:", res.reason,
              file=sys.stderr)
        return 4
    if res.sql:
        print(f"SQL:\n{res.sql}\n")
    print(res.answer or res.reason)
    for c in res.caveats:
        print("caveat:", c)
    for w in res.grounding_warnings:
        print("ungrounded number:", w)
    return 0


if __name__ == "__main__":
    sys.exit(main())
