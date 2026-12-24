"""publish_release: order of uploads, creation of the release, refusal of missing inputs."""

from __future__ import annotations

import subprocess

import pytest

from tfl_copilot.cloud.publish import BuildFailed, publish_release


def work(tmp_path):
    (tmp_path / "dashboard.duckdb").write_bytes(b"db")
    (tmp_path / "latest.json").write_text("{}")
    return tmp_path


class Runner:
    def __init__(self, release_exists):
        self.cmds, self.exists = [], release_exists

    def __call__(self, cmd, **kw):
        self.cmds.append(cmd)
        rc = 0 if (cmd[2] != "view" or self.exists) else 1
        return subprocess.CompletedProcess(cmd, rc, "", "")


def test_uploads_database_before_pointer_and_clobbers(tmp_path):
    r = Runner(release_exists=True)
    publish_release(work(tmp_path), "o/r", run=r)
    uploads = [c for c in r.cmds if c[2] == "upload"]
    assert [c[4].rsplit("\\", 1)[-1].rsplit("/", 1)[-1] for c in uploads] == [
        "dashboard.duckdb", "latest.json"]
    assert all("--clobber" in c and c[c.index("--repo") + 1] == "o/r" for c in uploads)
    assert not [c for c in r.cmds if c[2] == "create"]


def test_creates_the_release_on_first_run(tmp_path):
    r = Runner(release_exists=False)
    publish_release(work(tmp_path), "o/r", run=r)
    assert [c[2] for c in r.cmds] == ["view", "create", "upload", "upload"]
    assert "--prerelease" in r.cmds[1]


def test_dest_dir_dry_run_copies_files_and_calls_no_gh(tmp_path):
    out = tmp_path / "release"
    r = Runner(True)
    w = tmp_path / "w"
    w.mkdir()
    work(w)
    assert publish_release(w, dest_dir=out, run=r) == [] and r.cmds == []
    assert (out / "dashboard.duckdb").read_bytes() == b"db"


def test_missing_files_or_repo_refuse(tmp_path):
    with pytest.raises(BuildFailed):
        publish_release(tmp_path, "o/r")
    with pytest.raises(BuildFailed):
        publish_release(work(tmp_path), None)
