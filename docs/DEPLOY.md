# DEPLOY.md - run it in the cloud for free (no card, no extra accounts)

Goal: the collector keeps running 24/7 without your laptop, and anyone can open a live dashboard
link (for LinkedIn). You need three things you already have: a **GitHub** account, a **Streamlit
Community Cloud** account and (optional, free) a **Groq** key for the chat box. **No Cloudflare,
no AWS, no payment details.**

Free-tier facts below were read from the official docs on **2026-12-24** (sources in section 10).
Limits change; re-check them before relying on this long term.

## 0. What runs where

```mermaid
flowchart LR
    TfL[("TfL API")] -->|"every 5 min"| C["GitHub Actions: Collector<br/>(tfl-cloud collect, ~5.5 h per run)"]
    C -->|"git push about every 30 min"| D[("branch 'data'<br/>raw/*.jsonl.gz")]
    D --> W["GitHub Actions: Warehouse (every 3 h)<br/>compact, dbt + tests, risk model"]
    W -->|"git push, once a day"| D
    W -->|"upload, overwritten each build"| R[("Release 'data-latest'<br/>dashboard.duckdb + latest.json")]
    R -->|"anonymous HTTPS, cached 10 min"| S["Streamlit Community Cloud<br/>deploy/streamlit/streamlit_app.py"]
    G["Groq (free key in Streamlit secrets)"] <--> S
```

* **branch `data`**: raw polls, gzip-compressed. It shares no history with `main`, so `main` stays a
  clean code history for recruiters. The collector workflow creates it on its first run.
* **release `data-latest`**: the small dashboard database (a few MB), replaced on every build. It is
  a release asset rather than a commit so it does not add to the git history (reason in section 7).
* **Streamlit app**: reads that file over plain HTTPS. The repo is public, so **no storage secrets**.

Design choices you can explain in an interview: [`LEARN.md`](LEARN.md), section 11.

**Order of steps:** 1 push -> 2 workflow permission -> 3 (optional) TfL key -> 4 run Collector ->
5 import your old data -> 6 run Warehouse -> 7 deploy Streamlit -> 8 put the link in README/LinkedIn.

---

## 1. Commit and push the new changes

The repository already exists on GitHub and `main` is pushed. Anything still local (check with
`git status`) must be pushed, because scheduled workflows only run from the **default branch**:

```powershell
git status                      # review the list: no .env, no data/, no *.duckdb should appear
git add -A
git commit -m "Cloud deployment: data branch, workflows, cloud dashboard mode"
git push origin main
```

`.gitignore` already excludes `.env`, `data/`, `data_synthetic/`, `*.duckdb`, `.streamlit/secrets.toml`,
`cloud_work/` and `data_branch/`.

## 2. Allow the workflows to push (one setting)

The workflow files already ask for `contents: write` (so they can push the `data` branch and upload
the release file). Some accounts also apply a read-only default, so set it explicitly:

1. GitHub repo page, **Settings** (top tab).
2. Left sidebar: **Actions**, then **General**.
3. Scroll to **Workflow permissions**, choose **Read and write permissions**, click **Save**.
   (GitHub docs: "Managing GitHub Actions settings for a repository".)
4. On the same page check that Actions are allowed ("Allow all actions and reusable workflows").

If a run later fails with `403` / "Permission to ... denied to github-actions[bot]", this is the cause.

## 3. TfL API key: optional (start without it)

The collector works without a key (your local run did for days). The workflows pass
`secrets.TFL_APP_KEY` if it exists and send **no key** if it does not, so you can skip this until you
see a reason. You already have a key, so here is exactly where it goes.

**Where to save it: a repository secret.** Not an "environment" secret, not a variable.

1. Repo page > **Settings** > in the left sidebar under "Security": **Secrets and variables** >
   **Actions**.
2. You see two tabs: **Secrets** and **Variables**. Stay on **Secrets**.
3. Under **Repository secrets** click **New repository secret**. (Do **not** use "New environment
   secret": the workflows do not declare an `environment:`, so an environment secret would never be
   read. Do **not** use the Variables tab: variables are stored and shown in plain text.)
4. **Name:** `TFL_APP_KEY` (exactly, capitals). **Secret:** paste the key (the value, not a link).
   Click **Add secret**. GitHub never shows it again and hides it in logs.
5. Nothing else to change: the next Collector run uses it. The key is never written to files, the data
   branch or the logs (the client strips it from logged URLs and errors).

