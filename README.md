# London Transport Reliability Copilot

**Live dashboard: _add your Streamlit link here after deploying (see [`docs/DEPLOY.md`](docs/DEPLOY.md))_**  
[![Collector](../../actions/workflows/collect.yml/badge.svg)](../../actions/workflows/collect.yml) [![Warehouse](../../actions/workflows/warehouse.yml/badge.svg)](../../actions/workflows/warehouse.yml)

A data pipeline, warehouse, risk model, dashboard and natural-language SQL agent for London's Tube,
Elizabeth line, DLR and Overground, built on the public TfL API.

> **Status (read this first).** The code is complete and tested, but **real data collection has only
> just started**: so far a handful of test polls, all taken overnight when every line was "Service
> Closed". There are **no real findings yet**, the risk model correctly **refuses to train** until it
> has enough data, and the **real LLM evaluation has not been run** (it needs your Groq key and, on the
> free tier, a few days of rate-limit-sized runs). Everything labelled SYNTHETIC is computer-generated
> to test and demo the pipeline; it is never evidence about London's transport.

## What it does

1. **Collector** polls TfL (line status for 19 lines, plus arrival predictions) and writes immutable,
   partitioned raw files. Retries, back-off, rate-limit respect, UTC timestamps. Runs on your laptop
   every 5 minutes, **or in the cloud for free**: long-running GitHub Actions jobs (about 5.5 hours
   each, one poll every 5 minutes) that store the raw files on a separate `data` branch of this
   repository.
2. **Warehouse** (DuckDB + dbt) turns raw files into reliability tables by line / hour / day and
   disruption events. Time is weighted by what was actually *observed*; collection gaps are shown as
   unobserved, not guessed; "Service Closed" is not a disruption; times are in London time.
3. **Risk model** (scikit-learn) predicts "will this line become disrupted in the next hour?" against
   simple baselines with a time-based split - and **refuses to run below a documented minimum of data**.
4. **Agent** (LangGraph + Groq LLM) answers questions in plain English by writing SQL, which is treated
   as untrusted: parsed, allowlisted, run read-only with no file/network access, row-limited, timed out.
5. **Evaluation** of the agent: 122 questions (answerable, should-refuse, injection attempts) against
   reference SQL on a fixed synthetic fixture. Throttled and resumable for free-tier rate limits.
6. **Dashboard** (Streamlit) with reliability charts, freshness and coverage, model status and chat.

```mermaid
flowchart LR
    TfL[("TfL Unified API")] -->|"status + arrivals, every 5 min"| COL["Collector<br/>retries, backoff, UTC"]
    COL -->|"atomic, append-only"| RAW[("Raw files<br/>data/raw/dataset/dt=/hour=/*.jsonl")]
    RAW -->|"views over file globs"| DBT["dbt + DuckDB<br/>staging, intermediate, marts"]
    DBT --> WH[("Warehouse<br/>data/warehouse/tfl_real.duckdb")]
    WH --> DASH["Streamlit dashboard"]
    WH --> ML["Risk model<br/>refuses below minimum data"]
    WH -->|"read-only, external access off"| AG["LangGraph agent<br/>plan, validate, execute, answer"]
    LLM["Groq LLM<br/>GROQ_API_KEY in .env"] <--> AG
    AG --> DASH
    ML --> DASH
    SYN[("SYNTHETIC fixture<br/>data_synthetic/, separate DB")] -.->|"tests, demo, eval ground truth"| DBT
    AG --> EVAL["Eval harness<br/>122 questions, resumable"]
    SYN -.-> EVAL
```

### Cloud deployment (free, no card): GitHub Actions + `data` branch + Streamlit Community Cloud

```mermaid
flowchart LR
    TfL[("TfL API")] -->|"every 5 min"| C["Actions: Collector<br/>tfl-cloud collect, ~5.5 h per run"]
    C -->|"commit about every 30 min"| D[("branch data<br/>raw/*.jsonl.gz")]
    D --> W["Actions: Warehouse, every 3 h<br/>compact, dbt + tests, risk model"]
    W -->|"daily compaction commit"| D
    W -->|"overwritten each build"| R[("Release data-latest<br/>dashboard.duckdb")]
    R -->|"anonymous HTTPS, 10 min cache"| S["Streamlit Community Cloud<br/>chat limits + prepared questions"]
    G["Groq key in Streamlit secrets"] <--> S
```

