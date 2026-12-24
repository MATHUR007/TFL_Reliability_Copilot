"""The git data branch, against a LOCAL BARE REPOSITORY standing in for GitHub."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from tfl_copilot.cloud import gitdata
from tfl_copilot.cloud.gitdata import GitError, auth_env, commit_and_push, ensure_checkout

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                          encoding="utf-8", check=True).stdout.strip()


@pytest.fixture
def remote(tmp_path):
    bare = tmp_path / "remote.git"
    git("init", "--bare", "--quiet", str(bare))
    git("symbolic-ref", "HEAD", "refs/heads/main", cwd=bare)
    return bare.as_uri()  # file:// so --depth is honoured like a real remote


def log(remote_uri, tmp_path, name="peek"):
    d = tmp_path / name
    git("clone", "--quiet", "--branch", "data", remote_uri, str(d))
    return d


def test_first_run_creates_an_orphan_data_branch(remote, tmp_path):
    d = tmp_path / "work"
    assert ensure_checkout(d, remote) == "created"
    (d / "raw").mkdir()
    (d / "raw" / "a.txt").write_text("x")
    assert commit_and_push(d, "first", remote) == "pushed"
    peek = log(remote, tmp_path)
    assert (peek / "README.md").exists() and (peek / "raw" / "a.txt").exists()
    # orphan: the first commit has no parent, and main does not exist at all
    assert git("rev-list", "--max-parents=0", "HEAD", cwd=peek).count("\n") == 0
    assert "main" not in git("ls-remote", "--heads", remote)


def test_second_run_clones_shallow(remote, tmp_path):
    d1 = tmp_path / "a"
    ensure_checkout(d1, remote)
    (d1 / "f").write_text("1")
    commit_and_push(d1, "m1", remote)
    (d1 / "g").write_text("2")
    commit_and_push(d1, "m2", remote)
    d2 = tmp_path / "b"
    assert ensure_checkout(d2, remote) == "cloned"
    assert git("rev-parse", "--is-shallow-repository", cwd=d2) == "true"
    assert (d2 / "f").exists() and (d2 / "g").exists()


def test_no_changes_means_no_commit_and_no_push(remote, tmp_path):
    d = tmp_path / "w"
    ensure_checkout(d, remote)
    commit_and_push(d, "first", remote)
    head = git("rev-parse", "HEAD", cwd=d)
    assert commit_and_push(d, "again", remote) == "nothing"
    assert git("rev-parse", "HEAD", cwd=d) == head


def test_commits_are_made_by_the_actions_bot(remote, tmp_path):
    d = tmp_path / "w"
    ensure_checkout(d, remote)
    commit_and_push(d, "first", remote)
    assert git("log", "-1", "--format=%an|%ae", cwd=d) == (
        f"{gitdata.BOT_NAME}|{gitdata.BOT_EMAIL}")


def test_race_two_jobs_push_and_the_loser_rebases_and_retries(remote, tmp_path):
    seed = tmp_path / "seed"
    ensure_checkout(seed, remote)
    commit_and_push(seed, "seed", remote)
    a, b = tmp_path / "a", tmp_path / "b"
    ensure_checkout(a, remote)
    ensure_checkout(b, remote)  # both are at the same tip
    (a / "from_a.txt").write_text("a")
    (b / "from_b.txt").write_text("b")
    assert commit_and_push(a, "a", remote, sleep=lambda s: None) == "pushed"
    assert commit_and_push(b, "b", remote, sleep=lambda s: None) == "pushed"  # rejected, retried
    peek = log(remote, tmp_path)
    assert (peek / "from_a.txt").exists() and (peek / "from_b.txt").exists()
    assert git("log", "--format=%s", cwd=peek).splitlines()[:2] == ["b", "a"]  # linear history


def test_race_with_three_pushers_still_converges(remote, tmp_path):
    seed = tmp_path / "seed"
    ensure_checkout(seed, remote)
    commit_and_push(seed, "seed", remote)
    dirs = [tmp_path / n for n in "abc"]
    for d in dirs:
        ensure_checkout(d, remote)
        (d / f"{d.name}.txt").write_text(d.name)
    for d in dirs:
        assert commit_and_push(d, d.name, remote, sleep=lambda s: None) == "pushed"
    peek = log(remote, tmp_path)
    assert all((peek / f"{n}.txt").exists() for n in "abc")


def test_two_first_runs_racing_to_create_the_branch(remote, tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    assert ensure_checkout(a, remote) == ensure_checkout(b, remote) == "created"
    (a / "a.txt").write_text("a")
    (b / "b.txt").write_text("b")
    commit_and_push(a, "a", remote, sleep=lambda s: None)
    commit_and_push(b, "b", remote, sleep=lambda s: None)  # unrelated history: replayed on top
    peek = log(remote, tmp_path)
    assert (peek / "a.txt").exists() and (peek / "b.txt").exists()


def test_non_rejection_errors_are_raised_not_retried(tmp_path):
    d = tmp_path / "w"
    d.mkdir()
    git("init", "--quiet", cwd=d)
    git("checkout", "--quiet", "--orphan", "data", cwd=d)
    git("remote", "add", "origin", (tmp_path / "does-not-exist.git").as_uri(), cwd=d)
    (d / "f").write_text("x")
    calls = []
    with pytest.raises(GitError):
        commit_and_push(d, "m", sleep=lambda s: calls.append(s))
    assert calls == []  # fails fast, no retry loop for a non-race error


def test_ensure_checkout_refuses_a_non_empty_folder(remote, tmp_path):
    d = tmp_path / "w"
    d.mkdir()
    (d / "precious.txt").write_text("keep")
    with pytest.raises(GitError):
        ensure_checkout(d, remote)
    assert (d / "precious.txt").read_text() == "keep"


def test_unreachable_remote_is_an_error_not_a_silent_new_branch(tmp_path):
    with pytest.raises(GitError):
        ensure_checkout(tmp_path / "w", (tmp_path / "nope.git").as_uri())


def test_token_goes_through_environment_for_github_only_and_never_into_config(tmp_path):
    env = auth_env("https://github.com/o/r.git", "tok-SECRET")
    assert env["GIT_CONFIG_COUNT"] == "1" and "tok-SECRET" not in "".join(env.values())  # b64
    assert "GIT_CONFIG_COUNT" not in auth_env("https://example.com/o/r.git", "tok-SECRET")
    assert "GIT_CONFIG_COUNT" not in auth_env("https://github.com/o/r.git", None)


def test_error_messages_never_contain_the_token(tmp_path, remote):
    d = tmp_path / "w"
    ensure_checkout(d, remote)
    (d / "f").write_text("x")
    bad = (tmp_path / "gone.git").as_uri()
    git("remote", "set-url", "origin", bad, cwd=d)
    with pytest.raises(GitError) as e:
        commit_and_push(d, "m", token="tok-SECRET", sleep=lambda s: None)
    assert "tok-SECRET" not in str(e.value)
    assert Path(d / ".git" / "config").read_text().count("tok-SECRET") == 0


def test_base64_token_is_masked_in_actions_logs_only_there(capsys, monkeypatch):
    import base64

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    gitdata.mask_in_actions_logs("https://github.com/o/r.git", "tok-SECRET")
    out = capsys.readouterr().out
    assert out.startswith("::add-mask::")
    assert base64.b64decode(out.split("::add-mask::")[1].strip()) == b"x-access-token:tok-SECRET"
    gitdata.mask_in_actions_logs("https://example.com/o/r.git", "tok-SECRET")
    monkeypatch.delenv("GITHUB_ACTIONS")
    gitdata.mask_in_actions_logs("https://github.com/o/r.git", "tok-SECRET")
    assert capsys.readouterr().out == ""
