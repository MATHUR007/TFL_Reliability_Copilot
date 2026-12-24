"""Smallest possible live check of your Groq key and model (one tiny request).

    uv run python scripts/groq_smoke_test.py

It sends one short prompt, prints the reply, token usage, model latency and any rate-limit
waiting. It never prints your key. If no key is set it tells you how to add one and exits.
"""

from __future__ import annotations

import sys

from tfl_copilot.agent.llm import NO_KEY_MESSAGE, LLMError, get_provider


def main() -> int:
    provider = get_provider()
    if provider is None:
        print(NO_KEY_MESSAGE)
        return 2
    print(f"model: {provider.model}")
    try:
        r = provider.complete("You are a terse assistant.", "Reply with exactly: OK",
                              max_tokens=200, effort="low")
    except LLMError as exc:
        print(f"FAILED: {exc}")
        return 1
    print(f"reply: {r.text.strip()!r}")
    print(f"tokens in/out: {r.input_tokens}/{r.output_tokens}  "
          f"model latency: {r.latency_s:.2f}s  waited for rate limits: {r.rate_limit_wait_s:.1f}s")
    print("Groq key and model work. Next: uv run tfl-eval --provider groq --limit 5")
    return 0


if __name__ == "__main__":
    sys.exit(main())
