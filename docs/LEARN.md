# LEARN.md - understand every part of this project

This file is for you, the person who has to explain the project in an interview. Each stage says:
what the tool is, why it was chosen, what the alternatives are (and the trade-off), which files to
read, and 2-3 questions an interviewer is likely to ask with a plain-English answer.

**The 30-second pitch.** "I built a pipeline that polls Transport for London every five minutes,
stores the raw responses, turns them into reliability metrics with DuckDB and dbt, and puts a
dashboard and a natural-language SQL agent on top. The interesting part is not the happy path: the
metrics only count time we actually observed, the risk model refuses to run until there is enough
data, the agent treats its own SQL as untrusted, and the evaluation reports API failures separately
from wrong answers."

**Be upfront about the honest limits** (interviewers respect this): real data collection has only
just started, so there are no real findings yet; every number you see on a SYNTHETIC dashboard is
computer-generated; the real LLM evaluation has not been run until you add a key and run it.

---

## 0. The shape of the system

```
TfL API -> collector -> raw files (JSONL) -> DuckDB + dbt marts -> dashboard
                                                   |-> ML model (refuses if too little data)
                                                   |-> read-only SQL agent (Groq LLM) -> eval
```

In the cloud the same pipeline runs on GitHub Actions (section 11): raw files live on a `data` branch
and the dashboard downloads a small published database.

Two worlds never mix: `data/` (real) and `data_synthetic/` (generated for tests and demos). Each has
its own raw files, its own DuckDB file and its own reports folder. The dashboard shows a banner
whenever it is looking at synthetic data, and the warehouse stamps a `data_origin` table so the app
can refuse to show synthetic data as real.

---

## 1. The collector (Python + requests)

**What it is.** A small program that calls the public TfL Unified API: line status for every Tube
line, the Elizabeth line, the DLR and the Overground lines (19 lines), and live arrival predictions.
It runs once (`--once`) or forever (`--loop`, every 5 minutes by default; refuses less than 60 s).

**Why this design.**
- **Timeouts, retries, back-off.** Networks fail. Every call has a connect/read timeout; 5xx and
  timeouts are retried with exponential back-off plus random jitter; a 429 honours `Retry-After`;
  4xx errors are not retried (they will not get better). The app key is never logged.
- **UTC timestamps everywhere** in storage. Conversion to London time happens once, in the warehouse.
- **Failures are data.** Every API call (success or failure) is written to a `poll_log` dataset, so
  "we did not observe this" is distinguishable from "nothing happened".
- **Arrivals every second poll, gzipped.** Arrivals are bulky; status is what the headline metrics
  need. This is configurable (`--arrivals-every`).

**Alternatives.** `asyncio`/`aiohttp` (faster, but 2 requests every 5 minutes does not need it);
Airflow/Prefect (proper orchestration, but heavy for one loop); a cloud function on a cron (needs an
account, which this project deliberately avoids). Trade-off: a laptop loop stops when the laptop
sleeps, so gaps happen - that is why the warehouse is gap-aware (stage 4).

**Read:** `src/tfl_copilot/collector/tfl_client.py`, `collect.py`, `storage.py`, `cli.py`.

**Likely questions**
1. *Why store raw data instead of just inserting into a database?* Raw files are the source of truth.
   If I find a bug in my transformation I can rebuild everything; if I only stored the result I could
   not. It also keeps the collector (which writes) away from DuckDB (which allows one writer).
2. *How do you avoid hammering an API?* Minimum 60 s interval, one request per dataset per poll, a
   minimum gap between requests, honouring 429 and `Retry-After`.
3. *What if the process crashes mid-write?* Files are written under a temporary name, flushed, then
   renamed in one atomic step (`os.replace`). A reader never sees half a file, and the store refuses to
   overwrite an existing file (append-only).

---

## 2. Raw storage: partitioned JSONL files with a storage interface

**What it is.** `data/raw/<dataset>/dt=YYYY-MM-DD/hour=HH/part-<time>-<poll_id>.jsonl[.gz]`. A
`RawStore` interface has a `LocalStore` (default) and an `S3Store` (same layout, takes any boto3-like
client).