**How to tell if you need one:** the poll log records the HTTP status of every call. On the Actions run
page TfL failures show as a yellow **warning annotation** ("TfL API error ..."). Count them by status
(after step 5 has created `data_branch/`):

```powershell
uv run python -c "import duckdb; print(duckdb.sql(\"select http_status, ok, count(*) n from read_json('data_branch/raw/poll_log/**/*.jsonl*', format='newline_delimited') group by 1,2 order by 3 desc\"))"
```

Many `429` (too many requests) or `403` rows mean you need a key. Your local run so far: 189 of 189
polls returned `200`. Register for a key at <https://api-portal.tfl.gov.uk/> if you do not have one.

## 4. First run of the collector

1. Repo page, **Actions** tab. If GitHub shows "Workflows aren't being run on this repository", click
   **I understand my workflows, go ahead and enable them**.
2. Left list: **Collector**. Click **Run workflow** (right side), keep branch `main`, click the green
   **Run workflow** button. Refresh after a few seconds.
3. Open the run. It **stays yellow (running) for about 5.5 hours**; that is normal. The step **Check
   out the data branch** says `created` on the very first run (it creates the `data` branch itself, as
   an orphan branch with a README). The long step logs one line per poll, every 5 minutes.
4. Check after a minute: repo page, branch dropdown (left, says `main`), choose **data**. The first
   poll is pushed at once, then about every 30 minutes. Open `raw/line_status/...`: one `.jsonl.gz`
   file per poll. You can close the browser and shut your laptop: it runs on GitHub.
5. Done: the cron asks GitHub to start it **hourly**, and only one run is active at a time (see "How
   the long runs work" below). GitHub often starts scheduled runs hours late.

### How the long runs work

* One run polls every 5 minutes for 330 minutes (a hosted job may run at most 360). To change it for
  a manual run, type another number in **Run workflow > duration_minutes** (at most 340).
* It commits and pushes after the first poll, then about every 30 minutes, and at the end, so a run
  that is killed loses at most about 30 minutes of data.
* `concurrency: {group: collector, cancel-in-progress: false}`: a trigger that arrives while a run is
  active waits, and starts when that run ends. GitHub keeps **only one pending run per group**: a
  newer trigger cancels the older pending one. A run listed as **cancelled** that never started is
  therefore normal.
* **Cancel workflow** on a running Collector is safe: the collector gets the stop signal, pushes, and a
  final `if: always()` step pushes anything still left.
* A change to the workflow takes effect from the next run. A run already going keeps the old code.

**Gaps will not disappear.** A run covers 5.5 hours and then needs another start. Replaying the 24
scheduled start times GitHub actually delivered from 24 to 30 December 2026 (between 3.4 and 10.6 hours
apart) gives about **88% coverage** with gaps of up to about 5 hours. That is an estimate from the old
ten-minute cron, not a measurement of the new hourly one: check "Data quality" after a few days.

**Read this before relying on it.** GitHub's terms for Actions prohibit activity that puts a burden on
their servers out of proportion to the benefit, and, on GitHub-hosted runners, activity unrelated to
producing, testing, deploying or publishing the repository's software. A collector that runs most of
the day is a grey area that GitHub may limit or disable (jobs terminated, repository or account
restricted). It is acceptable to treat this as a short prototype; for long-term collection move to an
always-on server (LEARN.md, section 11). Source: section 10.

## 5. Upload the data your laptop already collected (one-off)

This keeps your real history. It only **reads** `data/raw`; nothing local is changed or deleted. You can
leave the local collector running while you do it; stop it afterwards (the cloud now collects, and two
collectors only mean doubled polling).

```powershell
# 1. get the data branch next to the project (folder is git-ignored)
uv run tfl-cloud data-sync --dir data_branch --remote https://github.com/YOUR-USER/YOUR-REPO.git

# 2. see what would be copied, then copy (safe to re-run: it never rewrites or duplicates a file)
uv run python scripts/import_local_raw.py --dry-run
uv run python scripts/import_local_raw.py

# 3. commit and push it to the data branch (commits as the github-actions bot, so your own
#    name/email are not added to the data history; git asks you to sign in to GitHub once)
uv run tfl-cloud data-push --dir data_branch --message "import local history"
```

What the import does: gzips each file, and shrinks the arrival predictions to per-line counts (the only
thing the warehouse uses), so about 7 MB of arrivals become a few KB.

## 6. First run of the warehouse, then check the data

1. **Actions > Warehouse > Run workflow** (same as before). First run takes about 3-6 minutes
   (installing dbt, scikit-learn).
2. When green, the repo page's right column shows **Releases: data-latest** (a pre-release named
   "Dashboard data (auto-updated, do not use)"). Open it: you should see `dashboard.duckdb` and
   `latest.json`. `latest.json` shows the build time and the newest poll included.

