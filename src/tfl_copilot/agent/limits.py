"""Protection for a PUBLIC chat box backed by a free-tier LLM key.

Two layers (both in memory, one process):
* per visitor: at most ``per_visitor_window`` questions per ``window_s`` and ``per_visitor_daily``
  per UTC day. Visitors are identified by salted hashes of what the host exposes (client address
  header and the Streamlit session). These are best-effort: a determined person can open new
  sessions, which is why the next layer exists.
* global: a hard daily budget of model CALLS and TOKENS, set below Groq's documented free-tier
  daily limits (100 requests and 200,000 tokens per day for the default model at the time of
  writing) so the owner keeps some headroom. This is the real protection.

Each question reserves the worst case (``calls_per_question`` calls) before it runs, then
``commit`` replaces the reservation with what was actually used - so concurrent questions cannot
overshoot the cap. State is lost when the app restarts or hibernates; Groq's own limit still
applies then, and the agent reports it as an API error rather than inventing an answer.
"""

from __future__ import annotations

import hashlib
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime


@dataclass
class Decision:
    allowed: bool
    code: str | None = None  # visitor_window | visitor_daily | global_calls | global_tokens
    message: str = ""
    retry_after_s: float = 0.0
    ticket: int | None = None


def visitor_keys(headers: Mapping[str, str] | None, session_id: str, salt: str) -> list[str]:
    """Salted hashes only; raw addresses are never stored or shown."""
    keys = [f"s:{hashlib.sha256((salt + session_id).encode()).hexdigest()[:16]}"]
    ip = ""
    if headers:
        lower = {str(k).lower(): str(v) for k, v in headers.items()}
        ip = (lower.get("x-forwarded-for", "").split(",")[0].strip()
              or lower.get("x-real-ip", "").strip())
    if ip:
        keys.append(f"i:{hashlib.sha256((salt + ip).encode()).hexdigest()[:16]}")
    return keys


