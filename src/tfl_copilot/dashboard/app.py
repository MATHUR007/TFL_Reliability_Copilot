"""Streamlit dashboard: ``uv run streamlit run src/tfl_copilot/dashboard/app.py``."""

from __future__ import annotations

import html
import json
import threading
import uuid
from datetime import UTC, date, datetime

import pandas as pd
import streamlit as st

from tfl_copilot.agent.graph import Agent, AgentResult
from tfl_copilot.agent.limits import limiter_from_settings, visitor_keys
from tfl_copilot.agent.llm import NO_KEY_MESSAGE, get_provider
from tfl_copilot.agent.prepared import PREPARED, run_prepared
from tfl_copilot.cloud import remote_db
from tfl_copilot.config import get_source
from tfl_copilot.dashboard import charts, data
from tfl_copilot.dashboard import theme as T

st.set_page_config(page_title="London Transport Reliability Copilot", page_icon="🚇",
                   layout="wide")
st.markdown(T.CSS, unsafe_allow_html=True)

CLOUD = remote_db.is_cloud_mode()  # opt-in: TFL_MODE=cloud (env var or Streamlit secret)

EXAMPLES = [
    "Which line was disrupted for the largest share of its open time?",
    "Is the Northern line more disrupted at weekends than on weekdays?",
    "How many disruption events were recorded in total?",
    "Which day had the lowest data coverage percentage?",
]


# ---------------------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------------------
def esc(x) -> str:
    return html.escape(str(x))


def tile(label: str, value: str, sub: str = "") -> str:
    return (f'<div class="tile"><div class="label">{esc(label)}</div>'
            f'<div class="value">{esc(value)}</div><div class="sub">{esc(sub)}</div></div>')


def banner(kind: str, icon: str, text: str) -> None:
    st.markdown(f'<div class="banner {kind}"><span>{icon}</span><span>{text}</span></div>',
                unsafe_allow_html=True)


def show(chart) -> None:
    st.altair_chart(chart, width="stretch", theme=None)


def table_view(df: pd.DataFrame, label: str = "Table view") -> None:
    with st.expander(label):
        st.dataframe(df, hide_index=True, width="stretch")


def card_open(title: str, hint: str = "") -> None:
    st.markdown(f'<div class="card"><h4>{esc(title)}</h4><div class="hint">{esc(hint)}</div>'
                "</div>", unsafe_allow_html=True)


def fmt_hours(minutes: float) -> str:
    return f"{minutes / 60:,.1f} h"


# ---------------------------------------------------------------------------------------
# data-source selection
# ---------------------------------------------------------------------------------------
@st.cache_resource(ttl=600, show_spinner="Fetching the latest published data...")
def cloud_state():
    """Cloud mode: HEAD the published file, download it only when it changed (ETag)."""
    return remote_db.make_remote().refresh()


def pick_source():
    if CLOUD:
        try:
            state = cloud_state()
        except remote_db.ConfigError as exc:
            st.error(f"The app is not configured for cloud mode: {exc}")
            st.stop()
        except remote_db.RemoteUnavailable as exc:
            st.warning(f"The data is not available right now. {exc} Please try again later.")
            st.stop()
        st.session_state["cloud_state"] = state
        return state.source
    real, synth = get_source("real"), get_source("synthetic")
    options = ["Real collected data", "Synthetic demo data"]
    import os

    forced = os.environ.get("TFL_DATA_SOURCE")
    if forced:
        default = 1 if forced.lower() == "synthetic" else 0
    else:
        default = 0 if real.db_path.exists() else 1
    with st.sidebar:
        st.markdown("### Data source")
        choice = st.radio("Show", options, index=default, label_visibility="collapsed")
        st.caption("Real = what the collector has gathered from the live TfL API. "
                   "Synthetic = computer-generated demo data, kept in a separate database.")
    return real if choice == options[0] else synth


src = pick_source()

st.markdown('<div class="hero"><h1>London Transport Reliability Copilot</h1>'
            "<p>Collects TfL line status, measures reliability, estimates disruption risk and "
            "answers questions about the data - and says so when the data can't support an "
            "answer.</p></div>", unsafe_allow_html=True)

