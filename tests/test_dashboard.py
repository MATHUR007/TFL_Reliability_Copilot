from pathlib import Path

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from tfl_copilot.dashboard import charts, data

APP = str(Path(__file__).resolve().parents[1] / "src/tfl_copilot/dashboard/app.py")


def test_synthetic_dashboard_renders_without_exceptions(synth, monkeypatch):
    monkeypatch.setenv("TFL_DATA_SOURCE", "synthetic")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    at = AppTest.from_file(APP, default_timeout=180).run()
    assert not at.exception, [e.value for e in at.exception]
    html = " ".join(m.value for m in at.markdown)
    assert "SYNTHETIC DEMO DATA" in html  # banner is always visible
    assert "Ask a question" in html
    assert any("GROQ_API_KEY" in m.value for m in at.markdown)  # clear no-key message
    assert len(at.get("vega_lite_chart")) >= 5
    assert len(at.tabs) == 5


def test_real_source_without_database_shows_instructions_not_a_crash(tmp_path, monkeypatch):
    monkeypatch.setenv("TFL_DATA_SOURCE", "real")
    monkeypatch.setenv("TFL_DATA_DIR", str(tmp_path / "nothing"))
    at = AppTest.from_file(APP, default_timeout=60).run()
    assert not at.exception
    assert any("No real warehouse" in w.value for w in at.warning)


def test_chart_builders_produce_valid_specs(synth):
    db = str(synth.db_path)
    lo, hi = data.date_bounds(db)
    by = data.reliability_by_line(db, lo, hi, "All days")
    order = by["line_name"].tolist()
    specs = [
        charts.bars_by_line(by),
        charts.heatmap(data.reliability_heatmap(db, lo, hi, "Weekends"), order),
        charts.trend(data.daily_trend(db, "northern", lo, hi, "All days"), "Northern"),
        charts.coverage_bars(data.coverage_daily(db)),
        charts.service_line(data.service_by_hour(db, "northern", lo, hi)),
        charts.events_timeline(data.events(db, lo, hi, 50)),
    ]
    for c in specs:
        assert c.to_dict()["$schema"].startswith("https://vega.github.io")


def test_heatmap_marks_closed_hours_as_gray_not_zero(synth):
    db = str(synth.db_path)
    lo, hi = data.date_bounds(db)
    hm = data.reliability_heatmap(db, lo, hi, "All days")
    night = hm[hm["local_hour"] == 2]
    assert night["pct_disrupted"].isna().all()  # closed -> NaN (rendered gray), never 0


def test_origin_guard_reads_stamp(synth):
    assert data.data_origin(str(synth.db_path)) == "synthetic"
    assert data.data_origin("does-not-exist.duckdb") is None


@pytest.mark.parametrize("daytype", ["All days", "Weekdays", "Weekends"])
def test_filters_return_consistent_slices(synth, daytype):
    db = str(synth.db_path)
    lo, hi = data.date_bounds(db)
    df = data.reliability_by_line(db, lo, hi, daytype)
    assert isinstance(df, pd.DataFrame) and len(df) == 19
