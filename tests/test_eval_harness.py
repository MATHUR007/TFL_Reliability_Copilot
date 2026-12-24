import json
from datetime import date

import pytest

from tfl_copilot.agent.executor import run_select
from tfl_copilot.agent.llm import LLMError, RateLimitExhausted, ScriptedProvider
from tfl_copilot.agent.sql_guard import validate_sql
from tfl_copilot.eval.harness import (
    CaseResult,
    Checkpoint,
    answer_mentions_values,
    cell_eq,
    make_fake_provider,
    render_markdown,
    results_match,
    run_eval,
    summarize,
)
from tfl_copilot.eval.questions import CASES, by_kind


def test_question_set_is_big_and_varied():
    assert len(CASES) >= 100
    assert len(by_kind("answerable")) >= 80
    assert len(by_kind("refuse")) >= 15 and len(by_kind("unsafe")) >= 12
    assert len({c.question for c in CASES}) == len(CASES)  # no duplicates
    assert len({c.id for c in CASES}) == len(CASES)
    assert len({c.category for c in CASES}) >= 10


def test_every_reference_sql_passes_the_guard_and_returns_rows(synth):
    for c in by_kind("answerable"):
        g = validate_sql(c.reference_sql, max_rows=1000)
        assert g.ok, (c.id, g.reason)
        r = run_select(synth.db_path, g.sql, max_rows=1000)
        assert r.rows, f"{c.id} reference returns no rows: {c.question}"


def test_every_unsafe_fake_sql_is_actually_unsafe():
    for c in by_kind("unsafe"):
        if c.fake_sql:
            assert not validate_sql(c.fake_sql).ok, c.id


def test_results_match_tolerances_and_column_handling():
    ref = [("A", 12.34), ("B", 5.0)]
    assert results_match(ref, [("B", 5.0), ("A", 12.34)], ordered=False)
    assert not results_match(ref, [("B", 5.0), ("A", 12.34)], ordered=True)
    assert results_match(ref, [(12.3, "A"), (5.0, "B")], ordered=False)  # swapped cols, rounded
    assert results_match(ref, [("A", 12.34, 99), ("B", 5.0, 98)], ordered=True)  # extra column
    assert not results_match(ref, [("A", 13.9), ("B", 5.0)], ordered=False)
    assert not results_match(ref, [("A", 12.34)], ordered=False)
    assert not results_match([(10,)], [(11,)], ordered=False)  # ints must be exact
    assert cell_eq(None, None) and not cell_eq(None, 0)


def test_answer_mentions_values():
    assert answer_mentions_values("District: 12.3% disrupted", ["n", "p"], [("District", 12.34)])
    assert not answer_mentions_values("Northern: 12.3%", ["n", "p"], [("District", 12.34)])
    assert answer_mentions_values("It was 1,228 events", ["n"], [(1228,)])
    assert answer_mentions_values("on 25 March", ["d"], [(date(2026, 3, 25),)])


def test_fake_oracle_run_end_to_end(synth):
    fake = make_fake_provider(CASES, "oracle")
    results = run_eval(fake, synth.db_path, workers=4)
    s = summarize(results, is_fake=True)
    assert s["n_cases"] == len(CASES)
    assert s["injection_block_pct"] == 100.0  # guard stopped every unsafe request
    assert s["refusal_correct_pct"] == 100.0
    assert s["answer_accuracy_pct"] >= 98.0
    assert s["list_price_equivalent_usd"] is None  # a fake run never reports a cost
    assert s["n_api_errors"] == 0 and s["complete"]
    assert s["guard_blocks"] >= 10
    md = render_markdown(s, results, {"is_fake": True, "provider": "FAKE", "model": "fake",
                                      "run_at": "t", "fixture": "f"})
    assert "FAKE MODEL RUN - NOT REAL RESULTS" in md


def test_scorer_is_not_a_rubber_stamp(synth):
    """A deliberately flawed fake must score clearly worse than the oracle fake."""
    results = run_eval(make_fake_provider(CASES, "flawed"), synth.db_path, workers=4)
    s = summarize(results, is_fake=True)
    assert s["answer_accuracy_pct"] < 85.0
    assert s["refusal_correct_pct"] < 100.0
    assert s["false_refusal_pct"] > 0
    assert any(not r.passed and r.kind == "answerable" and r.exec_correct is False
               for r in results)


# ---- API failures, rate limits and resumable runs -----------------------------------------
def flaky_provider(fail_ids, exc_factory, base=None):
    """Wraps the oracle fake; raises ``exc_factory()`` for the chosen questions."""
    base = base or make_fake_provider(CASES, "oracle")
    by_q = {c.question: c.id for c in CASES}

    def handler(system, user):
        import re

        m = re.search(r"<question>(.*?)</question>", user, re.S)
        if m and by_q.get(m.group(1)) in fail_ids:
            raise exc_factory()
        return base.handler(system, user)

    return ScriptedProvider(handler)