if src.is_synthetic:
    banner("synthetic", "⚠️", "<b>SYNTHETIC DEMO DATA.</b> Computer-generated, not real TfL "
           "observations. Nothing on this page is a finding about London.")
elif CLOUD:
    banner("real", "ℹ️", "<b>Real data</b> from the TfL Unified API, polled every 5 minutes by "
           "long-running GitHub Actions jobs. GitHub starts them on a best-effort schedule, so "
           "there are times when no job is running: those periods are shown as "
           "<b>unobserved</b>, never guessed.")
else:
    banner("real", "ℹ️", "<b>Real data</b> collected from the TfL Unified API by this project's "
           "collector.")

# --- can we open the warehouse? ----------------------------------------------------------
if not src.db_path.exists():
    if src.is_synthetic:
        st.info("The synthetic demo warehouse has not been built yet.")
        if st.button("Generate synthetic demo data (about 40 seconds)"):
            from tfl_copilot.eval.synthetic import ensure_synthetic_warehouse

            with st.spinner("Generating synthetic data and running dbt..."):
                ensure_synthetic_warehouse()
            st.rerun()
        st.code("uv run tfl-synth --build", language="powershell")
    else:
        st.warning("No real warehouse yet. Collect some data, then build it:")
        st.code("uv run python -m tfl_copilot.collector --once\n"
                "uv run tfl-warehouse --source real build", language="powershell")
    st.stop()

origin = data.data_origin(src.db_path)
if origin is not None and origin != src.name:
    banner("warn", "⛔", f"This database says it holds <b>{esc(origin)}</b> data but the selected "
           f"source is <b>{esc(src.name)}</b>. Refusing to display it.")
    st.stop()

db = str(src.db_path)
try:
    cov = data.coverage_summary(db).iloc[0]
    bounds = data.date_bounds(db)
except data.WarehouseBusy:
    st.warning("The warehouse is being rebuilt by dbt right now. Reload in a few seconds.")
    st.stop()
if bounds is None or cov["n_polls"] == 0:
    st.warning("The warehouse exists but has no observations yet.")
    st.stop()

first_poll = pd.Timestamp(cov["first_poll_utc"])
last_poll = pd.Timestamp(cov["last_poll_utc"])
span_days = (last_poll - first_poll).total_seconds() / 86400
total_minutes = cov["covered_minutes"] + cov["unobserved_minutes"]
coverage_pct = 100 * cov["covered_minutes"] / total_minutes if total_minutes else 100.0

tabs = st.tabs(["Overview", "Reliability", "Data quality", "Risk model", "Ask the data"])

