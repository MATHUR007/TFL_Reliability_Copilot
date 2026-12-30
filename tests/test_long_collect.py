"""The long-running collector: its timing, pushing and stopping, with a fake clock."""

from __future__ import annotations

import signal
from datetime import UTC, datetime

import pytest

from tfl_copilot.cloud import long_collect
from tfl_copilot.cloud.gitdata import GitError
from tfl_copilot.cloud.long_collect import StopSignal, run_long
from tfl_copilot.collector.collect import PollResult


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def harness(duration_min=330, interval_min=5, push_min=30, poll_seconds=2.0, on_poll=None,
            on_push=None):
    clock, stop = Clock(), StopSignal()
    polls, pushes = [], []

    def poll():
        polls.append(clock.t - 1000.0)
        if on_poll:
            on_poll(len(polls), stop)
        clock.t += poll_seconds
        return PollResult(poll_id=str(len(polls)), polled_at=datetime.now(UTC), status_ok=True,
                          n_status_rows=19)

    def push():
        if on_push:
            on_push(len(pushes) + 1, stop)
        pushes.append(len(polls))
        clock.t += 3
        return "pushed"

    def run():
        return run_long(poll, push, duration_s=duration_min * 60, interval_s=interval_min * 60,
                        push_every_s=push_min * 60, stop=stop, clock=clock, sleep=clock.sleep)

    return run, polls, pushes


def test_default_run_polls_every_five_minutes_and_pushes_about_every_thirty():
    run, polls, pushes = harness()
    s = run()
    assert s.polls == 66 and s.stopped_by is None
    assert all(abs(t - i * 300) < 1 for i, t in enumerate(polls))  # fixed cadence, no drift
    # after poll 1, then after the polls at 30, 60, ... 300 minutes, then the final push
    assert pushes == [1, 7, 13, 19, 25, 31, 37, 43, 49, 55, 61, 66]
    assert max(b - a for a, b in zip(pushes, pushes[1:], strict=False)) <= 6  # <= 30 min at risk


def test_no_poll_starts_at_or_after_the_deadline():
    run, polls, _ = harness(duration_min=10, interval_min=5)
    run()
    assert [round(t) for t in polls] == [0, 300]


def test_slow_poll_skips_missed_ticks_instead_of_bursting():
    run, polls, _ = harness(duration_min=30, poll_seconds=700)
    run()
    assert [round(t) for t in polls] == [0, 900]


def test_a_failed_push_is_retried_after_the_next_poll():
    def on_push(n, stop):
        if n == 1 and not failed:
            failed.append(True)
            raise GitError("network down")

    failed = []
    run, _, pushes = harness(duration_min=20, on_push=on_push)
    s = run()
    assert s.failed_pushes == 1 and pushes[0] == 2


def test_a_failing_last_push_turns_the_run_red():
    def on_push(n, stop):
        raise GitError("no permission")

    run, _, _ = harness(duration_min=10, on_push=on_push)
    with pytest.raises(GitError):
        run()


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_a_signal_while_sleeping_stops_at_once_and_pushes(sig):
    run, polls, pushes = harness()

    def raise_later(n, stop):
        if n == 3:
            stop.handle(sig)  # arrives during the third poll (or the request inside it)

    run, polls, pushes = harness(on_poll=raise_later)
    s = run()
    assert s.stopped_by == signal.Signals(sig).name
    assert len(polls) == 3 and pushes[-1] == 3


def test_a_signal_during_a_push_does_not_cut_the_push_short():
    def on_push(n, stop):
        if n == 2:
            stop.handle(signal.SIGINT)  # must not raise in here
            stop.handle(signal.SIGTERM)

    run, polls, pushes = harness(on_push=on_push)
    s = run()
    assert s.stopped_by == "SIGINT"  # the first one is reported
    assert len(polls) == 7 and pushes == [1, 7, 7]  # push finished, then the final push


def test_real_signal_handlers_are_installed_and_restored():
    before = signal.getsignal(signal.SIGTERM)
    stop = StopSignal()
    with stop.installed():
        with pytest.raises(long_collect.Stopped), stop.interruptible():
            signal.raise_signal(signal.SIGTERM)
        signal.raise_signal(signal.SIGINT)  # outside: only noted
    assert stop.requested == "SIGTERM"
    assert signal.getsignal(signal.SIGTERM) == before


def test_stopped_is_not_swallowed_by_except_exception():
    assert not issubclass(long_collect.Stopped, Exception)