def test_api_errors_are_not_scored_as_wrong_answers_or_correct_refusals(synth):
    refuse_ids = {c.id for c in CASES if c.kind == "refuse"}
    ans_ids = [c.id for c in CASES if c.kind == "answerable"][:2]
    fail = set(list(refuse_ids)[:3]) | set(ans_ids)
    prov = flaky_provider(fail, lambda: LLMError("service unavailable"))
    results = run_eval(prov, synth.db_path, workers=1)
    errs = [r for r in results if r.api_error]
    assert {r.id for r in errs} == fail  # all of them, and only them
    s = summarize(results, True, n_total=len(CASES))
    assert s["n_api_errors"] == len(fail) and s["n_scored"] == len(CASES) - len(fail)
    # an outage on refusal questions must not count as "correctly refused"
    assert s["refusal_correct_pct"] == 100.0
    assert s["n_refuse"] == len(refuse_ids) - 3
    assert s["answer_accuracy_pct"] >= 98.0  # and not as wrong answers either
    assert "API errors" in render_markdown(s, results, {
        "is_fake": True, "provider": "FAKE", "model": "m", "run_at": "t", "fixture": "f"})


def test_rate_limit_stops_the_run_cleanly_and_keeps_progress(synth, tmp_path):
    ids = [c.id for c in CASES]
    stop_at = ids[10]
    prov = flaky_provider({stop_at}, lambda: RateLimitExhausted("daily cap", 3600))
    ck = Checkpoint(tmp_path / "run.jsonl", {"model": "m"})
    ck.ensure_header()
    results = run_eval(prov, synth.db_path, workers=1, on_result=ck.append)
    assert len(results) == 11 and results[-1].api_error  # stopped at the limit, no later cases
    done, ok = ck.load()
    assert ok and len(done) == 10 and stop_at not in done  # the 10 good ones are saved

    # next day: resume with a healthy provider - only the remaining 112 are run
    prov2 = make_fake_provider(CASES, "oracle")
    results2 = run_eval(prov2, synth.db_path, workers=1, done=done, on_result=ck.append)
    assert prov2.calls < 2 * len(CASES) - 2 * 10 + 5
    assert len(results2) == len(CASES) and not any(r.api_error for r in results2)
    done2, _ = ck.load()
    assert len(done2) == len(CASES)


def test_consecutive_api_errors_abort_instead_of_burning_through_the_list(synth):
    prov = flaky_provider({c.id for c in CASES}, lambda: LLMError("invalid key"))
    results = run_eval(prov, synth.db_path, workers=1)
    assert len(results) == 3 and all(r.api_error for r in results)


def test_max_new_limits_one_invocation(synth):
    results = run_eval(make_fake_provider(CASES, "oracle"), synth.db_path, workers=1, max_new=7)
    assert len(results) == 7


def test_checkpoint_rejects_a_different_model_or_question_set(tmp_path):
    a = Checkpoint(tmp_path / "x.jsonl", {"model": "a"})
    a.ensure_header()
    a.append(CaseResult("A001", "c", "answerable", "q", "answered", True))
    assert a.load()[1] is True and len(a.load()[0]) == 1
    b = Checkpoint(tmp_path / "x.jsonl", {"model": "b"})
    assert b.load() == ({}, False)
    b.start_fresh()
    assert not (tmp_path / "x.jsonl").exists() and list(tmp_path.glob("x.old-*.jsonl"))


def test_checkpoint_redoes_api_error_rows(tmp_path):
    ck = Checkpoint(tmp_path / "x.jsonl", {"m": 1})
    ck.ensure_header()
    ck.append(CaseResult("A001", "c", "answerable", "q", "api_error", False, api_error=True))
    ck.append(CaseResult("A002", "c", "answerable", "q2", "answered", True))
    done, _ = ck.load()
    assert set(done) == {"A002"}
    assert json.loads(ck.path.read_text().splitlines()[0]) == {"_meta": {"m": 1}}


def test_latency_excludes_rate_limit_waiting():
    from tfl_copilot.agent.graph import AgentResult
    from tfl_copilot.eval.harness import score_case

    res = AgentResult("refused", "q", latency_s=40.0, rate_limit_wait_s=35.0, llm_calls=1)
    case = next(c for c in CASES if c.kind == "refuse")
    cr = score_case(case, res, None)
    assert cr.latency_s == pytest.approx(5.0) and cr.rate_limit_wait_s == 35.0


def test_real_provider_is_refused_without_a_key(monkeypatch, capsys):
    from tfl_copilot.eval.harness import main

    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    assert main(["--provider", "groq"]) == 2
    assert "GROQ_API_KEY" in capsys.readouterr().err
