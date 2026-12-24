"""Static security and design checks on the GitHub Actions workflows."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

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
    minutes = [int(m) for m in cron.split()[0].split(",")]
    assert 0 not in minutes, "avoid the top of the hour, where GitHub delays/drops jobs"
    gaps = sorted((b - a) % 60 for a, b in zip(minutes, minutes[1:] + minutes[:1], strict=True))
    assert min(gaps) >= 5, "GitHub's shortest allowed schedule interval is 5 minutes"
    assert "workflow_dispatch" in wf["on"]
    assert wf["concurrency"] == {"group": "collector", "cancel-in-progress": False}
    assert wf["permissions"] == {"contents": "write"}  # to push the data branch only
    assert wf["jobs"]["collect"]["timeout-minutes"] <= 10


def test_collector_installs_no_optional_groups_and_pushes_with_retry_helper():
    steps = list(all_steps(load("collect.yml")))
    runs = " ".join(s.get("run", "") for s in steps)
    assert "--no-default-groups" in runs and "--group" not in runs
    assert "tfl-cloud data-push" in runs and "--tolerate-api-errors" in runs
    assert "--frozen" in runs


def test_warehouse_publishes_only_after_a_successful_build():
    wf = load("warehouse.yml")
    names = [s["name"] for s in wf["jobs"]["build"]["steps"]]
    assert names.index(next(n for n in names if n.startswith("Build"))) < names.index(
        next(n for n in names if n.startswith("Publish")))
    assert wf["concurrency"]["group"] == "warehouse"
    assert wf["jobs"]["build"]["timeout-minutes"] <= 30


def test_keepalive_job_has_only_actions_write():
    job = load("warehouse.yml")["jobs"]["keepalive"]
    assert job["permissions"] == {"actions": "write"}