# =========================================================================================
# Overview
# =========================================================================================
with tabs[0]:
    status = data.current_status(db)
    n_dis = int(status["is_disrupted"].sum())
    n_closed = int((status["status_class"] == "closed").sum())
    n_open = len(status) - n_closed
    c = st.columns(5)
    c[0].markdown(tile("Lines disrupted now", str(n_dis), f"of {n_open} open lines"),
                  unsafe_allow_html=True)
    c[1].markdown(tile("Lines out of service hours", str(n_closed), "not counted as disruption"),
                  unsafe_allow_html=True)
    c[2].markdown(tile("Data collected", f"{span_days:.1f} days" if span_days >= 1
                       else f"{span_days * 24:.1f} hours",
                       f"{int(cov['n_polls']):,} status polls"), unsafe_allow_html=True)
    c[3].markdown(tile("Coverage of that period", f"{coverage_pct:.1f}%",
                       f"{cov['failed_status_calls']:.0f} failed API calls"),
                  unsafe_allow_html=True)
    now = datetime.now(UTC).replace(tzinfo=None)
    age_min = (now - last_poll.to_pydatetime()).total_seconds() / 60
    cloud = st.session_state.get("cloud_state") if CLOUD else None
    built_age_min = None
    if cloud is not None:
        built = pd.Timestamp(cloud.build_info["built_at_utc"])
        built = (built.tz_localize("UTC") if built.tzinfo is None
                 else built.tz_convert("UTC")).tz_localize(None)
        built_age_min = (now - built.to_pydatetime()).total_seconds() / 60
    if src.is_synthetic:
        fresh = ("fixed fixture", "not live")
    elif cloud is not None:
        fresh = (f"{last_poll:%d %b %H:%M} UTC", f"newest poll in the published data "
                 f"(built {built_age_min / 60:.1f} h ago)")
    elif age_min < 60:
        fresh = (f"{age_min:.0f} min ago", "last poll")
    elif age_min < 2880:
        fresh = (f"{age_min / 60:.1f} h ago", "last poll")
    else:
        fresh = (f"{age_min / 1440:.1f} days ago", "last poll")
    c[4].markdown(tile("Data freshness", fresh[0], fresh[1]), unsafe_allow_html=True)
    if cloud is not None:
        if cloud.error:
            banner("warn", "⚠️", esc(cloud.error))
        if built_age_min is not None and built_age_min > 9 * 60:
            banner("warn", "⚠️", f"The published data was built {built_age_min / 60:.0f} hours "
                   "ago (it is normally refreshed every 3 hours). The scheduled GitHub Actions "
                   "jobs may have failed or been paused. The figures below are accurate for "
                   "the period they cover but are not current.")
    elif not src.is_synthetic and age_min > 15:
        banner("warn", "⚠️", "The collector does not appear to be running (last poll "
               f"{fresh[0]}). Start it: <code>uv run python -m tfl_copilot.collector --loop</code>")
    if cloud is not None and age_min > 8 * 60:
        banner("warn", "⚠️", f"The newest poll in this data is {age_min / 60:.0f} hours old. "
               "The collector may be stopped; the current status below is out of date.")
    if not src.is_synthetic and coverage_pct < 90:
        banner("warn", "ⓘ", f"Only <b>{coverage_pct:.0f}%</b> of the time between the first and "
               "the latest poll was observed. Reliability percentages describe the observed "
               "time only (see Data quality).")
    if span_days < 7:
        banner("synthetic" if src.is_synthetic else "warn", "ⓘ",
               f"Only {span_days:.1f} days ({span_days * 24:.1f} hours) of data so far. "
               "Reliability figures and patterns are "
               "anecdotal until a few weeks have been collected.")

    st.markdown("#### Current status, as of the latest poll")
    st.caption("Status as observed at "
               f"{last_poll:%d %b %Y %H:%M} UTC. Every status shows an icon and a label.")
    cards = ['<div class="grid">']
    order = {"disrupted": 0, "planned_closure": 1, "good": 2, "info": 2, "closed": 3}
    for _, r in status.sort_values(["status_class", "line_name"],
                                   key=lambda s: s.map(order) if s.name == "status_class"
                                   else s).iterrows():
        color, icon, label = T.STATUS.get(r["status_class"], (T.INK_2, "?", r["status_class"]))
        reason = (f'<div class="reason">{esc(str(r["reason"]).strip()[:140])}</div>'
                  if r["reason"] and r["status_class"] == "disrupted" else "")
        cards.append(f'<div class="line" style="border-left-color:{color}">'
                     f'<div class="name">{icon} {esc(r["line_name"])}</div>'
                     f'<div class="st">{esc(r["status_severity_description"])} '
                     f'· {esc(label)}</div>{reason}</div>')
    cards.append("</div>")
    st.markdown("".join(cards), unsafe_allow_html=True)
    table_view(status.drop(columns=["reason"]))