If the Warehouse run is red, open it and look at the failed step. "dbt build failed" means a data test
failed: **nothing is published**, the dashboard keeps its last good copy; the log names the test.
"No raw status files" means the Collector has not pushed yet (run step 4).

## 7. Deploy the dashboard on Streamlit Community Cloud

1. Go to <https://share.streamlit.io>, sign in with GitHub, click **Create app** (or **New app**) and
   choose to deploy from an existing GitHub repository.
2. Repository: your repo. Branch: `main`.
3. **Main file path: `deploy/streamlit/streamlit_app.py`** (exactly this).

   *Why not `src/tfl_copilot/dashboard/app.py`?* Streamlit Community Cloud installs from the first
   dependency file it finds, looking in the **entrypoint's folder first** and then the repo root, and it
   prefers `uv.lock`. The repo root has `uv.lock` (the full development stack: dbt, scikit-learn, pytest,
   ...). With the `src/...` path that whole stack would be installed: slow to build and close to the
   free memory limit. `deploy/streamlit/` has its own small `requirements.txt` (streamlit, altair,
   pandas, duckdb, sqlglot, langgraph, groq, ...), which wins for that entrypoint. The file
   `deploy/streamlit/streamlit_app.py` just adds `src/` to the import path and runs the real app, so the
   `tfl_copilot` package needs no installing. The lean install was verified here by creating a fresh
   environment from that `requirements.txt` only (no dbt, no scikit-learn) and running the app against a
   local copy of the published data. `src/tfl_copilot/dashboard/app.py` as the main file would also run
   (the package is installed from `uv.lock`), but that was not tested on Community Cloud.
4. Click **Advanced settings**: **Python version: 3.12** (the project pins 3.12 in `.python-version`
   and supports 3.11 to 3.13; pick 3.12 to match what the tests ran on).
5. In the **Secrets** box paste this (edit the repository name and the Groq key):

```toml
TFL_MODE = "cloud"
TFL_DATA_REPO = "YOUR-USER/YOUR-REPO"
GROQ_API_KEY = "gsk_your_real_key"
```

   (`.streamlit/secrets.toml.example` has the same with the optional chat-limit settings.) Streamlit
   stores these; they are never in git. `TFL_DATA_REPO` is just `owner/name`; no storage key is needed
   because the repository is public. `GROQ_API_KEY` is optional: without it the AI box says so and the
   prepared questions still work.
6. Click **Deploy**. The first start takes a few minutes. Every `git push` to `main` redeploys it.
   Copy the `https://....streamlit.app` link into the README placeholder and LinkedIn.

