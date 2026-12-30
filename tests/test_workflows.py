"""Static security and design checks on the GitHub Actions workflows."""

from __future__ import annotations

import re
import shlex
from pathlib import Path

import pytest
import yaml

from tfl_copilot.cloud import cli as cloud_cli
from tfl_copilot.cloud import long_collect

WF_DIR = Path(__file__).resolve().parents[1] / ".github" / "workflows"
FILES = sorted(WF_DIR.glob("*.yml"))
SHA = re.compile(r"^[0-9a-f]{40}$")


def load(name):
    d = yaml.safe_load((WF_DIR / name).read_text(encoding="utf-8"))
    d["on"] = d.pop(True, d.get("on"))  # PyYAML parses the bare key `on` as boolean True
    return d


def all_steps(wf):
    for job in wf["jobs"].values():
        yield from job["steps"]


def test_workflow_files_exist():
    assert {f.name for f in FILES} >= {"ci.yml", "collect.yml", "warehouse.yml"}


@pytest.mark.parametrize("f", FILES, ids=lambda f: f.name)
def test_every_action_is_pinned_to_a_full_commit_sha(f):
    for step in all_steps(load(f.name)):
        if "uses" in step:
            ref = step["uses"].split("@")[1]
            assert SHA.match(ref), step["uses"]


@pytest.mark.parametrize("f", FILES, ids=lambda f: f.name)
def test_no_dangerous_triggers_and_least_privilege_permissions(f):
    wf = load(f.name)
    assert "pull_request_target" not in wf["on"]
    assert "workflow_run" not in wf["on"]
    assert wf["permissions"], "top-level permissions must be declared"
    for scope, level in wf["permissions"].items():
        assert level in ("read", "write", "none") and scope != "write-all"
    for job in wf["jobs"].values():
        assert job.get("timeout-minutes"), "every job needs a timeout"


@pytest.mark.parametrize("f", FILES, ids=lambda f: f.name)
def test_checkout_never_persists_credentials(f):
    for step in all_steps(load(f.name)):
        if step.get("uses", "").startswith("actions/checkout@"):
            assert step["with"]["persist-credentials"] is False


@pytest.mark.parametrize("f", FILES, ids=lambda f: f.name)
def test_secrets_only_via_env_never_in_commands_and_never_echoed(f):
    text = f.read_text(encoding="utf-8")
    wf = load(f.name)
    for step in all_steps(wf):
        run = step.get("run", "")
        assert "${{" not in run, f"expression inside a shell command: {run!r}"  # injection
        assert "secrets." not in run
        assert not re.search(r"\becho\b.*(TOKEN|SECRET|KEY)", run)
    # the only repository secret the workflows may reference is the optional TfL key
    assert set(re.findall(r"secrets\.([A-Z0-9_]+)", text)) <= {"TFL_APP_KEY"}
    assert not re.search(r"R2_|cloudflare", text, re.I)


def test_ci_is_read_only():
    assert load("ci.yml")["permissions"] == {"contents": "read"}


def test_collector_schedule_is_sane_and_runs_one_at_a_time():
    wf = load("collect.yml")
    (cron,) = [s["cron"] for s in wf["on"]["schedule"]]
    minute, hour = cron.split()[:2]
    assert minute.isdigit() and int(minute) != 0 and hour == "*", "hourly, off the hour"
    assert "workflow_dispatch" in wf["on"]
    assert wf["concurrency"] == {"group": "collector", "cancel-in-progress": False}
    assert wf["permissions"] == {"contents": "write"}  # to push the data branch only


def _collect_step():
    steps = load("collect.yml")["jobs"]["collect"]["steps"]
    return next(s for s in steps if "tfl-cloud collect" in s.get("run", ""))


def test_the_long_run_fits_inside_the_job_limit():
    wf = load("collect.yml")
    job = wf["jobs"]["collect"]
    duration = int(wf["on"]["workflow_dispatch"]["inputs"]["duration_minutes"]["default"])
    assert f"'{duration}'" in _collect_step()["env"]["DURATION_MINUTES"]  # scheduled runs too
    assert duration == long_collect.DEFAULT_DURATION_MIN
    assert duration <= long_collect.MAX_DURATION_MIN < job["timeout-minutes"] < 360
    assert job["timeout-minutes"] - duration >= 15  # margin for set-up and the last push


def test_a_cancelled_run_can_still_push():
    run = _collect_step()["run"]
    # the collector must BE the step's process, or GitHub's stop signals never reach it
    assert run.startswith("exec .venv/bin/tfl-cloud collect")
    last = load("collect.yml")["jobs"]["collect"]["steps"][-1]
    assert last["if"].startswith("always()") and "tfl-cloud data-push" in last["run"]


def test_workflow_collect_arguments_are_accepted_by_the_cli(monkeypatch):
    seen = {}
    monkeypatch.setattr(cloud_cli, "cmd_collect", lambda ns: seen.update(vars(ns)) or 0)
    argv = shlex.split(_collect_step()["run"].replace("$DURATION_MINUTES", "330"))[2:]
    assert cloud_cli.main(argv) == 0
    assert seen["interval_seconds"] == 300 and seen["push_every_minutes"] == 30
    assert seen["tolerate_api_errors"] is True and seen["duration_minutes"] == 330


def test_collector_installs_no_optional_groups_and_pushes_with_retry_helper():
    steps = list(all_steps(load("collect.yml")))
    runs = " ".join(s.get("run", "") for s in steps)
    assert "--no-default-groups" in runs and "--group" not in runs
    assert "tfl-cloud data-push" in runs and "--tolerate-api-errors" in runs
    assert "tfl-collect" not in runs
    assert "--frozen" in runs


def test_warehouse_publishes_only_after_a_successful_build():
    wf = load("warehouse.yml")
    names = [s["name"] for s in wf["jobs"]["build"]["steps"]]
    assert names.index(next(n for n in names if n.startswith("Build"))) < names.index(
        next(n for n in names if n.startswith("Publish")))
    assert wf["concurrency"]["group"] == "warehouse"
    assert wf["jobs"]["build"]["timeout-minutes"] <= 30
    # freshness is checked last, so old data can never stop a publish
    assert names[-1].startswith("Report data freshness")
    check = wf["jobs"]["build"]["steps"][-1]
    assert "480" in check["env"]["STALE_FAIL_MINUTES"] and "--warn-age-minutes" in check["run"]


def test_keepalive_job_has_only_actions_write():
    job = load("warehouse.yml")["jobs"]["keepalive"]
    assert job["permissions"] == {"actions": "write"}
