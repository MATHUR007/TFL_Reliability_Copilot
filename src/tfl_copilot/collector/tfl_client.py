"""Small, polite HTTP client for the TfL Unified API.

* explicit connect/read timeouts (never wait forever)
* retries with exponential backoff + jitter on network errors, HTTP 429 and 5xx
* honours the ``Retry-After`` header on 429
* a minimum gap between requests so we never burst
* the optional ``app_key`` is sent as a query parameter but never appears in logs/errors
"""

from __future__ import annotations

import logging
import random
import time
from dataclasses import dataclass
from typing import Any

import requests

log = logging.getLogger(__name__)

BASE_URL = "https://api.tfl.gov.uk"
USER_AGENT = "london-transport-copilot/0.1 (portfolio project; polite poller)"


class TflError(RuntimeError):
    """Raised when a request still fails after all retries."""

    def __init__(self, message: str, http_status: int | None = None, attempts: int = 0):
        super().__init__(message)
        self.http_status = http_status
        self.attempts = attempts


@dataclass
class FetchResult:
    data: Any
    http_status: int
    attempts: int
    latency_ms: int


class TflClient:
    def __init__(
        self,
        session: requests.Session | None = None,
        app_key: str | None = None,
        base_url: str = BASE_URL,
        timeout: tuple[float, float] = (5.0, 20.0),
        max_retries: int = 4,
        backoff_base_s: float = 1.0,
        backoff_cap_s: float = 30.0,
        min_request_gap_s: float = 0.5,
        sleep=time.sleep,
        clock=time.monotonic,
        rng: random.Random | None = None,
    ):
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
        self.app_key = app_key
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff_base_s = backoff_base_s
        self.backoff_cap_s = backoff_cap_s
        self.min_request_gap_s = min_request_gap_s
        self._sleep = sleep
        self._clock = clock
        self._rng = rng or random.Random()
        self._last_request_at: float | None = None

    # -- helpers -------------------------------------------------------------------------
    def _throttle(self) -> None:
        if self._last_request_at is not None:
            wait = self.min_request_gap_s - (self._clock() - self._last_request_at)
            if wait > 0:
                self._sleep(wait)

    def _backoff(self, attempt: int, retry_after: float | None) -> float:
        if retry_after is not None:
            return min(retry_after, 60.0)
        delay = min(self.backoff_cap_s, self.backoff_base_s * (2**attempt))
        return delay * (0.5 + self._rng.random() / 2)  # jitter in [0.5x, 1x]

    @staticmethod
    def _retry_after(resp: requests.Response) -> float | None:
        value = resp.headers.get("Retry-After")
        try:
            return float(value) if value is not None else None
        except ValueError:
            return None

    # -- public --------------------------------------------------------------------------
    def get_json(self, path: str, params: dict[str, str] | None = None) -> FetchResult:
        url = f"{self.base_url}{path}"
        query = dict(params or {})
        if self.app_key:
            query["app_key"] = self.app_key
        last_error = "unknown error"
        last_status: int | None = None
        total_attempts = self.max_retries + 1
        for attempt in range(total_attempts):
            self._throttle()
            started = self._clock()
            retry_after: float | None = None
            try:
                resp = self.session.get(url, params=query, timeout=self.timeout)
                self._last_request_at = self._clock()
                last_status = resp.status_code
                latency_ms = int((self._last_request_at - started) * 1000)
                if resp.status_code == 200:
                    try:
                        return FetchResult(resp.json(), 200, attempt + 1, latency_ms)
                    except ValueError as exc:  # invalid JSON: treat as transient
                        last_error = f"invalid JSON from {path}: {exc}"
                elif resp.status_code == 429 or resp.status_code >= 500:
                    retry_after = self._retry_after(resp)
                    last_error = f"HTTP {resp.status_code} from {path}"
                else:  # other 4xx: retrying will not help
                    raise TflError(f"HTTP {resp.status_code} from {path}", resp.status_code,
                                   attempt + 1)
            except (requests.ConnectionError, requests.Timeout) as exc:
                self._last_request_at = self._clock()
                # Do not format the exception: its text can contain the full URL (with the key).
                last_error = f"{type(exc).__name__} calling {path}"
            if attempt < total_attempts - 1:
                delay = self._backoff(attempt, retry_after)
                log.warning("%s - retry %d/%d in %.1fs", last_error, attempt + 1,
                            self.max_retries, delay)
                self._sleep(delay)
        raise TflError(last_error, last_status, total_attempts)

    def line_status(self, modes: tuple[str, ...]) -> FetchResult:
        return self.get_json(f"/Line/Mode/{','.join(modes)}/Status")

    def arrivals(self, line_ids: list[str]) -> FetchResult:
        return self.get_json(f"/Line/{','.join(line_ids)}/Arrivals")