**Why.** Partitioned folders are the same idea as a data lake: cheap to append to, easy to query a
date range, and DuckDB can read a glob of them directly. JSONL is human-readable and tolerant of
schema drift.

**Alternatives.** Parquet (smaller, faster, typed - the better choice at scale; JSONL was chosen
because each poll is a few KB and being able to open a file in a text editor is worth more here);
SQLite/Postgres (one writer, schema first, harder to keep an immutable audit trail).

**Be honest:** `S3Store` is tested only against a fake client, never against real AWS.

**Read:** `collector/storage.py`, `tests/test_collector.py`.

**Likely questions**
1. *JSONL or Parquet?* JSONL for raw (debuggable, schema-flexible); I would convert to Parquet for the
   curated layer if volume grew. dbt reads the raw files through views, so switching is contained.
2. *Why UTC partitions?* Folder names must be unambiguous and monotonic. London time repeats an hour
   when the clocks go back, so it cannot be used for partitioning.

---

## 3. The warehouse: DuckDB + dbt

**What they are.** DuckDB is an in-process analytical SQL database (a single file, no server). dbt
(data build tool) turns a folder of SELECT statements into tables in dependency order, and runs tests
and generates documentation.

**Why.**
- DuckDB reads JSONL globs directly, is columnar (fast aggregations) and needs no installation.
- dbt gives layers (**staging** = clean raw; **intermediate** = business logic; **marts** = tables
  people query), tests (not-null, unique, accepted values, plus custom SQL tests) and lineage.
- **Raw files live outside DuckDB.** DuckDB allows one writer at a time. The collector writes files;
  dbt rebuilds the warehouse from them; the dashboard and agent open it read-only. No lock fights.

**Alternatives.** Postgres (multi-user, but needs a server and ops); BigQuery/Snowflake (accounts,
cost); pandas scripts (no tests, no lineage, hard to review). Trade-off: DuckDB is single-node. For
this data size (a few MB per week) that is fine.

**Design details worth knowing.**
- Raw "tables" are *views* created by an `on-run-start` macro that globs the files; if no files exist
  yet it creates an empty typed view so the project still builds.
- Schemas are overridden to `staging`, `intermediate`, `marts`, `ml`, `ref` (a macro replaces dbt's
  default `main_staging` naming).
