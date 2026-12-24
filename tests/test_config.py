from tfl_copilot.config import get_source


def test_real_and_synthetic_worlds_never_share_a_path():
    r, s = get_source("real"), get_source("synthetic")
    assert r.raw_dir != s.raw_dir and r.db_path != s.db_path and r.reports_dir != s.reports_dir
    assert "synthetic" in str(s.db_path) and "synthetic" not in str(r.db_path)
    assert s.is_synthetic and not r.is_synthetic
    assert "SYNTHETIC" in s.label


def test_env_selects_source(monkeypatch):
    monkeypatch.setenv("TFL_DATA_SOURCE", "synthetic")
    assert get_source().is_synthetic
