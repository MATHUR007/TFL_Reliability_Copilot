"""Dashboard side: fetch the published DuckDB from the public repo's release, cache it.

* No credentials anywhere: the repository is public and release downloads are anonymous.
* ``refresh()`` downloads the tiny ``latest.json`` (a few hundred bytes); the database itself is
  downloaded only when its sha256 differs from the cached copy, and it is verified against that
  hash and size before it is used.
* Each version is stored under its own file name, so DuckDB connections that still have the
  previous file open are never disturbed; old versions are deleted best-effort.
* If GitHub is unreachable but an earlier download exists, that copy is served and ``error`` says
  so. If the file never existed (first deploy before the first build), a friendly error is raised.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import duckdb

from ..config import DataSource

RELEASE_TAG = "data-latest"
MAX_DB_BYTES = 200 * 1024 * 1024  # refuse absurd downloads (the real file is a few MB)
MAX_META_BYTES = 256 * 1024
_REPO = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}$")
LOOPBACK = {"localhost", "127.0.0.1", "::1"}

Fetcher = Callable[[str, int], bytes]  # (url, max_bytes) -> body


class ConfigError(RuntimeError):
    """Cloud settings are missing or invalid."""


class RemoteUnavailable(RuntimeError):
    """No usable published database (never downloaded and the fetch failed)."""


@dataclass
class RemoteState:
    source: DataSource
    build_info: dict[str, Any]
    sha256: str
    downloaded: bool
    error: str | None = None  # set when we are serving an older cached copy


def http_fetch(url: str, max_bytes: int) -> bytes:
    """Anonymous GET with timeouts, redirects (GitHub redirects release downloads) and a cap."""
    import requests

    with requests.get(url, stream=True, timeout=(5, 30), allow_redirects=True,
                      headers={"User-Agent": "tfl-copilot-dashboard"}) as r:
        r.raise_for_status()
        buf = bytearray()
        for chunk in r.iter_content(1 << 20):
            buf += chunk
            if len(buf) > max_bytes:
                raise RuntimeError("download larger than the allowed maximum")
        return bytes(buf)


def base_url_for(repo: str | None = None, override: str | None = None) -> str:
    if override:
        u = urlparse(override)
        if u.scheme != "https" and not (u.scheme == "http" and u.hostname in LOOPBACK):
            raise ConfigError("TFL_DATA_BASE_URL must be https:// (http only for localhost).")
        return override.rstrip("/")
    if not repo or not _REPO.match(repo.strip()):
        raise ConfigError("Set TFL_DATA_REPO to 'owner/repository' (the public GitHub repo "
                          "that runs the workflows).")
    return f"https://github.com/{repo.strip()}/releases/download/{RELEASE_TAG}"


class RemoteDB:
    def __init__(self, base_url: str, cache_dir: Path, fetch: Fetcher = http_fetch):
        self.base_url, self.cache_dir, self.fetch = base_url.rstrip("/"), Path(cache_dir), fetch
        self._lock = threading.Lock()

    def _local_for(self, sha256: str) -> Path:
        return self.cache_dir / f"dashboard-{sha256[:16]}.duckdb"

    def _cached(self) -> list[Path]:
        return sorted(self.cache_dir.glob("dashboard-*.duckdb"), key=lambda p: p.stat().st_mtime)

    def refresh(self) -> RemoteState:
        with self._lock:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            try:
                meta = json.loads(self.fetch(f"{self.base_url}/latest.json", MAX_META_BYTES))
                sha, size = str(meta["sha256"]), int(meta["bytes"])
                path = self._local_for(sha)
                downloaded = False
                if not (path.exists() and path.stat().st_size == size):
                    body = self.fetch(f"{self.base_url}/dashboard.duckdb", MAX_DB_BYTES)
                    if len(body) != size or hashlib.sha256(body).hexdigest() != sha:
                        raise RuntimeError("downloaded file does not match latest.json "
                                           "(an update may be in progress)")
                    tmp = path.with_name(f"{path.name}.{os.getpid()}.part")
                    tmp.write_bytes(body)
                    os.replace(tmp, path)
                    downloaded = True
                    for old in self._cached():
                        if old != path:
                            with contextlib.suppress(OSError):  # still open elsewhere: harmless
                                old.unlink()
                return self._state(path, sha, downloaded, None)
            except Exception as exc:
                cached = self._cached()
                if not cached:
                    raise RemoteUnavailable(
                        "The published data is not available yet. If this is a new deployment, "
                        "run the Warehouse workflow once and reload "
                        f"({type(exc).__name__}).") from exc
                return self._state(cached[-1], "", False,
                                   f"Showing the last downloaded copy; refreshing failed "
                                   f"({type(exc).__name__}).")

    def _state(self, path: Path, sha: str, downloaded: bool, error: str | None) -> RemoteState:
        reports = self.cache_dir / "reports"
        reports.mkdir(exist_ok=True)
        con = duckdb.connect(str(path), read_only=True)
        try:
            info = json.loads(con.execute("select info from main.build_info").fetchone()[0])
            doc = con.execute("select doc from main.model_status").fetchone()[0]
        finally:
            con.close()
        (reports / "model_status.json").write_text(doc, encoding="utf-8")
        src = DataSource("real", self.cache_dir / "no-raw-here", path, reports)
        return RemoteState(src, info, sha, downloaded, error)


# ---------------------------------------------------------------------------------------
# settings: env vars first, then Streamlit secrets (top-level keys)
# ---------------------------------------------------------------------------------------
def _secrets() -> Mapping[str, Any]:
    try:
        import streamlit as st

        return st.secrets  # raises if there is no secrets file; handled below
    except Exception:
        return {}


def read_setting(name: str, default: str | None = None) -> str | None:
    v = os.environ.get(name)
    if v:
        return v
    try:
        s = _secrets()
        if name in s:
            return str(s[name])
    except Exception:
        pass
    return default


def is_cloud_mode() -> bool:
    return (read_setting("TFL_MODE") or "").lower() == "cloud"


_factory: Callable[[Path], RemoteDB] | None = None


def set_factory(f: Callable[[Path], RemoteDB] | None) -> None:
    """Tests inject a fake remote here (no network)."""
    global _factory
    _factory = f


def default_cache_dir() -> Path:
    import tempfile

    return Path(tempfile.gettempdir()) / "tfl_copilot_cloud_cache"


def make_remote(cache_dir: Path | None = None) -> RemoteDB:
    cache_dir = cache_dir or default_cache_dir()
    if _factory is not None:
        return _factory(cache_dir)
    base = base_url_for(read_setting("TFL_DATA_REPO"), read_setting("TFL_DATA_BASE_URL"))
    return RemoteDB(base, cache_dir)