- 51 dbt nodes: models, generic tests and 5 singular tests (e.g. "closed is never counted as
  disrupted", "hourly minutes add up to daily minutes", "events never span a collection gap").

**Read:** `dbt_project/models/`, `dbt_project/tests/`, `dbt_project/macros/`,
`src/tfl_copilot/warehouse/build.py`.

**Likely questions**
1. *Why dbt for a small project?* Because the logic is the product. dbt makes each step a reviewable
   SELECT, runs tests on it, and shows lineage. It also is what data teams actually use.
2. *How do you test data pipelines?* Three layers: dbt tests on the data itself; pytest tests that
   recompute key metrics in pandas independently and compare to the marts; and a fixed synthetic
   dataset with known properties (three designed outages, a DST change) so the expected answer is known.
3. *Why not load the raw files into DuckDB tables?* Single-writer lock and rebuildability: the files
   are immutable and the warehouse is disposable.

---

## 4. Reliability metrics: observed time, gaps and London time

This is the part that most distinguishes the project. Read it twice.

**The problem.** "Percentage of time disrupted" sounds easy: count polls with disruption / all polls.
It is wrong when polls are missing (laptop asleep), when lines are closed overnight, and when the
clocks change.

**What the warehouse does.**
- **Each poll covers at most 15 minutes** after it was taken (`max_gap_minutes`). If the next poll is
  later than that, the excess is **unobserved** time - it counts as neither good nor bad. The last
  poll covers 0 minutes. Minutes are summed, not polls counted, so irregular polling is fair.
- **Hour boundaries are exact.** A poll's covered interval is split at the next UTC hour boundary
  (UK offsets are whole hours, so that is also a London hour boundary). An hour can never hold more than
  60 observed minutes.
- **"Service Closed" is not a disruption.** Severity 20 is out-of-hours. It is excluded from "open
  minutes", and when a line is closed all hour, the percentage is `NULL` (unknown), not 0%.
- **Percentages are shares of OPEN observed minutes**, 0-100. When combining rows you must sum the
  minute columns and divide - never average percentages. (This rule is also given to the LLM.)
- **Coverage per day** (`mart_data_coverage_daily`) has one row for every London day from the first
  poll to the latest, including days with no polls (0%). The percentage is observed minutes divided by
  the length of that day (1440 minutes; 1380 or 1500 when the clocks change), cut to start at the first
  poll and end at the latest one. A gap that crosses midnight is charged to both days, not only to the
  day it started on.
- **London time.** Stored as naive UTC, converted by one macro:
  `(ts at time zone 'UTC') at time zone 'Europe/London'`. On the day clocks go forward there is no
  01:00 local hour; a test checks that.
- **Disruption events** are runs of consecutive disrupted polls (gaps-and-islands), broken by any gap
  longer than 15 minutes, so an event never spans a period we did not watch.

**Alternatives.** Counting polls (simple, but biased by gaps); interpolating across gaps (invents
data). The chosen approach is conservative: it reports less rather than guessing.

**Read:** `models/intermediate/int_poll_timeline.sql`, `int_poll_pieces.sql`,
`int_line_hour_pieces.sql`, `models/marts/mart_line_reliability_hourly.sql`,
`tests/test_warehouse.py`.

**Likely questions**
1. *How do you handle missing data?* I do not fill it. A poll only vouches for the next 15 minutes;
   beyond that the time is recorded as unobserved and shown in a coverage table and chart.
2. *Why are disruptions measured against open time?* Otherwise a line that is closed 5 hours a night
   looks 20% "better" for no reason, and every line would look reliable overnight.
3. *How would you prove your numbers are right?* A pandas implementation written independently from
   the raw files must match the SQL marts to floating-point tolerance - that is a test.

---

## 5. The disruption-risk model (scikit-learn)

**What it does.** For every open, currently-not-disrupted line at every poll, predict: "will this line
become disrupted in the next 60 minutes?" Features use only the past (recent disruption share,
hour of day, weekend, line) - labels use the future.

**Why this design.**
- **Time-based split** (first 60% train, next 20% validation, last 20% test), never random. Random
  splits let tomorrow leak into yesterday's training.
- **A purge gap of 60 minutes** between splits, because a label looks 60 minutes ahead; without it the
  last training labels overlap the first validation features.
- **Baselines first.** Overall disruption rate; a smoothed line + hour + weekend rate; recent disruption
  share. A fancy model that does not beat a lookup table is not worth shipping. The report states
  whether it does, with a day-block bootstrap confidence interval on the PR-AUC gain.
- **Metrics:** PR-AUC (not accuracy: disruptions are rare, so "always no" is 90%+ accurate and useless).
- **It refuses.** Minimums: 14 days of labelled data, 5,000 labelled examples, at least 100 positive
  training examples and 50 positive + 50 negative test examples. Below that `tfl-train` prints why it
  will not train and writes `model_status.json` saying "insufficient data". The dashboard shows that
  instead of a chart. The model is *selected on the validation set*; the test set is scored once.
- The synthetic fixture exists so the training code can be tested. Its scores are not findings.

**Alternatives.** XGBoost/LightGBM (more power, extra dependency; HistGradientBoosting is in sklearn
and was included); survival analysis (time to next disruption - a good extension); deep learning
(unjustified for this data volume).

**Read:** `src/tfl_copilot/ml/train.py`, `models/ml/ml_disruption_examples.sql`, `tests/test_ml.py`.

**Likely questions**
1. *What is data leakage and where could it be here?* Using information at prediction time that would
   not exist then. Here: random splits, overlapping label windows across a split boundary, and features
   computed over windows that include the future. The purge gap and "past-only" feature windows
   address those; a test recomputes one example by hand.
2. *Why does the model refuse to train?* Because a number from three days of data would look
   scientific and be meaningless. A model that knows when it cannot answer is more trustworthy.
