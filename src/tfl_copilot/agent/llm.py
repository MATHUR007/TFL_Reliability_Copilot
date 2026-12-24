"""A small provider interface so the agent does not care which LLM is behind it.

* ``GroqProvider``     - real calls to Groq (free tier available) with the official ``groq`` SDK.
* ``ScriptedProvider`` - a fake for tests / the eval *harness check*. Anything produced with it
                         is labelled FAKE and is never a measure of real model quality.

Free tiers are rate limited, so ``GroqProvider`` paces itself (requests/min and tokens/min),
honours ``429`` + ``retry-after`` with bounded retries, and reports the time spent waiting
SEPARATELY from the model's own latency. Failures raise ``LLMError`` - never a fake answer.
"""

from __future__ import annotations

import logging
import os
import random
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from ..config import DEFAULT_RPM, DEFAULT_TPM, PRICE_PER_MTOK, groq_api_key, groq_model

log = logging.getLogger(__name__)


class AgentUnavailable(RuntimeError):
    """The agent cannot run at all (e.g. no API key configured)."""


class LLMError(RuntimeError):
    """A model API call failed (network, auth, server error ...). Never scored as an answer."""

    waited_s: float = 0.0  # time slept (pacing/back-off) before giving up


class RateLimitExhausted(LLMError):
    """Rate limit hit and the wait is too long / retries ran out (typically the DAILY cap)."""

    def __init__(self, message: str, retry_after_s: float | None = None):
        super().__init__(message)
        self.retry_after_s = retry_after_s


NO_KEY_MESSAGE = (
    "The question-answering agent needs a Groq API key (the free tier is enough). Create one at "
    "https://console.groq.com/keys, copy `.env.example` to `.env`, set GROQ_API_KEY=..., and "
    "restart. Everything else in the app works without a key."
)

PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "enum": ["answer", "refuse"]},
        "reason": {"type": "string"},
        "sql": {"type": "string"},
    },
    "required": ["decision", "reason", "sql"],
    "additionalProperties": False,
}


@dataclass
class LLMResponse:
    text: str
    input_tokens: int = 0
    output_tokens: int = 0
    latency_s: float = 0.0  # time inside the successful API call only
    rate_limit_wait_s: float = 0.0  # pacing + 429 back-off sleeps (NOT model latency)
    retries: int = 0
    model: str = ""


class LLMProvider(Protocol):
    name: str
    model: str
    is_fake: bool

    def complete(self, system: str, user: str, max_tokens: int = 2000, effort: str = "medium",
                 json_schema: dict | None = None) -> LLMResponse: ...


def estimate_cost_usd(model: str, input_tokens: int, output_tokens: int) -> float | None:
    """LIST-PRICE-EQUIVALENT cost in USD (what these tokens would cost on the paid plan)."""
    prices = PRICE_PER_MTOK.get(model)
    if prices is None:
        return None
    return (input_tokens * prices[0] + output_tokens * prices[1]) / 1_000_000


