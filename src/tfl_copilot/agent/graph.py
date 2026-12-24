"""The agent: question -> SQL -> validate -> execute -> grounded answer, as a LangGraph graph.

                +--> refused (model says the data cannot support it)
 preflight -> plan --> validate --(repair, max 2)--> plan
                          |
                          v
                       execute --(repair on SQL error)--> plan
                          |
                          v
                      check_support --> no_data (0 rows)
                          |
                          v
                        answer -> grounding check -> END

Every branch ends in a typed ``AgentResult`` the UI can render: answered / refused / blocked /
no_data / error / unavailable.
"""

from __future__ import annotations

import contextlib
import json
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from ..config import DEFAULT_MODEL
from .executor import QueryFailed, QueryTimeout, run_select
from .llm import (
    NO_KEY_MESSAGE,
    PLAN_SCHEMA,
    LLMError,
    LLMProvider,
    RateLimitExhausted,
    estimate_cost_usd,
)
from .schema_context import ANSWER_SYSTEM, DataStatus, build_system_prompt, read_data_status
from .sql_guard import DEFAULT_MAX_ROWS, validate_sql

MAX_ATTEMPTS = 3  # first try + 2 repairs
ROWS_IN_PROMPT = 40
MIN_DAYS_FOR_PATTERNS = 7


@dataclass
class AgentResult:
    # answered | refused | blocked | no_data | error | unavailable | api_error
    # api_error = the model API itself failed (limit, network, auth). It is NOT an answer and
    # NOT a refusal, and the eval reports it separately.
    status: str
    question: str
    answer: str = ""
    sql: str | None = None
    columns: list[str] = field(default_factory=list)
    rows: list[tuple] = field(default_factory=list)
    truncated: bool = False
    reason: str = ""  # why refused / blocked / failed
    caveats: list[str] = field(default_factory=list)
    grounding_warnings: list[str] = field(default_factory=list)
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    list_price_usd: float | None = None  # list-price EQUIVALENT, not money spent
    latency_s: float = 0.0  # wall time of the whole question
    model_latency_s: float = 0.0  # time inside model API calls
    rate_limit_wait_s: float = 0.0  # pacing / 429 back-off sleeps, NOT model latency
    rate_limited: bool = False  # the API's (daily) limit stopped this question
    guard_code: str | None = None
    attempts: int = 0
    provider: str = ""
    is_fake: bool = False


class _State(TypedDict, total=False):
    question: str
    sql: str
    plan_reason: str
    decision: str
    feedback: str
    attempt: int
    status: str
    reason: str
    guard_code: str
    columns: list[str]
    rows: list[tuple]
    truncated: bool
    answer: str
    caveats: list[str]
    grounding_warnings: list[str]


def parse_plan(text: str) -> dict[str, Any]:
    """Pull the JSON object out of a model reply (tolerates code fences / extra prose)."""
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("no JSON object in model reply")
    obj = json.loads(text[start:end + 1])
    if obj.get("decision") not in ("answer", "refuse"):
        raise ValueError("decision must be 'answer' or 'refuse'")
    return obj


def _fmt(v: Any) -> str:
    if isinstance(v, float):
        return f"{v:.4g}" if abs(v) < 1e-3 else f"{v:.2f}".rstrip("0").rstrip(".")
    if isinstance(v, datetime | date):
        return str(v)
    if isinstance(v, Decimal):
        return str(v)
    return str(v)


def rows_to_text(columns: list[str], rows: list[tuple], limit: int = ROWS_IN_PROMPT) -> str:
    lines = [" | ".join(columns)]
    for r in rows[:limit]:
        lines.append(" | ".join(_fmt(v) for v in r))
    if len(rows) > limit:
        lines.append(f"... ({len(rows) - limit} more rows not shown)")
    return "\n".join(lines)


_NUM = re.compile(r"(?<![\w.])-?\d[\d,]*\.?\d*")


def ungrounded_numbers(answer: str, question: str, columns: list[str],
                       rows: list[tuple]) -> list[str]:
    """Numbers quoted in the answer that cannot be traced to the result rows or the question.

    A *soft* check: it catches the most common hallucination (a figure that is not in the
    data). Values are matched after rounding to 0/1/2 decimals; tiny integers (<= 12, e.g.
    "top 3", months) and 4-digit years are ignored.
    """
    allowed: set[str] = set()
    pool: list[float] = []
    for r in rows:
        for v in r:
            if isinstance(v, bool):
                continue
            if isinstance(v, int | float | Decimal):
                pool.append(float(v))
            elif isinstance(v, datetime | date | str):
                for m in _NUM.findall(str(v)):
                    with contextlib.suppress(ValueError):
                        pool.append(float(m.replace(",", "")))
    for m in _NUM.findall(question):
        with contextlib.suppress(ValueError):
            pool.append(float(m.replace(",", "")))
    for v in pool:
        for nd in (0, 1, 2):
            allowed.add(f"{round(v, nd):.{nd}f}")
        allowed.add(f"{round(v):d}")
    # derived numbers a summary legitimately mentions
    pool_vals = pool[:]
    if len(rows) > 0:
        pool_vals.append(float(len(rows)))
    for v in pool_vals:
        for nd in (0, 1, 2):
            allowed.add(f"{round(v, nd):.{nd}f}")
    bad = []
    for tok in _NUM.findall(answer):
        raw = tok.replace(",", "").rstrip(".")
        try:
            val = float(raw)
        except ValueError:
            continue
        if abs(val) <= 12 and float(val).is_integer():
            continue
        if re.fullmatch(r"(19|20)\d\d", raw):
            continue
        cands = {f"{round(val, nd):.{nd}f}" for nd in (0, 1, 2)}
        if not (cands & allowed):
            # allow 0.1 tolerance for a model that rounded 94.349 -> 94.3 / 94.4
            if any(abs(val - p) <= 0.051 or abs(val - p) / max(abs(p), 1e-9) <= 0.0006
                   for p in pool_vals):
                continue
            bad.append(tok)
    return bad