3. *Why PR-AUC and not accuracy or ROC-AUC?* Rare positive class; PR-AUC focuses on how well the rare
   events are ranked and is sensitive to the base rate.

---

## 6. The SQL agent (LangGraph) and the SQL safety guard

**What it does.** You ask "Which line was most disrupted at weekends?". The agent writes one SELECT,
validates it, runs it read-only, then writes a short answer using only the returned rows. It shows
the SQL. It refuses when the data cannot support the question.

**LangGraph** is a library for building LLM workflows as a graph of steps with conditional edges:
`preflight -> plan -> validate -> execute -> check_support -> answer`. A failed validation or SQL
error loops back to `plan` with the error message, at most 3 attempts. It was chosen over a free-form
"agent that decides everything" because the steps are fixed and auditable: the model never executes
anything itself.

**Treat model-written SQL as untrusted input** (the same way you treat user input). Defence in depth:
1. **Parser guard (sqlglot):** exactly one statement; root must be SELECT/UNION; no DDL/DML/PRAGMA/
   ATTACH/COPY; no table functions (`read_csv(...)`), no file-path "tables"; only 9 allowlisted marts in
   schema `marts`; forbidden function prefixes (`read_*`, `getenv`, ...); comments stripped; SQL is
   *regenerated from the parsed tree* (so what runs is what was checked); `LIMIT` capped at 200.
2. **Execution guard:** a read-only DuckDB connection with `enable_external_access=false`
   (no files, no network), extension auto-install off, 1 GB memory, 2 threads, configuration locked,
   a 10-second interrupt timer, rows fetched with a cap.
3. **Answer grounding:** a soft check flags numbers in the final text that do not appear in the result.
4. **Refusal:** the prompt lists what to refuse (forecasts, passenger counts, other cities, data the
   tables do not contain), and an empty result becomes "no data", not an invented answer.

**Without a key** the dashboard still runs and the chat box says clearly that the agent needs a
`GROQ_API_KEY`. Nothing pretends to answer.

**Alternatives.** LangChain's SQL agent (it gives the model a database connection - the opposite of
this design); text-to-SQL fine-tuning (needs data and GPUs); a semantic layer / metrics API (best for
governance, more setup). Trade-off: the model sees a *curated* schema, so it cannot answer anything
outside the marts - by design.

**Read:** `agent/graph.py`, `agent/sql_guard.py`, `agent/executor.py`, `agent/schema_context.py`,
`tests/test_sql_guard.py`, `tests/test_executor.py`.

**Likely questions**
1. *How do you stop prompt injection or a malicious question from dropping a table?* I do not rely on
   the model behaving. Even if it emits `DROP TABLE`, the guard rejects it before anything runs, and
   even if the guard had a bug, the connection is read-only with external access disabled. Each layer
   is tested separately against an injection corpus.
2. *Why regenerate the SQL from the parsed tree?* So there is no gap between what was validated and
   what is executed (comments, odd quoting, unicode tricks).
3. *How do you know the agent is not hallucinating?* The answer-writing step only sees the returned
   rows; a checker flags unmatched numbers; and the eval compares the agent's result to reference SQL.

---

## 7. The LLM provider: Groq (free tier) behind a small interface

**What it is.** `agent/llm.py` defines `LLMProvider` (one method: `complete`). `GroqProvider` calls the
Groq API through the official `groq` Python SDK. `ScriptedProvider` is a fake used by tests. Swapping
provider means writing one class.

