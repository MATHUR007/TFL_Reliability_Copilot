"""Long-running cloud collector: one workflow run polls for hours and pushes as it goes.

Why: GitHub starts scheduled workflows late and drops many of them. With a cron every ten
minutes this repository got about four runs a day, i.e. about four polls a day. So instead of
"one run = one poll", one run polls every 5 minutes for about 5.5 hours (a job may run for at
most 6) and commits to the data branch about every 30 minutes and at the end.

Stopping: when a run is cancelled, GitHub sends the step's process SIGINT, 7.5 s later SIGTERM,
and 2.5 s later kills it. Both signals end the loop early and go straight to the last push. A
signal that arrives during a push is only noted, so a push is never cut in half.
"""

from __future__ import annotations

import logging
import signal
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

from ..collector.collect import PollResult
from .gitdata import GitError

log = logging.getLogger(__name__)

DEFAULT_DURATION_MIN = 330
MAX_DURATION_MIN = 340  # the job limit is 360 minutes; leave room for set-up and the last push
DEFAULT_PUSH_EVERY_MIN = 30
_SLEEP_SLICE_S = 0.5  # sleep in slices so a signal is noticed quickly on every OS


class Stopped(BaseException):
    """A stop signal arrived while waiting (for the clock or for TfL).

    Deliberately not an ``Exception``: no ``except Exception`` on the way up may swallow it.
    """


class StopSignal:
    def __init__(self) -> None:
        self.requested: str | None = None  # name of the first signal received
        self._may_raise = False

    def handle(self, signum: int, frame: object = None) -> None:
        self.requested = self.requested or signal.Signals(signum).name
        if self._may_raise:
            self._may_raise = False  # raise once; later signals are only noted
            raise Stopped

    @contextmanager
    def installed(self) -> Iterator[StopSignal]:
        """Handle SIGINT and SIGTERM (and Ctrl+Break on Windows) inside this block."""
        sigs = [getattr(signal, n) for n in ("SIGINT", "SIGTERM", "SIGBREAK")
                if hasattr(signal, n)]
        previous = [(s, signal.signal(s, self.handle)) for s in sigs]
        try:
            yield self
        finally:
            for s, old in previous:
                signal.signal(s, old)

    @contextmanager
    def interruptible(self) -> Iterator[None]:
        """Inside this block a stop signal raises ``Stopped`` at once."""
        if self.requested:
            raise Stopped
        self._may_raise = True
        try:
            yield
        finally:
            self._may_raise = False


@dataclass
class RunSummary:
    polls: int = 0
    failed_polls: int = 0
    pushes: int = 0
    failed_pushes: int = 0
    stopped_by: str | None = None
    errors: list[str] = field(default_factory=list)

    def text(self) -> str:
        how = f"stopped early by {self.stopped_by}" if self.stopped_by else "ran to the end"
        return (f"{self.polls} polls ({self.failed_polls} with TfL errors), {self.pushes} pushes "
                f"({self.failed_pushes} failed and retried), {how}")


def run_long(
    poll: Callable[[], PollResult],
    push: Callable[[], str],
    *,
    duration_s: float,
    interval_s: float,
    push_every_s: float,
    stop: StopSignal,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> RunSummary:
    """Poll every ``interval_s`` for ``duration_s``; push after the first poll, then every
    ``push_every_s``, and once more at the end however the loop ends.

    A push that fails mid-run is retried after the next poll (nothing is lost: the commit stays
    in the local checkout). If the LAST push fails the error is raised, so the run turns red.
    """
    start = clock()
    deadline = start + duration_s
    next_poll = next_push = start
    s = RunSummary()
    try:
        while True:
            with stop.interruptible():
                res = poll()
            s.polls += 1
            if not res.ok:
                s.failed_polls += 1
                s.errors += res.errors
            log.info("poll %s ok=%s status_rows=%d arrival_rows=%d %s", res.poll_id, res.ok,
                     res.n_status_rows, res.n_arrival_rows, "; ".join(res.errors))
            if clock() >= next_push:
                try:
                    if push() == "pushed":
                        s.pushes += 1
                    while next_push <= clock():
                        next_push += push_every_s
                except GitError as exc:
                    s.failed_pushes += 1
                    log.warning("push failed, will retry after the next poll: %s", exc)
            next_poll += interval_s
            now = clock()
            if next_poll < now:  # fell behind: skip missed ticks, never fire a burst
                next_poll += ((now - next_poll) // interval_s + 1) * interval_s
            if next_poll >= deadline:
                break
            with stop.interruptible():
                while (left := next_poll - clock()) > 0:
                    sleep(min(left, _SLEEP_SLICE_S))
    except Stopped:
        log.warning("stop signal received (%s): pushing what has been collected", stop.requested)
    finally:
        if push() == "pushed":
            s.pushes += 1
    s.stopped_by = stop.requested
    return s