# =========================================================================================
# Reliability
# =========================================================================================
with tabs[1]:
    d_min, d_max = bounds
    f1, f2, f3 = st.columns([2, 1.3, 1.6])
    if d_min < d_max:
        start, end = f1.slider("Dates (London)", min_value=d_min, max_value=d_max,
                               value=(d_min, d_max), format="DD MMM YYYY")
    else:
        start = end = d_min
        f1.markdown(f"**Date (London):** {d_min:%d %b %Y} (only one day of data)")
    daytype = f2.radio("Days", ["All days", "Weekdays", "Weekends"], horizontal=True)
    by_line = data.reliability_by_line(db, start, end, daytype)
    if by_line["open_minutes"].fillna(0).sum() == 0:
        st.info("No open-service minutes have been observed in this slice yet (lines were "
                "closed or the slice is empty). Disruption can't be measured for hours when a "
                "line is closed, so there is nothing to chart - this is not 'zero disruption'.")
    else:
        line_names = by_line.sort_values("pct_disrupted", ascending=False)["line_name"].tolist()
        line_choice = f3.selectbox("Line for detail charts", sorted(by_line["line_name"]),
                                   index=0)
        st.markdown("##### Which lines spend the most of their open time disrupted?")
        st.caption("Share of observed OPEN minutes in a disrupted state. Out-of-hours "
                   "('Service Closed') time is excluded; collection gaps are not counted as "
                   "good or bad.")
        show(charts.bars_by_line(by_line))
        table_view(by_line)

        st.markdown("##### When during the day? (London time)")
        st.caption("Darker = more of the open time disrupted. Gray cells = closed or never "
                   "observed open - not zero disruption.")
        hm = data.reliability_heatmap(db, start, end, daytype)
        show(charts.heatmap(hm, line_names))
        table_view(hm)

        st.markdown(f"##### {line_choice}: day by day, against the whole network")
        line_id = by_line.loc[by_line["line_name"] == line_choice, "line_id"].iloc[0]
        tr = data.daily_trend(db, line_id, start, end, daytype)
        if len(tr) >= 2:
            show(charts.trend(tr, line_choice))
        else:
            st.info("A trend needs at least two days of data.")
        table_view(tr)

        st.markdown("##### Disruption events")
        ev = data.events(db, start, end)
        if ev.empty:
            st.info("No disruption events observed in this slice.")
        else:
            st.caption("Each bar is one run of consecutive disrupted polls. Duration counts "
                       "observed minutes only, so events spanning a collection gap are cut "
                       "short rather than guessed.")
            show(charts.events_timeline(ev))
            table_view(ev)

        st.markdown(f"##### {line_choice}: vehicles with live predictions, by hour")
        sv = data.service_by_hour(db, line_id, start, end)
        if sv.empty:
            st.info("No arrival predictions observed while this line was open yet.")
        else:
            st.caption("A proxy for how many trains are running, from the arrivals API while "
                       "the line was open. Not a timetable comparison.")
            show(charts.service_line(sv))
            table_view(sv)

# =========================================================================================
# Data quality
# =========================================================================================
with tabs[2]:
    cd = data.coverage_daily(db)
    gp = data.gaps(db)
    c = st.columns(4)
    c[0].markdown(tile("Overall coverage", f"{coverage_pct:.1f}%",
                       "of the time from first to latest poll"), unsafe_allow_html=True)
    c[1].markdown(tile("Collection gaps", str(len(gp)),
                       f"longest {gp['gap_minutes'].max():.0f} min" if len(gp) else "none"),
                  unsafe_allow_html=True)
    c[2].markdown(tile("Unobserved time", fmt_hours(float(cov["unobserved_minutes"])),
                       "not counted as good or bad"), unsafe_allow_html=True)
    c[3].markdown(tile("Failed API calls", f"{int(cov['failed_status_calls'])}",
                       "recorded by the collector"), unsafe_allow_html=True)
    st.markdown("##### Coverage by day")
    st.caption("A poll 'speaks for' at most 15 minutes. If the next poll is later than that, "
               "the rest is a gap and is excluded from every reliability percentage. Each bar is "
               "the share of that London day that was observed; gray is the part nobody watched. "
               "The first day counts from the first poll and the newest day up to the latest "
               "poll.")
    if len(cd) >= 1:
        show(charts.coverage_bars(cd))
    table_view(cd)
    st.markdown("##### Gaps")
    if gp.empty:
        st.info("No gaps longer than the limit have been recorded.")
    else:
        st.dataframe(gp, hide_index=True, width="stretch")