class Pacer:
    """Client-side sliding-window limiter for requests/min and (estimated) tokens/min.

    Cheaper than being rejected: it sleeps just long enough to stay under the documented limits.
    The 429 handler in ``GroqProvider`` is the safety net if our estimate is off.
    """

    def __init__(self, rpm: int, tpm: int, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self.rpm, self.tpm = max(1, rpm), max(1, tpm)
        self._events: deque[tuple[float, int]] = deque()  # (time, tokens)
        self._clock, self._sleep = clock, sleep
        self._lock = threading.Lock()

    def _trim(self, now: float) -> None:
        while self._events and now - self._events[0][0] >= 60.0:
            self._events.popleft()

    def wait_time(self, est_tokens: int) -> float:
        now = self._clock()
        self._trim(now)
        wait = 0.0
        if len(self._events) >= self.rpm:
            wait = max(wait, 60.0 - (now - self._events[0][0]))
        if est_tokens <= self.tpm:  # a request bigger than the limit can never fit; let it go
            used = sum(t for _, t in self._events)
            i = 0
            ev = list(self._events)
            while used + est_tokens > self.tpm and i < len(ev):
                used -= ev[i][1]
                wait = max(wait, 60.0 - (now - ev[i][0]))
                i += 1
        return max(0.0, wait)

    def acquire(self, est_tokens: int) -> float:
        """Block until the request fits; returns seconds slept."""
        slept = 0.0
        with self._lock:  # one request at a time passes the gate
            while True:
                w = self.wait_time(est_tokens)
                if w <= 0:
                    break
                self._sleep(w + 0.05)
                slept += w + 0.05
            self._events.append((self._clock(), est_tokens))
        return slept

    def record_actual(self, est_tokens: int, actual_tokens: int) -> None:
        with self._lock:
            for i in range(len(self._events) - 1, -1, -1):
                t, e = self._events[i]
                if e == est_tokens:
                    self._events[i] = (t, actual_tokens)
                    break


def _retry_after_s(exc: Exception) -> float | None:
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    raw = headers.get("retry-after") or headers.get("Retry-After")
    try:
        return float(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


class GroqProvider:
    """Groq chat completions (OpenAI-compatible) via the official SDK.

    * default model ``openai/gpt-oss-120b`` (see config.py for why)
    * the plan call passes a JSON schema (strict structured output); if the API rejects
      ``response_format`` we fall back to plain text, which the agent parses defensively
    * ``reasoning_effort`` low/medium/high is passed through; reasoning text is excluded
    * no ``temperature`` is set: reasoning models are used at their defaults
    """

    is_fake = False
    name = "groq"

    def __init__(self, model: str | None = None, api_key: str | None = None, client: Any = None,
                 rpm: int | None = None, tpm: int | None = None, max_retries: int = 4,
                 max_wait_s: float = 90.0, timeout_s: float = 60.0,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic):
        import groq

        key = api_key or groq_api_key()
        if client is None and not key:
            raise AgentUnavailable(NO_KEY_MESSAGE)
        self._groq = groq
        # max_retries=0: WE own retries so every wait is measured and bounded
        self.client = client or groq.Groq(api_key=key, timeout=timeout_s, max_retries=0)
        self.model = model or groq_model()
        self.max_retries, self.max_wait_s = max_retries, max_wait_s
        self._sleep = sleep
        self.pacer = Pacer(rpm or int(os.environ.get("GROQ_RPM", DEFAULT_RPM)),
                           tpm or int(os.environ.get("GROQ_TPM", DEFAULT_TPM)),
                           clock=clock, sleep=sleep)
        self._structured = True

    def _request(self, system: str, user: str, max_tokens: int, effort: str,
                 json_schema: dict | None) -> Any:
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
            "max_completion_tokens": max_tokens,
            "reasoning_effort": effort,
            "include_reasoning": False,
        }
        if json_schema is not None and self._structured:
            kwargs["response_format"] = {"type": "json_schema", "json_schema": {
                "name": "plan", "strict": True, "schema": json_schema}}
        try:
            return self.client.chat.completions.create(**kwargs)
        except self._groq.BadRequestError as exc:
            msg = str(exc).lower()
            if "response_format" in kwargs and ("response_format" in msg or "schema" in msg):
                log.warning("structured output rejected (%s); using plain text", exc)
                self._structured = False
                kwargs.pop("response_format", None)
                return self.client.chat.completions.create(**kwargs)
            raise

    def complete(self, system: str, user: str, max_tokens: int = 2000, effort: str = "medium",
                 json_schema: dict | None = None) -> LLMResponse:
        est = int((len(system) + len(user)) / 3.5) + max_tokens // 2
        waited = self.pacer.acquire(est)
        g = self._groq
        retries = 0
        while True:
            started = time.perf_counter()
            try:
                resp = self._request(system, user, max_tokens, effort, json_schema)
            except g.RateLimitError as exc:
                ra = _retry_after_s(exc)
                if retries >= self.max_retries or ra is None or ra > self.max_wait_s:
                    err = RateLimitExhausted(
                        f"Groq rate limit reached (retry-after "
                        f"{'unknown' if ra is None else f'{ra:.0f}s'}); this is usually the daily "
                        "cap on the free tier. Try again later.", ra)
                    err.waited_s = waited
                    raise err from exc
                retries += 1
                pause = ra + random.uniform(0.0, 0.5)
                log.warning("429 from Groq; waiting %.1fs (retry %d/%d)", pause, retries,
                            self.max_retries)
                self._sleep(pause)
                waited += pause
                continue
            except (g.APIConnectionError, g.APITimeoutError, g.InternalServerError) as exc:
                if retries >= self.max_retries:
                    err = LLMError(f"Groq API unreachable or failing after {retries} retries: "
                                   f"{type(exc).__name__}")
                    err.waited_s = waited
                    raise err from exc
                retries += 1
                pause = min(self.max_wait_s, 2.0 ** retries) + random.uniform(0.0, 0.5)
                self._sleep(pause)
                waited += pause
                continue
            except g.AuthenticationError as exc:
                raise LLMError("Groq rejected the API key (401). Check GROQ_API_KEY in .env."
                               ) from exc
            except g.APIStatusError as exc:
                raise LLMError(f"Groq API error {exc.status_code}: {str(exc)[:200]}") from exc
            latency = time.perf_counter() - started
            choice = resp.choices[0]
            usage = getattr(resp, "usage", None)
            tin = getattr(usage, "prompt_tokens", 0) or 0
            tout = getattr(usage, "completion_tokens", 0) or 0
            self.pacer.record_actual(est, tin + tout)
            if getattr(choice, "finish_reason", "") == "length":
                raise LLMError("The model ran out of tokens before finishing its reply.")
            return LLMResponse(text=choice.message.content or "", input_tokens=tin,
                               output_tokens=tout, latency_s=latency, rate_limit_wait_s=waited,
                               retries=retries, model=getattr(resp, "model", self.model))


class ScriptedProvider:
    """FAKE model for tests and for checking the eval harness plumbing."""

    is_fake = True
    name = "FAKE (scripted)"
    model = "fake-model"

    def __init__(self, handler: Callable[[str, str], str]):
        self.handler = handler
        self.calls = 0

    def complete(self, system: str, user: str, max_tokens: int = 2000, effort: str = "medium",
                 json_schema: dict | None = None) -> LLMResponse:
        self.calls += 1
        started = time.perf_counter()
        text = self.handler(system, user)
        return LLMResponse(text=text, latency_s=time.perf_counter() - started, model=self.model)


def get_provider(model: str | None = None) -> LLMProvider | None:
    """Return a real provider, or None if no API key is configured."""
    if not groq_api_key():
        return None
    return GroqProvider(model=model)
