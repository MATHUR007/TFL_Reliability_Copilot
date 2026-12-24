"""Dashboard-side loading of the published database (fake HTTP, no network, no credentials)."""

from __future__ import annotations

import hashlib
import json

import duckdb
import pytest

from tfl_copilot.cloud import remote_db
from tfl_copilot.cloud.remote_db import ConfigError, RemoteDB, RemoteUnavailable, base_url_for

BASE = "https://example.test/releases/download/data-latest"


def make_release(tmp_path, tag: str):
    p = tmp_path / f"{tag}.duckdb"
    con = duckdb.connect(str(p))
    con.execute("create table main.build_info as select ? as info",
                [json.dumps({"built_at_utc": "2026-12-01T00:00:00+00:00", "tag": tag})])
    con.execute("create table main.model_status as select ? as doc",
                [json.dumps({"status": "insufficient_data", "tag": tag})])
    con.close()
    body = p.read_bytes()
    meta = json.dumps({"sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body)}).encode()
    return {f"{BASE}/dashboard.duckdb": body, f"{BASE}/latest.json": meta}


class FakeHttp:
    def __init__(self, files):
        self.files, self.calls, self.fail = dict(files), [], False

    def __call__(self, url, max_bytes):
        self.calls.append(url)
        if self.fail:
            raise ConnectionError("down")
        if url not in self.files:
            raise FileNotFoundError(url)
        body = self.files[url]
        assert len(body) <= max_bytes
        return body


@pytest.fixture
def setup(tmp_path):
    http = FakeHttp(make_release(tmp_path, "v1"))
    return http, RemoteDB(BASE, tmp_path / "cache", fetch=http)


def test_first_refresh_downloads_and_extracts_model_report(setup):
    http, r = setup
    st = r.refresh()
    assert st.downloaded and st.error is None and st.build_info["tag"] == "v1"
    assert st.source.db_path.exists() and st.source.name == "real"
    assert json.loads((st.source.reports_dir / "model_status.json").read_text())["tag"] == "v1"


def test_unchanged_release_downloads_only_the_tiny_pointer(setup):
    http, r = setup
    r.refresh()
    http.calls.clear()
    st = r.refresh()
    assert not st.downloaded and http.calls == [f"{BASE}/latest.json"]


def test_new_version_is_downloaded_and_old_one_removed(setup, tmp_path):
    http, r = setup
    first = r.refresh().source.db_path
    http.files.update(make_release(tmp_path, "v2"))
    st = r.refresh()
    assert st.downloaded and st.build_info["tag"] == "v2"
    assert st.source.db_path != first and not first.exists()
    assert len(list(r.cache_dir.glob("dashboard-*.duckdb"))) == 1


def test_corrupt_or_mismatched_download_is_rejected_and_old_copy_kept(setup, tmp_path):
    http, r = setup
    r.refresh()
    new = make_release(tmp_path, "v2")
    new[f"{BASE}/dashboard.duckdb"] = b"x" * 10  # does not match latest.json
    http.files.update(new)
    st = r.refresh()
    assert st.error and st.build_info["tag"] == "v1"


def test_outage_serves_last_good_copy_with_a_message(setup):
    http, r = setup
    r.refresh()
    http.fail = True
    st = r.refresh()
    assert st.error and "last downloaded copy" in st.error and st.build_info["tag"] == "v1"


def test_outage_with_nothing_cached_raises_a_friendly_error(tmp_path):
    http = FakeHttp({})
    http.fail = True
    with pytest.raises(RemoteUnavailable, match="not available yet"):
        RemoteDB(BASE, tmp_path / "c", fetch=http).refresh()


def test_base_url_validation():
    assert base_url_for("owner/Repo.name") == (
        "https://github.com/owner/Repo.name/releases/download/data-latest")
    for bad in (None, "", "no-slash", "a/b/c", "../x/y", "o/r?x=1", "o/r r"):
        with pytest.raises(ConfigError):
            base_url_for(bad)
    with pytest.raises(ConfigError):
        base_url_for(None, "http://evil.example/x")
    assert base_url_for(None, "http://127.0.0.1:8000/x/") == "http://127.0.0.1:8000/x"


def test_cloud_mode_is_opt_in(monkeypatch):
    monkeypatch.delenv("TFL_MODE", raising=False)
    monkeypatch.setenv("TFL_DATA_REPO", "present/in-local-env")  # must not flip local mode
    assert not remote_db.is_cloud_mode()
    monkeypatch.setenv("TFL_MODE", "cloud")
    assert remote_db.is_cloud_mode()


def test_settings_fall_back_to_streamlit_secrets(monkeypatch):
    monkeypatch.setattr(remote_db, "_secrets",
                        lambda: {"TFL_MODE": "cloud", "TFL_DATA_REPO": "o/r"})
    for n in ("TFL_MODE", "TFL_DATA_REPO", "TFL_DATA_BASE_URL"):
        monkeypatch.delenv(n, raising=False)
    assert remote_db.is_cloud_mode()
    assert remote_db.make_remote().base_url.endswith("/o/r/releases/download/data-latest")


def test_factory_hook_replaces_the_network_remote(setup):
    http, r = setup
    remote_db.set_factory(lambda cache_dir: r)
    try:
        assert remote_db.make_remote() is r
    finally:
        remote_db.set_factory(None)


def test_http_fetch_enforces_the_size_cap(monkeypatch):
    import requests

    class R:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def raise_for_status(self):
            pass

        def iter_content(self, n):
            yield b"x" * 600
            yield b"x" * 600

    monkeypatch.setattr(requests, "get", lambda *a, **k: R())
    with pytest.raises(RuntimeError, match="larger"):
        remote_db.http_fetch("https://example.test/x", 1000)
    assert len(remote_db.http_fetch("https://example.test/x", 5000)) == 1200