class ChatLimiter:
    def __init__(self, per_visitor_window: int = 5, window_s: float = 600.0,
                 per_visitor_daily: int = 15, global_daily_calls: int = 60,
                 global_daily_tokens: int = 120_000, calls_per_question: int = 4,
                 tokens_per_question: int = 8_000, max_visitors: int = 5000,
                 clock: Callable[[], float] = time.time):
        self.pv_n, self.window_s, self.pv_daily = per_visitor_window, window_s, per_visitor_daily
        self.g_calls, self.g_tokens = global_daily_calls, global_daily_tokens
        self.q_calls, self.q_tokens = calls_per_question, tokens_per_question
        self.max_visitors, self.clock = max_visitors, clock
        self._lock = threading.Lock()
        self._day = self._today()
        self._used_calls = self._used_tokens = 0
        self._res_calls = self._res_tokens = 0
        self._tickets: dict[int, tuple[list[str], float]] = {}
        self._next = 1
        self._recent: dict[str, deque[float]] = {}
        self._daily: dict[str, int] = {}

    # ---- helpers ------------------------------------------------------------------------
    def _today(self) -> str:
        return datetime.fromtimestamp(self.clock(), UTC).date().isoformat()

    def _roll_day(self) -> None:
        d = self._today()
        if d != self._day:
            self._day, self._used_calls, self._used_tokens = d, 0, 0
            self._daily.clear()

    def _seconds_to_midnight(self) -> float:
        now = datetime.fromtimestamp(self.clock(), UTC)
        nxt = datetime.combine(now.date(), datetime.min.time(), UTC).timestamp() + 86400
        return max(0.0, nxt - now.timestamp())

    # ---- API ----------------------------------------------------------------------------
    def reserve(self, keys: Sequence[str]) -> Decision:
        with self._lock:
            self._roll_day()
            now = self.clock()
            for k in keys:
                dq = self._recent.setdefault(k, deque())
                while dq and now - dq[0] >= self.window_s:
                    dq.popleft()
                if len(dq) >= self.pv_n:
                    wait = self.window_s - (now - dq[0])
                    return Decision(False, "visitor_window", (
                        f"You have asked {self.pv_n} questions in the last "
                        f"{int(self.window_s // 60)} minutes. Please try again in about "
                        f"{max(1, round(wait / 60))} minute(s). This keeps the free AI service "
                        "available for everyone. The prepared questions are not limited."),
                        retry_after_s=wait)
                if self._daily.get(k, 0) >= self.pv_daily:
                    return Decision(False, "visitor_daily", (
                        f"You have used your {self.pv_daily} questions for today (resets at "
                        "00:00 UTC). The prepared questions still work."),
                        retry_after_s=self._seconds_to_midnight())
            if self._used_calls + self._res_calls + self.q_calls > self.g_calls:
                return Decision(False, "global_calls", self._global_msg(),
                                retry_after_s=self._seconds_to_midnight())
            if self._used_tokens + self._res_tokens + self.q_tokens > self.g_tokens:
                return Decision(False, "global_tokens", self._global_msg(),
                                retry_after_s=self._seconds_to_midnight())
            for k in keys:
                self._recent[k].append(now)
                self._daily[k] = self._daily.get(k, 0) + 1
            self._res_calls += self.q_calls
            self._res_tokens += self.q_tokens
            tid = self._next
            self._next += 1
            self._tickets[tid] = (list(keys), now)
            self._prune()
            return Decision(True, ticket=tid)

    @staticmethod
    def _global_msg() -> str:
        return ("Today's shared AI budget (a free-tier allowance) has been used up, so the "
                "question box is paused until 00:00 UTC. The prepared questions above still "
                "work and use no AI.")

    def commit(self, ticket: int, calls: int, tokens: int) -> None:
        with self._lock:
            if self._tickets.pop(ticket, None) is None:
                return
            self._res_calls -= self.q_calls
            self._res_tokens -= self.q_tokens
            self._roll_day()
            self._used_calls += max(0, calls)
            self._used_tokens += max(0, tokens)

    def release(self, ticket: int) -> None:
        """The question never reached the model (e.g. a failure before any call): refund it."""
        with self._lock:
            entry = self._tickets.pop(ticket, None)
            if entry is None:
                return
            keys, stamp = entry
            self._res_calls -= self.q_calls
            self._res_tokens -= self.q_tokens
            for k in keys:
                dq = self._recent.get(k)
                if dq and stamp in dq:
                    dq.remove(stamp)
                self._daily[k] = max(0, self._daily.get(k, 1) - 1)

    def remaining(self) -> dict[str, int]:
        with self._lock:
            self._roll_day()
            calls = max(0, self.g_calls - self._used_calls - self._res_calls)
            tokens = max(0, self.g_tokens - self._used_tokens - self._res_tokens)
            return {"calls": calls, "tokens": tokens,
                    "questions_left": min(calls // self.q_calls, tokens // self.q_tokens)}

    def _prune(self) -> None:
        if len(self._recent) > self.max_visitors:
            now = self.clock()
            for k in [k for k, dq in self._recent.items()
                      if not dq or now - dq[-1] >= self.window_s]:
                self._recent.pop(k, None)
                self._daily.pop(k, None)


def limiter_from_settings(read: Callable[[str], str | None]) -> ChatLimiter:
    """Build the public-chat limiter from settings (env vars or Streamlit secrets).

    Defaults sit below Groq's documented free-tier daily limits for the default model
    (100 requests and 200,000 tokens per day, console.groq.com/docs/rate-limits, checked
    2026-12-21): 60 calls and 120,000 tokens leave about 40% headroom for your own testing.
    """
    def num(name: str, default: int) -> int:
        try:
            return max(1, int(read(name) or default))
        except ValueError:
            return default

    return ChatLimiter(
        per_visitor_window=num("CHAT_PER_VISITOR_WINDOW", 5),
        window_s=60.0 * num("CHAT_WINDOW_MINUTES", 10),
        per_visitor_daily=num("CHAT_PER_VISITOR_DAILY", 15),
        global_daily_calls=num("CHAT_GLOBAL_DAILY_CALLS", 60),
        global_daily_tokens=num("CHAT_GLOBAL_DAILY_TOKENS", 120_000),
    )