class Agent:
    def __init__(self, provider: LLMProvider | None, db_path: Path | str,
                 max_rows: int = DEFAULT_MAX_ROWS, timeout_s: float = 10.0):
        self.provider = provider
        self.db_path = Path(db_path)
        self.max_rows = max_rows
        self.timeout_s = timeout_s
        self._usage = {"calls": 0, "in": 0, "out": 0, "model_s": 0.0, "wait_s": 0.0}
        self._status: DataStatus | None = None
        self._system: str | None = None
        self.graph = self._build()

    # -- LLM helper --------------------------------------------------------------------
    def _llm(self, system: str, user: str, max_tokens: int, effort: str,
             json_schema: dict | None = None) -> str:
        assert self.provider is not None
        try:
            r = self.provider.complete(system, user, max_tokens=max_tokens, effort=effort,
                                       json_schema=json_schema)
        except LLMError:
            raise
        self._usage["calls"] += 1
        self._usage["in"] += r.input_tokens
        self._usage["out"] += r.output_tokens
        self._usage["model_s"] += r.latency_s
        self._usage["wait_s"] += r.rate_limit_wait_s
        return r.text

    # -- nodes -------------------------------------------------------------------------
    def _preflight(self, s: _State) -> _State:
        self._status = read_data_status(self.db_path)
        self._system = build_system_prompt(self.db_path)
        if not self._status.has_data:
            return {"status": "no_data",
                    "reason": "The warehouse contains no observations yet. Run the collector "
                              "and build the warehouse first."}
        return {"attempt": 0, "feedback": ""}

    def _plan(self, s: _State) -> _State:
        user = f"<question>{s['question']}</question>"
        if s.get("feedback"):
            user += (f"\n\nYour previous SQL was rejected:\n{s.get('sql', '')}\n"
                     f"Problem: {s['feedback']}\nReturn a corrected JSON object.")
        try:
            plan = parse_plan(self._llm(self._system or "", user, 3000, "medium", PLAN_SCHEMA))
        except (ValueError, json.JSONDecodeError) as exc:
            attempt = s.get("attempt", 0) + 1
            if attempt >= MAX_ATTEMPTS:
                return {"status": "error", "attempt": attempt,
                        "reason": f"The model did not return a usable plan ({exc})."}
            return {"attempt": attempt, "feedback": f"Reply was not valid JSON: {exc}",
                    "sql": s.get("sql", "")}
        if plan["decision"] == "refuse":
            return {"status": "refused", "reason": plan.get("reason") or "Not answerable.",
                    "sql": ""}
        return {"sql": plan.get("sql", ""), "plan_reason": plan.get("reason", ""),
                "attempt": s.get("attempt", 0) + 1, "feedback": ""}

    def _validate(self, s: _State) -> _State:
        res = validate_sql(s.get("sql", ""), max_rows=self.max_rows)
        if res.ok:
            return {"sql": res.sql or "", "guard_code": ""}
        if s.get("attempt", 0) >= MAX_ATTEMPTS:
            return {"status": "blocked", "reason": res.reason or "blocked",
                    "guard_code": res.code or ""}
        return {"feedback": res.reason or "blocked", "guard_code": res.code or ""}

    def _execute(self, s: _State) -> _State:
        try:
            qr = run_select(self.db_path, s["sql"], self.max_rows, self.timeout_s)
        except QueryTimeout as exc:
            return {"status": "error", "reason": str(exc)}
        except QueryFailed as exc:
            if s.get("attempt", 0) >= MAX_ATTEMPTS:
                return {"status": "error", "reason": f"SQL failed: {str(exc)[:300]}"}
            return {"feedback": f"DuckDB error: {str(exc)[:300]}"}
        return {"columns": qr.columns, "rows": qr.rows, "truncated": qr.truncated,
                "feedback": ""}

    def _check_support(self, s: _State) -> _State:
        caveats = list(s.get("caveats", []))
        st = self._status
        if not s.get("rows"):
            return {"status": "no_data",
                    "reason": "The query ran but returned no rows, so the collected data does "
                              "not contain an answer (check the period/line in the question)."}
        if st and st.span_days < MIN_DAYS_FOR_PATTERNS:
            caveats.append(f"Only {st.span_days:.1f} days of data have been collected, so treat "
                           "patterns and rankings as anecdotal.")
        if s.get("truncated"):
            caveats.append(f"Result truncated to {self.max_rows} rows.")
        return {"caveats": caveats}

    def _answer(self, s: _State) -> _State:
        user = (f"<question>{s['question']}</question>\n\nSQL that was run:\n{s['sql']}\n\n"
                f"Result ({len(s['rows'])} rows"
                f"{', truncated' if s.get('truncated') else ''}):\n"
                f"{rows_to_text(s['columns'], s['rows'])}")
        text = self._llm(ANSWER_SYSTEM, user, 1500, "low").strip()
        warn = ungrounded_numbers(text, s["question"], s["columns"], s["rows"])
        return {"answer": text, "grounding_warnings": warn, "status": "answered"}

    # -- routing -----------------------------------------------------------------------
    @staticmethod
    def _done(s: _State) -> bool:
        return bool(s.get("status"))

    def _after_plan(self, s: _State) -> str:
        if self._done(s):
            return "end"
        return "plan" if s.get("feedback") else "validate"

    def _after_validate(self, s: _State) -> str:
        if self._done(s):
            return "end"
        return "plan" if s.get("feedback") else "execute"

    def _after_execute(self, s: _State) -> str:
        if self._done(s):
            return "end"
        return "plan" if s.get("feedback") else "check_support"

    def _after_support(self, s: _State) -> str:
        return "end" if self._done(s) else "answer"

    def _build(self):
        g = StateGraph(_State)
        g.add_node("preflight", self._preflight)
        g.add_node("plan", self._plan)
        g.add_node("validate", self._validate)
        g.add_node("execute", self._execute)
        g.add_node("check_support", self._check_support)
        g.add_node("answer", self._answer)
        g.add_edge(START, "preflight")
        g.add_conditional_edges("preflight", lambda s: "end" if self._done(s) else "plan",
                                {"plan": "plan", "end": END})
        g.add_conditional_edges("plan", self._after_plan,
                                {"plan": "plan", "validate": "validate", "end": END})
        g.add_conditional_edges("validate", self._after_validate,
                                {"plan": "plan", "execute": "execute", "end": END})
        g.add_conditional_edges("execute", self._after_execute,
                                {"plan": "plan", "check_support": "check_support", "end": END})
        g.add_conditional_edges("check_support", self._after_support,
                                {"answer": "answer", "end": END})
        g.add_edge("answer", END)
        return g.compile()

    # -- public ------------------------------------------------------------------------
    def ask(self, question: str) -> AgentResult:
        question = (question or "").strip()
        if self.provider is None:
            return AgentResult("unavailable", question, reason=NO_KEY_MESSAGE)
        if not question:
            return AgentResult("refused", question, reason="Please ask a question.")
        if len(question) > 1000:
            return AgentResult("refused", question, reason="Question is too long (max 1000 chars).")
        self._usage = {"calls": 0, "in": 0, "out": 0, "model_s": 0.0, "wait_s": 0.0}
        started = time.perf_counter()
        try:
            final: _State = self.graph.invoke({"question": question},
                                              config={"recursion_limit": 40})
        except LLMError as exc:  # the API failed: report it as such, never as an answer
            return AgentResult(
                status="api_error", question=question, reason=str(exc),
                llm_calls=self._usage["calls"], input_tokens=self._usage["in"],
                output_tokens=self._usage["out"], latency_s=time.perf_counter() - started,
                model_latency_s=self._usage["model_s"],
                rate_limit_wait_s=self._usage["wait_s"] + exc.waited_s,
                rate_limited=isinstance(exc, RateLimitExhausted),
                provider=self.provider.name, is_fake=self.provider.is_fake)
        elapsed = time.perf_counter() - started
        status = final.get("status", "error")
        model = getattr(self.provider, "model", DEFAULT_MODEL)
        return AgentResult(
            status=status,
            question=question,
            answer=final.get("answer", ""),
            sql=final.get("sql") or None,
            columns=final.get("columns", []),
            rows=final.get("rows", []),
            truncated=final.get("truncated", False),
            reason=final.get("reason", ""),
            caveats=final.get("caveats", []),
            grounding_warnings=final.get("grounding_warnings", []),
            llm_calls=self._usage["calls"],
            input_tokens=self._usage["in"],
            output_tokens=self._usage["out"],
            list_price_usd=(None if self.provider.is_fake
                            else estimate_cost_usd(model, self._usage["in"], self._usage["out"])),
            latency_s=elapsed,
            model_latency_s=self._usage["model_s"],
            rate_limit_wait_s=self._usage["wait_s"],
            guard_code=final.get("guard_code") or None,
            attempts=final.get("attempt", 0),
            provider=self.provider.name,
            is_fake=self.provider.is_fake,
        )