Visitors can ask the AI box at most 5 questions per 10 minutes and 15 per day each, and the whole app
at most 60 model calls / 120,000 tokens per day (below Groq's free-tier daily limits). The six
**prepared questions** (fixed SQL, no AI) always work. Counters live in memory, so they reset when the
app restarts or sleeps; Groq's own limit still applies after that.

**Why the database is a release asset and not a commit:** a 3 MB binary rebuilt up to 8 times a day, if
committed, adds roughly 25 MB a day to git history permanently (deleting a file later does not remove
it from history). A release asset is replaced in place and lives outside git history.

## 8. Check that it is working (any day)

| Question | Where to look |
|---|---|
| Is the collector running? | Repo > **Actions** > **Collector**: usually one run is in progress (yellow) and finished runs are green, each about 5.5 hours long. |
| How fresh is the data? | Dashboard tile "Data freshness". Or a Warehouse run's **Summary** page: "Data freshness: fresh / old / STUCK" with the time of the newest poll. |
| How much was observed? | Dashboard > **Data quality**: one bar per London day, with the percentage observed. A day with no polls is 0%. |
| Is the data branch growing sanely? | Repo > branch `data` > commits: about two an hour while a run is active. |
| Did a build fail? | **Actions > Warehouse**: a red run. GitHub emails you about failed runs. |
| What did TfL return? | Collector run annotations; the poll-log query in section 3. |
| Dashboard stale? | It re-checks `latest.json` every 10 minutes. A banner appears if the published build is over 9 hours old or the newest poll is over 8 hours old. |

**When does a Warehouse run fail for old data?** It always compacts, builds and publishes first; old
data never blocks the dashboard. At the end it checks the age of the newest poll:

* over **90 minutes**: a yellow warning only (a healthy collector pushes every 30 minutes, so no run is
  active right now);
* over **8 hours** (480 minutes): the run turns red and GitHub emails you. A run covers 5.5 hours and
  the longest wait between two starts seen so far was 10.6 hours, which leaves about 5 hours without
  data in a normal bad case; 8 hours is comfortably past that. To change it: **Settings > Secrets and
  variables > Actions > Variables > New repository variable**, name `TFL_STALE_FAIL_MINUTES`.

## 9. What can go wrong, and how you will know

| Symptom | Cause | What to do |
|---|---|---|
| Gaps in coverage | GitHub's scheduler is best-effort: delayed "during periods of high load", jobs may be dropped, so sometimes no run is waiting when one ends. | Nothing: missing polls become **unobserved** time and show in "Data quality". Never guessed. You can click **Run workflow** to fill a gap. |
| Collector run listed as "cancelled" that never started | A newer trigger replaced it as the one pending run. | Nothing. |
| Red Collector run | The last push failed, or a code error. TfL being down does **not** fail the run (it is recorded in the poll log and shown as a yellow warning). | Open the run log. A `403` push error: redo section 2. |
| Emails about failed runs | GitHub notifies you of failed workflow runs. | Expected when something is wrong: this is your alert. |
| **All scheduled workflows stop after ~60 days** | In a public repo "scheduled workflows are automatically disabled when no repository activity has occurred in 60 days" (GitHub docs). The docs do not define which events count as activity. | The Warehouse workflow has a `keepalive` job that re-enables both scheduled workflows through the API on every run. **It is unverified that this resets the timer**, and it cannot rescue the case where GitHub disables everything at once. GitHub emails you when it disables a workflow. Cheap insurance: make any small commit to **main** (a README edit) at least every ~6 weeks, and glance at **Actions** monthly. If paused: Actions tab > the workflow > **Enable workflow**. |
| Dashboard says "not available yet" | No Warehouse run has finished yet, or `TFL_DATA_REPO` in Streamlit secrets is wrong. | Do section 6; check the spelling (`owner/name`). |
| Dashboard shows old data | Collector not running, Warehouse failing (a dbt test) or workflows paused. | Actions tab. |
| Streamlit app "went to sleep" | Free apps with no traffic for 12 hours sleep; a button wakes them. | Normal. Chat counters reset on restart. |
| Chat says the shared AI budget is used up | The daily global cap was hit (by design, below Groq's free daily limit). | Resets at 00:00 UTC. Prepared questions still work. |

## 10. Limits and numbers

| Service | Fact | Source (read 2026-12-24) |
|---|---|---|
| GitHub Actions | Standard GitHub-hosted runners are free and unlimited for **public** repositories. | docs.github.com/en/actions/concepts/billing-and-usage |
| GitHub schedule | Shortest interval 5 minutes; runs can be delayed (especially at the start of each hour) and dropped under high load; run only from the default branch; auto-disabled after 60 days without repository activity in public repos. | docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows ; docs.github.com/actions/managing-workflow-runs/disabling-and-enabling-a-workflow |
| GitHub job time | "Each job in a workflow can run for up to 6 hours of execution time." (read 2026-12-30) | docs.github.com/en/actions/reference/limits |
| Concurrency | "by default only one run can be pending in a concurrency group, any additional pending runs cancel the previous one" (read 2026-12-30) | docs.github.com/en/actions/concepts/workflows-and-actions/concurrency |
| Cancelling a run | The runner sends SIGINT to the step's entry process, SIGTERM after 7.5 s, and kills the process tree 2.5 s later; steps with `if: always()` still run (read 2026-12-30) | docs.github.com/en/actions/reference/workflows-and-actions/workflow-cancellation |
| Built-in token | Lives until the job ends, at most 6 hours on hosted runners (read 2026-12-30) | docs.github.com/en/actions/concepts/security/github_token |
| Actions terms | Prohibits activity that burdens the servers disproportionately to the benefit, and, on hosted runners, activity unrelated to the software project (read 2026-12-30) | docs.github.com/en/site-policy/github-terms/github-terms-for-additional-products-and-features |
| Repository size | "We recommend repositories remain small, ideally less than 1 GB, and less than 5 GB is strongly recommended." "Repository health is a function of ... size, commit frequency, contents, and structure." Files over 50 MiB warn, over 100 MiB are blocked. | docs.github.com/en/repositories/working-with-files/managing-large-files/about-large-files-on-github |
| Release assets | Each file under 2 GiB; "no limit on the total size of a release, nor bandwidth usage". | docs.github.com/en/repositories/releasing-projects-on-github/about-releases |
| Streamlit Community Cloud | Dependencies are read from the file next to the entrypoint first, then the repo root (recognised: `uv.lock`, `requirements.txt`, `pyproject.toml`). Apps with no traffic for 12 hours sleep. Resource limits are approximate (about 0.078-2 CPU cores and 690 MB-2.7 GB RAM as documented in Feb 2024; "may change without notice"). | docs.streamlit.io/deploy/streamlit-community-cloud/deploy-your-app/app-dependencies ; docs.streamlit.io (resource limits, app sleep) |
| Groq free tier | For `openai/gpt-oss-120b`: 10 requests/min, 100 requests/day, 8,000 tokens/min, 200,000 tokens/day. The app caps itself at 60 calls and 120,000 tokens a day. | console.groq.com/docs/rate-limits (read 2026-12-21; your own limits: console.groq.com/settings/limits) |

**How big will the data branch get?** An estimate from the file sizes on the real `data` branch
(30 December 2026): a poll is about 2 KB (status) + 160 bytes (poll log), plus a few hundred bytes of
arrival counts every sixth poll. At one poll every 5 minutes and about 88% coverage that is about
0.6 MB a day, **roughly 20 MB a month and 250 MB a year** of history including daily compaction. The
checked-out tree after compaction grows far more slowly. That stays under the recommended 1 GB for
several years. **Git history never forgets old blobs**: compaction keeps clones and the working tree
small but does not shrink history. GitHub's docs also list commit frequency as a repository-health
factor; this setup makes about 50 small commits a day to a side branch.

If the branch ever gets large, recreate it from its current tree (the history of raw polls is not
precious). Pause both workflows first (Actions > the workflow > **...** > **Disable workflow**) and
cancel any Collector run in progress, then:

```powershell
git clone --branch data --single-branch https://github.com/YOUR-USER/YOUR-REPO.git data_squash
cd data_squash
git checkout --orphan data-new
git add -A
git commit -m "squash history"
git push --force origin data-new:data
cd ..
```

then re-enable the workflows.

## 11. Security notes

* The only secret the workflows can read is the optional `TFL_APP_KEY`. Pushing uses GitHub's built-in
  per-run token, limited by the `permissions:` block in each workflow (`contents: write` for the
  collector and warehouse; the keepalive job gets only `actions: write`). The token is handed to git
  through environment variables (not the command line or `.git/config`) and its encoded form is
  registered as a log mask.
* Actions are pinned to commit SHAs (a moved tag cannot change what runs); no `pull_request_target`;
  secrets are never in `run:` commands or echoed. `tests/test_workflows.py` enforces this.
* The Groq key lives only in Streamlit's Secrets box. The dashboard's SQL guard, read-only DuckDB
  connection and prompt-injection tests are unchanged; visitor input stays untrusted.
* The data branch and the release are public (so are your TfL poll results; they contain no personal
  data). Never put anything private in the repository.
* `tests/test_hygiene.py` scans everything git would commit for key-shaped strings, e-mail addresses and
  your own name/user name (found at run time), and checks `.env` values are not in any committable file.

## 12. Trying cloud mode on your own machine

```powershell
$env:TFL_MODE = "cloud"; $env:TFL_DATA_REPO = "YOUR-USER/YOUR-REPO"
uv run streamlit run deploy/streamlit/streamlit_app.py
```

(After a Warehouse run has published the release.) Local mode (`uv run streamlit run
src/tfl_copilot/dashboard/app.py`) is unchanged.

## 13. When to switch to object storage

A git branch is a good prototype store: free, no card, versioned, public. Move raw files to an
S3-compatible bucket (for example Cloudflare R2, which asks for a card) when you need any of: more
than a few GB, polling faster than every 5 minutes, private data, or several writers. The collector
already has `S3Store` (`tfl-collect --s3-bucket NAME --s3-endpoint URL`, install with `uv sync --extra
s3`), so the change is configuration plus a compaction job. It has only been tested with a fake client.