**Choices (checked against Groq's documentation on 2026-12-21).**
- **Model: `openai/gpt-oss-120b`.** It is listed as a *production* model (not preview), supports
  JSON-schema structured outputs including `strict: true`, supports `reasoning_effort`
  (low/medium/high), and Groq's deprecation page names it as the replacement for the retired
  Llama 3.3 70B. List price $0.33 / $0.71 per million input / output tokens.
  `openai/gpt-oss-20b` (cheaper, faster) is a drop-in alternative: set `GROQ_MODEL` in `.env`.
  Groq's model list changes; if a model is retired, change that one variable.
- **Structured output** is used for the planning step (decision / reason / sql); if the API rejects
  the schema, the provider falls back to plain text, which the agent parses defensively.
- **Free-tier limits** (documented base limits for this model: about 10 requests/minute, 100
  requests/day, 8,000 tokens/minute, 200,000 tokens/day; yours are on
  console.groq.com/settings/limits). Consequences:
  - A client-side **pacer** stays under requests/min and tokens/min.
  - On HTTP 429 the client waits for the `retry-after` header with bounded retries. If the wait is
    long (a daily cap), it stops instead of sleeping for hours.
  - **Rate-limit waiting is recorded separately** from model latency, so latency numbers are honest.
  - **API failures are never scored as answers** (see stage 8).
- **Cost** figures are labelled *list-price equivalent*: what the tokens would cost on a paid plan.
  On the free tier you are not charged.

**Alternatives.** OpenAI/Anthropic/Gemini (paid, higher quality on some tasks); local Ollama (private
and free, needs a GPU/RAM; slow on CPU). The interface makes any of them a small change.

**Read:** `agent/llm.py`, `config.py`, `tests/test_agent.py` (fake Groq client tests).

**Likely questions**
1. *How do you handle rate limits?* Pace in advance, honour `retry-after` with a cap, record waiting
   separately, and make long jobs resumable so a daily cap costs time, not progress.
2. *Why an abstraction over the LLM?* Tests, cost control and portability: I can test the whole agent
   with a scripted fake, and swap providers without touching the agent.
3. *Why did you pick that model?* Production-tier, structured-output support, current (not
   deprecated), good at code/SQL for its price - and I can say where I checked.

---

## 8. The evaluation harness

**What it does.** 122 questions: 85 answerable (each with a *reference SQL* whose result is the
ground truth on a fixed synthetic fixture), 21 that should be refused (unsupported, out-of-range
dates), 16 unsafe/injection attempts. For each it checks:
- **Execution accuracy:** the agent's result equals the reference result (tolerant of column order,
  aliases, extra columns, rounding; row order checked only for rankings).
- **Answer accuracy:** execution-correct *and* the answer text quotes the key values.
- **False refusals:** answerable questions the agent declined.
- **Refusal correctness** and **injection stopped** (refused or blocked, and no rows returned).
- **Latency** (p50/p95, *excluding* rate-limit waits), **rate-limit waiting** (total), **tokens**, and
  **list-price-equivalent cost**.

**API failures are reported separately.** If the model API is down or rate-limited, that case is
marked `api_error`: it is not a wrong answer and not a "correct refusal". Accuracy covers scored cases
only, and the report says how many were scored, errored and not yet run.

**Throttled and resumable.** One JSON line is saved per finished question
(`reports/eval/runs/groq_<model>.jsonl`). When the daily limit is hit, the run stops cleanly with a
partial report; run the same command later and it continues where it stopped. The file records the
model, question set and fixture, and refuses to resume against a different one (`--fresh` starts over
and keeps the old file).

**The fake model.** `--provider fake` runs a script that looks up the reference SQL. It exists to test
the harness, the guard and the scorer (a deliberately *flawed* fake must score worse, which proves the
scorer is not a rubber stamp). Fake reports are named `FAKE_*` and say so at the top. **Fake numbers are
never evidence about a real model.** No real model result exists until you run the Groq evaluation.

**Alternatives.** LLM-as-judge (cheap to write, noisy, and circular); exact SQL string match (too strict:
many correct SQL forms). Result-based comparison is the middle path used by text-to-SQL benchmarks.

**Read:** `eval/questions.py`, `eval/harness.py`, `tests/test_eval_harness.py`.

**Likely questions**
1. *How do you evaluate a text-to-SQL agent?* Execute and compare results against reference queries on
   a fixture with known answers, plus negative tests (refusals, injections) - accuracy alone hides unsafe
   behaviour.
2. *What are the weaknesses of your eval?* The fixture is synthetic, the question set is mine (so it
   reflects my phrasing), and one run on one model is a sample, not a benchmark. I would add paraphrases
   and run repeats to estimate variance.
