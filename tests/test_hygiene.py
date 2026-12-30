"""Repository hygiene: nothing secret or personal may be committable.

"Committable" = tracked files plus untracked files that .gitignore does not exclude.
Personal details are discovered at run time (OS user name, local git identity) so this test
file itself contains none.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(shutil.which("git") is None or not (ROOT / ".git").exists(),
                                reason="needs a git checkout")

SECRET_PATTERNS = {
    "Groq key": r"gsk_[A-Za-z0-9]{20,}",
    "GitHub token": r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}",
    "AWS access key": r"\bAKIA[0-9A-Z]{16}\b",
    "private key": r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    "Slack token": r"\bxox[abprs]-[A-Za-z0-9-]{10,}",
    "bearer literal": r"(?i)authorization:\s*bearer\s+[A-Za-z0-9._-]{20,}",
}
ALLOWED_EMAIL_DOMAINS = ("users.noreply.github.com", "anthropic.com", "example.com", "example.test",
                         "example.org")
SKIP_SUFFIXES = {".png", ".jpg", ".gif", ".ico", ".gz", ".duckdb", ".pyc", ".whl", ".parquet"}


def git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True,
                          encoding="utf-8", check=False).stdout


def committable_files() -> list[Path]:
    out = git("ls-files", "--cached", "--others", "--exclude-standard", "-z")
    return [ROOT / p for p in out.split("\0") if p and (ROOT / p).is_file()
            and (ROOT / p).suffix not in SKIP_SUFFIXES]


def text(p: Path) -> str:
    return p.read_text(encoding="utf-8", errors="ignore")


# Account names that identify a machine or a service, not a person. GitHub's hosted runners log
# in as "runner", an ordinary word in this code base ("dbt runner", "GitHub-hosted runners").
GENERIC_NAMES = {"users", "admin", "gmail", "user", "runner", "runneradmin", "ubuntu", "vscode"}


def identifiers_from(os_user: str, git_values: list[str]) -> set[str]:
    ids = {os_user}
    for v in git_values:
        if v:
            ids.add(v)
            ids.update(w for w in re.split(r"[\s@.]+", v) if len(w) >= 5)
    return {i for i in ids if len(i) >= 5 and i.lower() not in GENERIC_NAMES}


def own_identifiers() -> set[str]:
    return identifiers_from(Path.home().name, [git("config", "--get", key).strip()
                                               for key in ("user.name", "user.email")])


def test_identifier_discovery_keeps_people_and_drops_service_accounts():
    assert identifiers_from("runner", ["", ""]) == set()
    assert identifiers_from("Runner", []) == set()
    found = identifiers_from("jsmith", ["Jane Smithson", "jane.s@example.com"])
    assert {"jsmith", "Jane Smithson", "Smithson", "jane.s@example.com"} <= found
    assert identifiers_from("runner", ["Jane Smithson"]) == {"Jane Smithson", "Smithson"}


def test_no_credential_shaped_strings_in_committable_files():
    hits = [f"{p.relative_to(ROOT)}: {label}" for p in committable_files()
            for label, pat in SECRET_PATTERNS.items() if re.search(pat, text(p))]
    assert not hits, hits


def test_no_personal_identifiers_in_committable_files():
    ids = own_identifiers()
    if not ids and os.environ.get("CI"):
        pytest.skip("CI service account with no git identity: no personal details to look for")
    assert ids, "could not determine identifiers to look for"
    hits = [f"{p.relative_to(ROOT)}" for p in committable_files()
            if any(i.lower() in text(p).lower() for i in ids)]
    assert not hits, f"personal details found in: {hits}"  # names the file, never the value


def test_no_unexpected_email_addresses():
    pat = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+\.)+[A-Za-z]{2,}")
    hits = []
    for p in committable_files():
        for m in pat.finditer(text(p)):
            dom = m.group(0).split("@")[1].lower()
            if not dom.endswith(ALLOWED_EMAIL_DOMAINS):
                hits.append(str(p.relative_to(ROOT)))
    assert not hits, sorted(set(hits))


def test_values_from_the_local_env_file_never_appear_in_committable_files():
    env = ROOT / ".env"
    if not env.exists():
        pytest.skip("no local .env")
    secrets = set()
    for line in text(env).splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            v = line.split("=", 1)[1].strip().strip("'\"")
            if len(v) >= 8:
                secrets.add(v)
    leaked = [str(p.relative_to(ROOT)) for p in committable_files()
              if any(s in text(p) for s in secrets)]
    assert not leaked, leaked


@pytest.mark.parametrize("path", [".env", ".streamlit/secrets.toml", "data/raw/x.jsonl",
                                  "data_synthetic/x", "w.duckdb", "cloud_work/x",
                                  "data_branch/raw/x", ".env.local"])
def test_sensitive_and_bulky_paths_are_ignored(path):
    r = subprocess.run(["git", "check-ignore", "-q", path], cwd=ROOT, check=False)
    assert r.returncode == 0, f"{path} is not git-ignored"


@pytest.mark.parametrize("path", [".env.example", ".streamlit/secrets.toml.example",
                                  "deploy/streamlit/requirements.txt"])
def test_example_files_are_not_ignored(path):
    r = subprocess.run(["git", "check-ignore", "-q", path], cwd=ROOT, check=False)
    assert r.returncode == 1, f"{path} must be committable"


def test_env_example_has_no_values_and_secrets_example_only_placeholders():
    for line in text(ROOT / ".env.example").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            assert line.split("=", 1)[1].strip() == "", line
    sec = text(ROOT / ".streamlit" / "secrets.toml.example")
    assert "gsk_replace_me" in sec and "YOUR-GITHUB-USERNAME" in sec


def test_lock_file_has_no_local_paths():
    lock = text(ROOT / "uv.lock")
    assert not re.search(r"(?i)[a-z]:[\\/]+users[\\/]", lock) and "file:///" not in lock


def test_no_dbt_user_id_or_local_database_would_be_committed():
    names = {p.name for p in committable_files()}
    assert not (names & {".env", "secrets.toml", "profiles.local.yml"})
    assert not [n for n in names if n.endswith((".duckdb", ".duckdb.wal"))]