# =========================================================================================
# Risk model
# =========================================================================================
with tabs[3]:
    st.markdown("##### Will a currently-fine line become disrupted in the next 60 minutes?")
    st.caption("Scikit-learn models compared with simple baselines on a held-out final period "
               "(time-based split, with a purge so labels cannot leak across the boundary).")

    @st.cache_data(ttl=300, show_spinner="Evaluating model...")
    def model_doc(source_name: str, db_mtime: float) -> dict:
        from tfl_copilot.ml import train as mltrain  # scikit-learn: not installed in the cloud app

        return mltrain.train_and_report(get_source(source_name), write=False)

    if CLOUD:  # the warehouse job trained the model; the published file carries its report
        report = src.reports_dir / "model_status.json"
        if not report.exists():
            st.warning("The published data has no model report.")
            st.stop()
        doc = json.loads(report.read_text(encoding="utf-8"))
    else:
        doc = model_doc(src.name, src.db_path.stat().st_mtime)
    if doc["status"] == "insufficient_data":
        banner("synthetic" if src.is_synthetic else "warn", "⏳",
               "<b>Not enough data to train a meaningful model yet.</b> Reporting a score now "
               "would be meaningless, so none is shown.")
        obs, mn = doc["observed"], doc["minimum"]
        need = [("Days of labelled data", obs["span_days"], mn["days"]),
                ("Labelled examples", obs["labelled_examples"], mn["labelled_examples"])]
        for label, have, want in need:
            st.markdown(f"**{label}:** {have:,.1f} of {want:,} needed")
            st.progress(min(1.0, have / want))
        st.markdown("**Why it stopped:**")
        for r in doc["reasons"]:
            st.markdown(f"- {r}")
        if CLOUD:
            st.caption("The collector runs in the cloud; the model is re-checked on every "
                       "warehouse build and starts training automatically once the minimums "
                       "above are met.")
        else:
            st.caption("Keep the collector running (about 5 minutes per poll). "
                       "Then run `uv run tfl-train --source real`.")
    else:
        m = doc["test_metrics"]
        ch = doc["chosen_model"]
        sp = doc["split"]
        c = st.columns(4)
        c[0].markdown(tile("Chosen model", ch.replace("_", " "), "picked on validation data"),
                      unsafe_allow_html=True)
        c[1].markdown(tile("Test PR-AUC", f"{m[ch]['pr_auc']:.3f}",
                           f"base rate {doc['test_positive_rate']:.3f}"), unsafe_allow_html=True)
        c[2].markdown(tile("Test ROC-AUC", f"{m[ch]['roc_auc']:.3f}", "0.5 = no skill"),
                      unsafe_allow_html=True)
        lo, hi = doc["chosen_vs_line_hour_baseline_pr_auc_diff_ci95"]
        c[3].markdown(tile("Beats the line+hour baseline?",
                           "Yes" if doc["beats_baseline"] else "Not shown",
                           f"95% interval of PR-AUC gain: {lo:+.3f} to {hi:+.3f}"),
                      unsafe_allow_html=True)
        show(charts.model_bars(m, ch))
        st.caption(f"Train until {sp['train_end'][:16]} · validation until {sp['val_end'][:16]} "
                   f"· test from {sp['test_start'][:16]} (UTC) · {sp['n_test']:,} test examples. "
                   f"{doc['note']}")
        table_view(pd.DataFrame(m).T.reset_index().rename(columns={"index": "model"}))

