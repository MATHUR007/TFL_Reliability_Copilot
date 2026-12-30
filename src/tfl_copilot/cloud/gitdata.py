"""The cloud "database": an orphan ``data`` branch of the same GitHub repository.

Why a git branch for a prototype (trade-offs are in docs/LEARN.md): it needs no extra account,
no card and no secrets - the workflow's built-in GITHUB_TOKEN can push to it. ``main`` stays a
clean code history because ``data`` shares no history with it.

All git calls go through :func:`run_git`, which

* never prompts (``GIT_TERMINAL_PROMPT=0``),
* passes the token only through the environment (``GIT_CONFIG_*``), so it is neither in the
  command line nor in ``.git/config``, and GitHub masks it in logs anyway,
* never echoes the environment in error messages.
"""

from __future__ import annotations

import base64
import os
import random
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

BOT_NAME = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"
DATA_BRANCH = "data"
README_TEXT = """# Data branch (auto-generated)

This branch is written by GitHub Actions only. It holds the raw TfL polls collected for the
project's dashboard (gzip-compressed JSON lines under `raw/`). It shares no history with `main`.
Please do not edit it by hand. See `docs/DEPLOY.md` on `main`.
"""


GIT_TIMEOUT_S = 120


class GitError(RuntimeError):
    pass


def auth_env(remote: str, token: str | None) -> dict[str, str]:
    """Environment that makes git send ``Authorization`` to github.com only (not to others)."""
    env = {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
    if token and remote.startswith("https://github.com/"):
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env.update({"GIT_CONFIG_COUNT": "1",
                    "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
                    "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}"})
    return env


def mask_in_actions_logs(remote: str, token: str | None) -> None:
    """Tell GitHub Actions to hide the base64 form of the token in logs, as actions/checkout
    does. GitHub masks the raw token automatically, but not its base64 encoding."""
    if token and os.environ.get("GITHUB_ACTIONS") == "true" and remote.startswith(
            "https://github.com/"):
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        print(f"::add-mask::{basic}", flush=True)


def run_git(args: list[str], cwd: Path | None = None, env: dict[str, str] | None = None,
            check: bool = True) -> subprocess.CompletedProcess:
    full_env = {**os.environ, **(env or {})}
    try:
        cp = subprocess.run(["git", *args], cwd=cwd, env=full_env, capture_output=True,
                            text=True, encoding="utf-8", errors="replace", check=False,
                            timeout=GIT_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        # a hung network call must not freeze the long-running collector
        raise GitError(f"git {' '.join(args[:3])} timed out after {GIT_TIMEOUT_S}s") from None
    if check and cp.returncode != 0:
        # args and stderr only; the environment (which may hold the token) is never printed
        raise GitError(f"git {' '.join(args[:3])} failed ({cp.returncode}): "
                       f"{cp.stderr.strip()[:500]}")
    return cp


def remote_has_branch(remote: str, branch: str, env: dict[str, str]) -> bool:
    cp = run_git(["ls-remote", "--exit-code", "--heads", remote, branch], env=env, check=False)
    if cp.returncode == 0:
        return True
    if cp.returncode == 2:  # git: "no matching refs"
        return False
    raise GitError(f"could not reach the remote ({cp.returncode}): {cp.stderr.strip()[:300]}")


def ensure_checkout(directory: Path, remote: str, branch: str = DATA_BRANCH,
                    token: str | None = None) -> str:
    """Make ``directory`` a working copy of ``branch``. Returns 'cloned' or 'created'.

    * branch exists on the remote: shallow clone (depth 1: the job only needs the latest files)
    * branch does not exist yet: a fresh ORPHAN branch is prepared locally; the first
      :func:`commit_and_push` creates it on the remote
    """
    directory = Path(directory)
    env = auth_env(remote, token)
    if directory.exists() and any(directory.iterdir()):
        raise GitError(f"{directory} already exists and is not empty; refusing to reuse it.")
    if remote_has_branch(remote, branch, env):
        run_git(["clone", "--depth", "1", "--branch", branch, "--single-branch", remote,
                 str(directory)], env=env)
        return "cloned"
    directory.mkdir(parents=True, exist_ok=True)
    run_git(["init", "--quiet"], cwd=directory)
    run_git(["checkout", "--quiet", "--orphan", branch], cwd=directory)
    run_git(["remote", "add", "origin", remote], cwd=directory)
    (directory / "README.md").write_text(README_TEXT, encoding="utf-8")
    return "created"


def has_unpushed_commits(directory: Path, branch: str = DATA_BRANCH) -> bool:
    """True if a commit exists here that the remote has not accepted yet (a failed push)."""
    def exists(ref: str) -> bool:
        return run_git(["rev-parse", "--verify", "--quiet", ref], cwd=directory,
                       check=False).returncode == 0

    if not exists("HEAD"):
        return False
    tracking = f"refs/remotes/origin/{branch}"  # git updates it after every successful push
    if not exists(tracking):
        return True
    ahead = run_git(["rev-list", "--count", f"{tracking}..HEAD"], cwd=directory).stdout.strip()
    return ahead != "0"


def commit_and_push(directory: Path, message: str, remote: str | None = None,
                    branch: str = DATA_BRANCH, token: str | None = None, retries: int = 6,
                    sleep: Callable[[float], None] = time.sleep) -> str:
    """Stage everything, commit as the Actions bot, push with rebase-and-retry.

    Returns 'nothing' (no changes and no commit left over from a failed push) or 'pushed'.
    A rejected push means
    another job pushed first: fetch their commits, replay ours on top, try again.
    """
    directory = Path(directory)
    if not (directory / ".git").exists():
        raise GitError(f"{directory} is not a git working copy; run `tfl-cloud data-sync` first.")
    if remote is None:
        remote = run_git(["remote", "get-url", "origin"], cwd=directory).stdout.strip()
    env = auth_env(remote, token)
    run_git(["add", "--all"], cwd=directory)
    if run_git(["diff", "--cached", "--quiet"], cwd=directory, check=False).returncode != 0:
        run_git(["-c", f"user.name={BOT_NAME}", "-c", f"user.email={BOT_EMAIL}", "commit",
                 "--quiet", "-m", message], cwd=directory)
    elif not has_unpushed_commits(directory, branch):
        return "nothing"
    last = ""
    for attempt in range(retries):
        cp = run_git(["push", "origin", f"HEAD:refs/heads/{branch}"], cwd=directory, env=env,
                     check=False)
        if cp.returncode == 0:
            return "pushed"
        last = cp.stderr.strip()[:400]
        rejected = any(w in last for w in ("rejected", "non-fast-forward", "fetch first",
                                           "failed to update ref", "cannot lock ref"))
        if not rejected:
            raise GitError(f"push failed: {last}")
        sleep(min(30.0, 2 ** attempt) * (0.5 + random.random()))
        # depth 100 reaches our parent even if a few commits landed meanwhile (shallow clone)
        fetch = run_git(["fetch", "--quiet", "--depth", "100", "origin", branch], cwd=directory,
                        env=env, check=False)
        if fetch.returncode == 0:
            rb = run_git(["-c", f"user.name={BOT_NAME}", "-c", f"user.email={BOT_EMAIL}",
                          "rebase", f"origin/{branch}"], cwd=directory, check=False)
            if rb.returncode != 0:
                run_git(["rebase", "--abort"], cwd=directory, check=False)
                raise GitError(f"rebase failed: {rb.stderr.strip()[:300]}")
    raise GitError(f"push still rejected after {retries} attempts: {last}")
