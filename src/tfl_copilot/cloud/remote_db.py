"""Dashboard side: fetch the published DuckDB from R2 with a read-only token and cache it.

* ``refresh()`` does one cheap HEAD request; the file is downloaded only when its ETag changed.
* Each version is stored under its own file name, so DuckDB connections that still have the
  previous file open are never disturbed; old versions are deleted best-effort.
* If R2 is unreachable but an earlier download exists, that copy is served and ``error`` says so.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb

from ..config import DataSource
from .objstore import ObjectStore
from .r2 import ConfigError, R2Config, make_client


@dataclass
class RemoteState:
    source: DataSource
    build_info: dict[str, Any]
    etag: str
    downloaded: bool
    error: str | None = None  # set when we are serving an older cached copy


class RemoteUnavailable(RuntimeError):
    """No usable published database (never downloaded and the fetch failed)."""


class RemoteDB:
    def __init__(self, store: ObjectStore, cfg: R2Config, cache_dir: Path):
        self.store, self.cfg, self.cache_dir = store, cfg, Path(cache_dir)
        self._lock = threading.Lock()

    def _local_for(self, etag: str) -> Path:
        tag = hashlib.sha1(etag.encode()).hexdigest()[:12]
        return self.cache_dir / f"dashboard-{tag}.duckdb"

    def _cached(self) -> list[Path]:
        return sorted(self.cache_dir.glob("dashboard-*.duckdb"), key=lambda p: p.stat().st_mtime)

    def refresh(self) -> RemoteState:
        with self._lock:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            try:
                head = self.store.head(self.cfg.db_key)
                if head is None:
                    raise RemoteUnavailable(
                        "The warehouse has not been published yet (run the Warehouse workflow).")
                path = self._local_for(head["etag"])
                downloaded = False
                if not path.exists():
                    self.store.download(self.cfg.db_key, path)
                    downloaded = True
                    for old in self._cached():
                        if old != path:
                            with contextlib.suppress(OSError):  # still open elsewhere: harmless
                                old.unlink()
                return self._state(path, head["etag"], downloaded, None)
            except RemoteUnavailable:
                raise
            except Exception as exc:
                cached = self._cached()
                if not cached:
                    raise RemoteUnavailable(
                        f"Could not fetch the published data ({type(exc).__name__}).") from exc
                return self._state(cached[-1], "", False,
                                   f"Showing the last downloaded copy; refresh failed "
                                   f"({type(exc).__name__}).")

    def _state(self, path: Path, etag: str, downloaded: bool, error: str | None) -> RemoteState:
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
        return RemoteState(src, info, etag, downloaded, error)


# ---------------------------------------------------------------------------------------
# settings: env vars first, then Streamlit secrets (top-level keys and an [r2] table)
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


def r2_config_for_app() -> R2Config:
    """READ-ONLY credentials for the dashboard: the ``[r2]`` secrets table (or R2_* env)."""
    try:
        s = _secrets()
        if "r2" in s:
            return R2Config.from_mapping(dict(s["r2"]))
    except ConfigError:
        raise
    except Exception:
        pass
    return R2Config.from_env()


_factory: Callable[[Path], RemoteDB] | None = None


def set_factory(f: Callable[[Path], RemoteDB] | None) -> None:
    """Tests inject a fake remote here (no network, no credentials)."""
    global _factory
    _factory = f


def default_cache_dir() -> Path:
    import tempfile

    return Path(tempfile.gettempdir()) / "tfl_copilot_cloud_cache"


def make_remote(cache_dir: Path | None = None) -> RemoteDB:
    cache_dir = cache_dir or default_cache_dir()
    if _factory is not None:
        return _factory(cache_dir)
    cfg = r2_config_for_app()
    return RemoteDB(ObjectStore(make_client(cfg), cfg.bucket), cfg, cache_dir)