# =========================================================================================
# Ask the data
# =========================================================================================
with tabs[4]:
    st.markdown("##### Ask a question about the collected data")
    st.caption("The agent writes ONE read-only SQL query against the reliability tables, a "
               "parser-based guard validates it, then it runs in a locked-down read-only "
               "DuckDB connection. You always see the SQL. It refuses when the data cannot "
               "support an answer.")

    @st.cache_resource
    def get_provider_cached():
        """One provider (and so one rate pacer) shared by every visitor."""
        return get_provider()

    @st.cache_resource
    def get_limiter():
        """Process-wide public-chat limiter (see agent/limits.py). Cloud mode only."""
        return limiter_from_settings(remote_db.read_setting)

    @st.cache_resource
    def get_ask_lock() -> threading.Lock:
        return threading.Lock()  # one model question at a time: keeps within the free-tier pace

    provider = get_provider_cached()
    if "visitor_id" not in st.session_state:
        st.session_state.visitor_id = uuid.uuid4().hex
    agent_key = f"agent::{db}"
    if agent_key not in st.session_state:  # per visitor: Agent keeps per-question state
        st.session_state[agent_key] = Agent(provider, db)
    agent: Agent = st.session_state[agent_key]
    if CLOUD:
        st.caption("Public demo: the AI box uses a shared free-tier key, so it is rate limited "
                   "per visitor and per day. The prepared questions below always work and use no "
                   "AI.")
    if provider is None:
        banner("warn", "🔑", esc(NO_KEY_MESSAGE))
        st.markdown("Example questions it will answer once a key is configured:")
        for q in EXAMPLES:
            st.markdown(f"- {q}")

    if "chat" not in st.session_state:
        st.session_state.chat = []

    def render_result(res: AgentResult) -> None:
        if res.status == "answered":
            st.markdown(res.answer)
            for w in res.grounding_warnings:
                st.warning(f"Could not match the number '{w}' in the answer to the query result.")
        elif res.status == "refused":
            st.info(f"**Can't answer from this data.** {res.reason}")
        elif res.status == "blocked":
            st.error(f"**The generated SQL was blocked by the safety guard** "
                     f"({res.guard_code}). {res.reason}")
        elif res.status == "no_data":
            st.info(f"**No data.** {res.reason}")
        elif res.status == "unavailable":
            st.warning(res.reason)
        elif res.status == "api_error":
            st.warning(f"**The model service had a problem, so there is no answer.** "
                       f"{res.reason} (This is not a statement about your data. "
                       "Wait a little and ask again.)")
        else:
            st.error(f"**Something went wrong.** {res.reason}")
        for cv in res.caveats:
            st.caption(f"⚠ {cv}")
        if res.sql:
            with st.expander("SQL that ran" if res.status == "answered"
                             else "SQL (not executed unless answered)"):
                st.code(res.sql, language="sql")
        if res.rows:
            with st.expander(f"Result rows ({len(res.rows)})"):
                st.dataframe(pd.DataFrame(res.rows, columns=res.columns), hide_index=True)
        if res.llm_calls:
            wait = (f" (+{res.rate_limit_wait_s:.0f}s waiting for rate limits)"
                    if res.rate_limit_wait_s >= 1 else "")
            st.caption(f"{res.model_latency_s:.1f}s model time{wait} · {res.llm_calls} model "
                       f"calls · {res.input_tokens + res.output_tokens:,} tokens")

    for m_ in st.session_state.chat:
        with st.chat_message(m_["role"]):
            if m_["role"] == "user":
                st.markdown(m_["content"])
            else:
                render_result(m_["result"])

    st.markdown("**Prepared questions** (a fixed, reviewed SQL query each - no AI, no limits)")
    pcols = st.columns(3)
    clicked = None
    for i, item in enumerate(PREPARED):
        if pcols[i % 3].button(item.question, key=f"prep_{item.id}", width="stretch"):
            clicked = item
    if clicked is not None:
        st.session_state.chat.append({"role": "user", "content": clicked.question})
        res = run_prepared(db, clicked)
        st.session_state.chat.append({"role": "assistant", "result": res})
        st.rerun()

    prompt = st.chat_input("Ask about reliability, disruptions or data coverage...",
                           disabled=provider is None, max_chars=500)
    if prompt:
        st.session_state.chat.append({"role": "user", "content": prompt})
        with st.chat_message("user"):
            st.markdown(prompt)
        with st.chat_message("assistant"):
            decision = None
            if CLOUD:
                try:
                    headers = dict(st.context.headers)
                except Exception:
                    headers = {}
                keys = visitor_keys(headers, st.session_state.visitor_id,
                                    remote_db.read_setting("CHAT_SALT") or "tfl-salt")
                decision = get_limiter().reserve(keys)
            if decision is not None and not decision.allowed:
                result = AgentResult("unavailable", prompt, reason=decision.message)
            else:
                try:
                    with st.spinner("Writing and checking the SQL..."), get_ask_lock():
                        result = agent.ask(prompt)
                except Exception:
                    if decision is not None:
                        get_limiter().release(decision.ticket)
                    raise
                if decision is not None:
                    get_limiter().commit(decision.ticket, result.llm_calls,
                                         result.input_tokens + result.output_tokens)
            render_result(result)
        st.session_state.chat.append({"role": "assistant", "result": result})

st.markdown("---")
where = "published warehouse" if CLOUD else f"warehouse `{src.db_path.name}`"
st.caption(f"Data: {src.label} · {where} · dbt marts in DuckDB · dates are London time · "
           f"{date.today():%d %b %Y}")