GitHub's scheduler is best-effort, so there are periods when no run is active: those appear as
**unobserved** in the warehouse and in the dashboard's coverage figures, never as "no disruption".
Running a collector like this on hosted runners is a prototype choice with limits (GitHub's terms, gaps);
the proper long-term fix is a small always-on server.
Step-by-step setup (GitHub settings, optional TfL key, Streamlit): **[`docs/DEPLOY.md`](docs/DEPLOY.md)**.

## Quick start (Windows, PowerShell)

Prerequisites: Git, [uv](https://docs.astral.sh/uv/) (`winget install --id=astral-sh.uv -e`), and
VS Code. `uv` downloads the right Python (3.12) into a project-local `.venv`; nothing is installed
system-wide.

```powershell
cd "C:\Users\<you>\Desktop\london-transport-copilot"
uv sync                                  # create .venv and install locked dependencies
code .                                   # open in VS Code (accept the recommended extensions)

# 1. See the whole product immediately with SYNTHETIC demo data (about 40 seconds the first time)
uv run tfl-synth --build
$env:TFL_DATA_SOURCE = "synthetic"
uv run streamlit run src/tfl_copilot/dashboard/app.py

# 2. Start collecting REAL data (new terminal; Ctrl+C stops it)
uv run python -m tfl_copilot.collector --loop -v        # one poll every 5 minutes
#   one single poll instead:  uv run python -m tfl_copilot.collector --once -v

# 3. After some data exists, build the real warehouse and open the real dashboard
uv run tfl-warehouse --source real build
Remove-Item Env:TFL_DATA_SOURCE
uv run streamlit run src/tfl_copilot/dashboard/app.py   # sidebar lets you switch source
```

The collector only collects while the computer is awake and the terminal is open. Gaps are recorded
and handled correctly, but more data means better results. `scripts\schedule_collector.ps1` is an
optional script that **you** can run to start it at logon (it registers a Windows Scheduled Task;
nothing is registered unless you run it).

### Add your Groq key (needed only for the Q&A agent and the real eval)

1. Create a free key at <https://console.groq.com/keys>.
2. Copy `.env.example` to `.env` (same folder) and paste it: `GROQ_API_KEY=gsk_...`. `.env` is git-ignored.
3. Check it works with one tiny request:
   ```powershell
   uv run python scripts/groq_smoke_test.py
   ```
4. Try the agent on the synthetic data, then in the dashboard's "Ask the data" tab:
   ```powershell
   uv run tfl-ask --source synthetic "Which line was most disrupted at weekends?"
   ```
5. Small live evaluation, then the full one (see "Evaluation" below):
   ```powershell
   uv run tfl-eval --provider groq --limit 5
   uv run tfl-eval --provider groq
   ```

Without a key everything else works; the chat box says the agent needs a `GROQ_API_KEY` and does not
pretend to answer.

## Commands

| Task | Command |
|---|---|
| Install | `uv sync` |
| One poll / continuous collection | `uv run python -m tfl_copilot.collector --once` / `--loop` |
| Build real warehouse (dbt build = models + tests) | `uv run tfl-warehouse --source real build` |
| Generate + build synthetic demo/fixture | `uv run tfl-synth --build` (`--force` to regenerate) |
| dbt docs (lineage site) | `uv run tfl-warehouse --source synthetic docs` |
| Train risk model | `uv run tfl-train --source real` (refuses until enough data) |
| Ask a question | `uv run tfl-ask "..."` (`--source synthetic` for the demo data) |
| Evaluate (harness check, FAKE model) | `uv run tfl-eval --provider fake` |
| Evaluate (real model: Groq) | `uv run tfl-eval --provider groq [--limit N] [--max-new N]` |
| Dashboard | `uv run streamlit run src/tfl_copilot/dashboard/app.py` |
| Tests / lint | `uv run pytest` / `uv run ruff check .` |
| Real-API test (opt-in) | `uv run pytest -m network` |

VS Code: `Terminal > Run Task...` lists every command above; `Run and Debug` has launch configs.

## Evaluation: how to read it

* `reports/eval/FAKE_latest.md` is produced by a **scripted fake model** that looks up the reference
  SQL. It only proves the harness, SQL guard and scorer work. **It says nothing about any real model.**
* A real run uses Groq's `openai/gpt-oss-120b` by default (change with `GROQ_MODEL`). On the free tier
  Groq documents about 10 requests/min, 100 requests/day and 200K tokens/day for this model (check
  your own limits at <https://console.groq.com/settings/limits>). One question takes about 2 requests,
  so the full 122-question set needs roughly **3 days of daily runs**. The command saves progress after
  every question, stops cleanly when a limit is hit, and resumes when you run it again. `--fresh` starts
  over; `--max-new 40` runs at most 40 new questions per invocation.
* Reports separate: scored accuracy, **API errors (not scored)**, questions not run yet, latency
  *excluding* rate-limit waiting, total waiting time, tokens, and a cost labelled **list-price
  equivalent** (the free tier is not billed).

## Project layout

```
src/tfl_copilot/
  collector/   TfL client, polling, raw storage (local files; optional S3 interface)
  cloud/       data-branch git helpers, daily compaction, publish + remote DB loader, `tfl-cloud` CLI
  warehouse/   dbt runner (dbtRunner), data-origin stamp
  agent/       sql_guard, executor, LangGraph graph, LLM provider (Groq), schema prompt
  ml/          train.py (baselines, time split, refusal)
  eval/        questions (122), harness (resumable), synthetic fixture generator
  dashboard/   Streamlit app, Altair charts, theme, data access
dbt_project/   staging / intermediate / marts / ml models, macros, tests, seeds
tests/         pytest suite     scripts/   helper scripts     docs/LEARN.md   learn each stage
.github/workflows/   ci.yml (tests), collect.yml (cloud collector), warehouse.yml (cloud build)
deploy/streamlit/    Streamlit Community Cloud entrypoint + lean requirements.txt   docs/DEPLOY.md  setup guide
```

**New to the project? Read [`docs/LEARN.md`](docs/LEARN.md)** - what each tool is, why it was chosen,
the alternatives, and likely interview questions.

## Tech stack

| Tool | Why it is here |
|---|---|
| Python 3.12 + `requests` | collector with explicit timeouts, retries and back-off |
| JSONL files (partitioned) | immutable, debuggable raw layer; storage interface allows S3 later |
| DuckDB | zero-setup analytical SQL, reads file globs, single file |
| dbt-core + dbt-duckdb | layered, tested, documented SQL transformations |
| pandas / scikit-learn | features, baselines, models, time-based evaluation |
| sqlglot | parse and validate model-written SQL instead of regex-matching strings |
| LangGraph | explicit, auditable agent workflow with repair loop |
| Groq API (`groq` SDK), `openai/gpt-oss-120b` | free-tier LLM with JSON-schema outputs; behind a small provider interface |
| Streamlit + Altair | fast, testable data app; declarative charts |
| pytest, ruff, uv | tests, lint, reproducible environments |
| GitHub Actions | CI with no secrets (fake model, synthetic data) **and** the free collector and warehouse jobs |
| git `data` branch + GitHub Release | prototype-grade storage with no card: raw files on an orphan branch, the small dashboard database as an overwritten release asset |
| Streamlit Community Cloud | free public hosting of the dashboard, with per-visitor and daily limits on the chat box |

## Limitations and honest notes

* **Little real data.** Collection just started and early polls were overnight. Patterns need weeks.
  The dashboard shows a thin-data banner and the agent adds caveats when under 7 days.
* **Laptop collection has gaps** whenever it sleeps. They are measured, shown and excluded - not hidden.
* **Hour attribution.** A poll's covered minutes are split exactly at hour boundaries, but the status
  held during those minutes is the status at poll time (a poll cannot see what happened between polls).
* **Synthetic data** is only for tests, demos and eval ground truth, kept in `data_synthetic/` with its
  own database. Its charts and model scores are not findings.
* **Real LLM results do not exist yet**: the Groq path is covered by tests with a fake SDK client but
  has not been run against Groq without a key. Free-tier limits and model names were taken from Groq's
  docs on 2026-12-21 and can change; the model is one environment variable.
* **Cloud coverage is partial.** From 21 to 30 December 2026 under 10% of the time was observed (the
  first cloud collector did one poll per scheduled run, and GitHub ran few of them). Long-running
  collector runs replace it; they are tested against a local bare git repository, and their real
  coverage has to be read from the dashboard after a few days. See `docs/DEPLOY.md`.
* **S3 storage** (the upgrade path when git stops being enough) is tested only with a fake client.
* **Light theme only** for the dashboard.
* **Not a commercial service**: TfL data is used under TfL's open data terms; check them before
  redistributing anything.

## Safety notes for model-written SQL

Single SELECT only; sqlglot parse with allowlisted marts; no table functions or file paths; no
dangerous functions; SQL regenerated from the parse tree; `LIMIT` capped; read-only connection;
DuckDB external access disabled; memory/thread limits; 10 s timeout. Each layer has its own tests.