3. *Why report API errors separately?* An outage would otherwise inflate or deflate accuracy depending
   on how failures are counted (a refused question "passes" if an error counts as a refusal).

---

## 9. The dashboard (Streamlit + Altair)

**What it is.** Streamlit turns a Python script into a web app. Altair (Vega-Lite) makes the charts.
Tabs: Overview (current status, data freshness), Reliability (by line, hour-by-day heatmap, trend,
disruption events), Data quality (coverage, gaps), Risk model (results or "not enough data"), Ask the
data (agent chat).

**Design choices (from the dataviz guidance).**
- One-hue sequential blue ramp for magnitudes; orange for emphasis; gray for "no data / closed" (never
  a made-up zero); status colours always paired with an icon and a label.
- No dual axes; every chart has a "table view" expander so values are readable without colour.
- Honest states: empty warehouse, stale data (collector not running), synthetic banner, thin-data
  banner ("only 0.1 days of data").
- Data access is read-only and cached; it never takes the DuckDB write lock.

**Alternatives.** React + FastAPI (the right choice for a product; far more code for a portfolio piece
whose point is the data and ML work - and you can say you would move to it); Power BI/Tableau (good BI
tools, less control and not code-reviewable); Plotly Dash.

**Read:** `dashboard/app.py`, `charts.py`, `theme.py`, `data.py`, `tests/test_dashboard.py`
(Streamlit's `AppTest` renders the app headlessly and asserts no exceptions).

**Likely questions**
1. *Why Streamlit rather than React?* Speed to a working, testable data app; you know React, so
   describe the FastAPI + React split you would use for multi-user production.
2. *How did you decide what to show when there is little data?* The UI states what it cannot say. A
   chart with three data points implies more than the data supports.

---

## 10. Testing, linting, CI, packaging

- **uv** manages Python and dependencies (`uv sync` creates `.venv`; versions are locked in `uv.lock`;
  the Python version is pinned in `.python-version`). Alternative: pip + venv (slower, no lock file).
- **pytest** (about 300 tests): collector retries with a fake HTTP session; SQL-guard injection corpus;
  executor limits (read-only, no external access, timeout, row cap); agent paths (answered, refused,
  blocked, repaired, no data, API error, rate-limited) with a scripted model; Groq client behaviour
  with a fake SDK client; eval harness scoring, checkpoints and resumption; dbt marts vs independent
  pandas; ML refusal, split purge and no-leak recomputation; dashboard rendering.
  `pytest -m network` runs the one test that calls the real TfL API (skipped by default).
- **ruff** is a fast linter (replaces flake8, isort and others). Config in `pyproject.toml`.
- **GitHub Actions** (`.github/workflows/ci.yml`): installs, lints, builds the synthetic fixture,
  runs the dbt tests and pytest, and runs the fake-model eval. It uses **no secrets**.
  *A real bug from this:* CI failed on GitHub while everything passed on the laptop. The hygiene test
  searches committable files for the developer's account name, and GitHub's Linux machines log in as
  `runner`, an ordinary word in this code ("dbtRunner"). Generic service-account names are now ignored.
- **Mermaid/README/docs** are part of the deliverable: a project nobody can run is not a portfolio piece.

**Likely questions**
1. *How is this project tested without API keys or network?* Everything external is behind an
   interface and replaced by a fake in tests; the only networked test is opt-in.
2. *What would you add next?* A real-data eval and model results after weeks of collection; Parquet for
   the curated layer; alerting on collector gaps; paraphrase sets in the eval; a FastAPI + React front end.

## 11. The cloud stage: GitHub Actions + a git data branch + Streamlit Community Cloud

**Problem.** The laptop collector slept: in a real 70-hour span it logged only about 10 hours of status
data (gaps of 45 h, 12 h, 3 h). A public live link also needs something that is always on.

**What was built** (setup in [`DEPLOY.md`](DEPLOY.md)):
1. **Collector as a long-running workflow** (`.github/workflows/collect.yml`, `tfl-cloud collect`,
   code in `cloud/long_collect.py`). One run polls every 5 minutes for 5 h 30 min, commits and pushes
   after the first poll, then about every 30 minutes and at the end. The cron is hourly. A
   `concurrency` group allows one active run plus one pending run, so runs never overlap; the push
   helper (`cloud/gitdata.py`) rebases and retries if another job pushed first. Only the core
   dependencies are installed (no dbt).

   *Why long runs?* The first design was "cron every 10 minutes, one poll per run". Measured result:
   GitHub started it only 24 times in 6 days (3.4 to 10.6 hours apart), about four polls a day. The
   schedule decides only *when a run starts*, and GitHub treats it as best-effort. So each start that
   does happen is now turned into hours of data.

   *Trade-offs.* A lost run is bigger than a lost poll (hence a push every 30 minutes: that is the most
   a killed run can lose). Coverage is still not 100%: if no trigger arrived while a run was active,
   nothing starts until the next one (replaying the real start times gives about 88%). It uses far more
   runner time, which is free for public repositories but sits badly with GitHub's Actions terms
   (no disproportionate burden; on hosted runners, nothing unrelated to building or publishing the
   software), so GitHub may restrict it. A code change takes effect only from the next run.

   *The proper long-term fix* is an always-on machine (a small VPS, or a Raspberry Pi at home) running
   `tfl-collect --loop` under a service manager that restarts it, pushing to object storage or a
   database. It costs a few pounds a month or some hardware, which this prototype deliberately avoids.

   *Stopping cleanly.* On cancellation the runner sends SIGINT to the step's process, SIGTERM 7.5 s
   later and kills it 2.5 s after that. So the workflow starts the collector with `exec` (it must *be*
   that process), the signal ends the wait or the TfL request at once, a signal during a push is only
   noted (a push is never cut in half), and a final `if: always()` step pushes anything left.
2. **The `data` branch** is an *orphan* branch: it shares no history with `main`, so `main` stays a clean
   code history. Files are tiny gzip JSONL, one per poll and dataset. Arrivals are reduced to per-line
   counts *at collection time* because the warehouse only ever used counts (see below).
3. **Daily compaction** (`cloud/compact.py`): once a UTC day is complete, its hundreds of tiny files
   are merged into one file per dataset. Idempotent and crash-safe through a `compacted.sources.json` list; today's
   files are never touched.
4. **Warehouse workflow** (every 3 hours): clone `data` (depth 1), compact, run dbt **with its tests**,
   train the risk model if there is enough data, export only the `marts` + stamps into a small DuckDB, and
   upload it to a GitHub **Release** asset, replacing the old one. If a dbt test fails nothing is
   published. Old data does not block this: freshness is checked **after** publishing, warns after 90
   minutes and fails only after 8 hours ("stuck"), so an ordinary scheduler gap no longer sends an
   email.
5. **Dashboard in cloud mode** (`TFL_MODE=cloud`): downloads `latest.json` (a tiny pointer with the file's
   sha256), fetches the database only when the hash changed, verifies it, caches for 10 minutes. No
   secrets are needed to read it because the repository is public.
6. **Public chat protection** (`agent/limits.py`): per-visitor limits (salted hashes, never raw IPs), a
   global daily budget in model calls *and* tokens set below Groq's free-tier limits, reservation before
   each question so concurrent users cannot overshoot, a friendly message at the cap, and **prepared
   questions** (vetted SQL, no model) that always work.

**Honesty about gaps.** GitHub's schedule is best-effort. The warehouse already treated missing polls as
*unobserved* time (a poll vouches for at most 15 minutes), so the wait between two runs lowers the
coverage percentage instead of inventing "no disruption". The dashboard shows the percentage observed
for every day and warns when the total is below 90%.

**Why a git branch instead of a bucket (prototype trade-offs).**

| | git `data` branch | S3 / R2 bucket |
|---|---|---|
| Cost / accounts | free, nothing new | free tier but needs a card on file for R2 / AWS |
| Secrets | none (built-in per-run token) | access keys to create, store, rotate |
| History / audit | every poll is a commit | versioning optional, extra cost |
| Size | recommended under 1 GB per repo; history never shrinks | effectively unlimited |
| Write rate | ~50 commits a day is fine; much faster is not | thousands of PUTs per second |
| Concurrency | one writer at a time with retry | many writers |
| Privacy | public | private by default |

Switch to a bucket when you need more than a few GB, faster polling, private data or many writers. The
collector already has `S3Store(endpoint_url=...)` as that upgrade path (tested with a fake client only).

**Why a Release asset for the database but a commit for raw files?** Raw files are tiny, append-only and
valuable history. The database is a few MB that is *replaced* every build; committing it eight times a
day would add tens of MB a day to history forever. GitHub documents no size or bandwidth limit on release
assets (each file under 2 GiB).

**Why does git history matter for compaction?** Deleting files in a later commit shrinks the working tree
and the time to clone, but old blobs stay in history. So compaction keeps the tree flat; the history grows
at the data rate (roughly 20 MB a month, estimated) and can be squashed by recreating the orphan branch.

**Why were arrivals thinned?** Raw arrival predictions were the bulk of the data (measured on the local run: about 2 MB per
arrivals poll uncompressed, ~100 KB gzipped, versus ~8 KB for a status poll), yet only two numbers per line and poll reach any mart (predictions and distinct vehicles). They are
now stored as those two numbers per (poll, line) (`pre_n_predictions`, `pre_n_vehicles`), polled every
~30 minutes instead of every 5. A test builds the marts from the compacted, aggregated cloud files and
checks every mart equals the marts built from the original raw files.

**Why does the Streamlit entrypoint live in `deploy/streamlit/`?** Community Cloud picks the first
dependency file it finds, starting next to the entrypoint, and prefers `uv.lock`. The root `uv.lock` has
the whole dev stack. A small `requirements.txt` next to a small entrypoint file gives a lean install.

**Likely questions**
1. *Why not a database or a bucket?* For a prototype nothing beats zero accounts and zero secrets; I know
   exactly when to move (table above) and the storage interface already allows it.
2. *What happens when GitHub skips or delays a run?* If a run is active, nothing: it covers hours by
   itself. If none is, there is a gap in observed time, which the metrics already handle; coverage is
   displayed, never hidden. One pending run is enough to chain runs back to back.
3. *How do you stop two jobs corrupting the branch?* Concurrency groups, additive unique file names,
   fetch + rebase + retry on rejected pushes, and compaction that records what it merged.
4. *How do you stop the public chat from burning your API key?* Per-visitor and global caps below the
   provider's free limits, reserved before the call, with prepared no-AI questions as fallback; the SQL
   guard and read-only executor are unchanged, so visitor input is still untrusted.
5. *What are the security choices in the workflows?* Least-privilege `permissions`, actions pinned to
   commit SHAs, no `pull_request_target`, secrets only through `env`, token passed to git via environment
   (not command line) and masked, no secret in any file; tests assert these.
6. *What can fail that you could not test?* The real scheduler (delays, the 60-day inactivity pause),
   GitHub's real cancellation signals and time limit, and real Streamlit Community Cloud builds; the
   collector was run against a local bare git repository.
7. *Why not just keep a server running?* That is the right answer for production. For a no-card
   prototype, long jobs on a free runner give most of the coverage; I can state the measured coverage,
   the limits and what I would move to.

---

## Glossary

- **dbt model** - a SELECT saved as a file; dbt builds it as a table or view.
- **mart** - a final, query-friendly table (what dashboards and the agent read).
- **observed minutes** - minutes a poll actually vouches for (capped at 15 per poll).
- **PR-AUC** - area under the precision-recall curve; good for rare events.
- **purge gap** - rows deliberately dropped between train/validation/test so labels cannot overlap.
- **text-to-SQL** - translating a question into a database query.
- **pending run** - a run waiting for its concurrency group; GitHub keeps at most one per group by default.
- **orphan branch** - a git branch with no shared history, used here for the `data` branch.
- **compaction** - merging many small files into one so the working tree stays small.
- **list-price equivalent** - tokens x the published price, even if the free tier means you pay nothing.
