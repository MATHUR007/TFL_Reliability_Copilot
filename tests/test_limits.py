"""Public-chat protection: per-visitor and global caps, reset, refunds, thread safety."""

from __future__ import annotations

import threading
from datetime import UTC, datetime

from tfl_copilot.agent.limits import ChatLimiter, limiter_from_settings, visitor_keys


class Clock:
    def __init__(self, t=None):
        self.t = t or datetime(2026, 12, 1, 12, 0, tzinfo=UTC).timestamp()

    def __call__(self):
        return self.t


def lim(clock, **kw):
    base = dict(per_visitor_window=3, window_s=600, per_visitor_daily=5, global_daily_calls=40,
                global_daily_tokens=100_000, calls_per_question=4, tokens_per_question=8_000,
                clock=clock)
    base.update(kw)
    return ChatLimiter(**base)


def test_visitor_window_limit_then_recovery():
    ck = Clock()
    L = lim(ck)
    for _ in range(3):
        d = L.reserve(["a"])
        assert d.allowed
        L.commit(d.ticket, 2, 1000)
    d = L.reserve(["a"])
    assert not d.allowed and d.code == "visitor_window" and d.retry_after_s > 0
    assert "prepared questions" in d.message
    assert L.reserve(["b"]).allowed  # another visitor is unaffected
    ck.t += 601
    assert L.reserve(["a"]).allowed


def test_visitor_daily_limit_resets_at_utc_midnight():
    ck = Clock()
    L = lim(ck, per_visitor_window=99, per_visitor_daily=2)
    for _ in range(2):
        L.commit(L.reserve(["a"]).ticket, 1, 100)
    d = L.reserve(["a"])
    assert not d.allowed and d.code == "visitor_daily"
    ck.t += 13 * 3600  # past midnight UTC
    assert L.reserve(["a"]).allowed


def test_global_call_cap_stops_everyone_with_a_friendly_message():
    ck = Clock()
    L = lim(ck, global_daily_calls=8, per_visitor_window=99, per_visitor_daily=99)
    for i in range(2):  # 2 questions x 4 reserved calls = 8
        L.commit(L.reserve([f"v{i}"]).ticket, 4, 1000)
    d = L.reserve(["new-visitor"])
    assert not d.allowed and d.code == "global_calls"
    assert "00:00 UTC" in d.message and "prepared questions" in d.message
    ck.t += 86400
    assert L.reserve(["new-visitor"]).allowed


def test_global_token_cap():
    L = lim(Clock(), global_daily_tokens=20_000, per_visitor_window=99, per_visitor_daily=99)
    L.commit(L.reserve(["a"]).ticket, 1, 15_000)
    d = L.reserve(["b"])
    assert not d.allowed and d.code == "global_tokens"


def test_reservation_prevents_overshoot_by_concurrent_questions():
    L = lim(Clock(), global_daily_calls=8, per_visitor_window=99, per_visitor_daily=99)
    a, b, c = L.reserve(["a"]), L.reserve(["b"]), L.reserve(["c"])  # nothing committed yet
    assert a.allowed and b.allowed and not c.allowed


def test_commit_replaces_the_worst_case_reservation_with_real_usage():
    L = lim(Clock())
    d = L.reserve(["a"])
    assert L.remaining()["calls"] == 36
    L.commit(d.ticket, 2, 1000)
    assert L.remaining() == {"calls": 38, "tokens": 99_000, "questions_left": 9}


def test_release_refunds_budget_and_visitor_quota():
    L = lim(Clock(), per_visitor_window=1)
    d = L.reserve(["a"])
    assert not L.reserve(["a"]).allowed
    L.release(d.ticket)
    assert L.remaining()["calls"] == 40 and L.reserve(["a"]).allowed


def test_double_commit_is_ignored():
    L = lim(Clock())
    d = L.reserve(["a"])
    L.commit(d.ticket, 1, 10)
    L.commit(d.ticket, 99, 99999)
    assert L.remaining()["calls"] == 39


def test_visitor_keys_are_salted_hashes_and_never_raw():
    k = visitor_keys({"X-Forwarded-For": "203.0.113.9, 10.0.0.1"}, "sess1", "salt")
    assert len(k) == 2 and all("203.0.113.9" not in x and "sess1" not in x for x in k)
    assert visitor_keys({"X-Forwarded-For": "203.0.113.9"}, "other", "salt")[1] == k[1]
    assert visitor_keys({"X-Forwarded-For": "203.0.113.9"}, "other", "different")[1] != k[1]
    assert len(visitor_keys(None, "s", "salt")) == 1


def test_same_ip_new_session_still_shares_the_ip_quota():
    L = lim(Clock(), per_visitor_window=2)
    for sess in ("s1", "s2"):
        L.commit(L.reserve(visitor_keys({"x-forwarded-for": "1.2.3.4"}, sess, "x")).ticket, 1, 1)
    assert not L.reserve(visitor_keys({"x-forwarded-for": "1.2.3.4"}, "s3", "x")).allowed


def test_thread_safety_never_exceeds_global_cap():
    L = lim(Clock(), global_daily_calls=40, per_visitor_window=999, per_visitor_daily=999)
    ok = []

    def work(i):
        d = L.reserve([f"v{i}"])
        if d.allowed:
            ok.append(1)

    ts = [threading.Thread(target=work, args=(i,)) for i in range(60)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(ok) == 10  # 40 calls / 4 per question


def test_defaults_are_below_groq_free_tier_daily_limits():
    L = limiter_from_settings(lambda name: None)
    assert L.g_calls < 100 and L.g_tokens < 200_000  # documented: 100 requests, 200K tokens/day


def test_settings_override_and_bad_values_fall_back():
    vals = {"CHAT_GLOBAL_DAILY_CALLS": "20", "CHAT_PER_VISITOR_DAILY": "oops"}
    L = limiter_from_settings(vals.get)
    assert L.g_calls == 20 and L.pv_daily == 15
