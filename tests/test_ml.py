import json
from datetime import timedelta

import pandas as pd

from tfl_copilot.config import DataSource
from tfl_copilot.ml import train as T


def test_refuses_when_no_data(tmp_path):
    src = DataSource("real", tmp_path / "raw", tmp_path / "missing.duckdb", tmp_path / "rep")
    doc = T.train_and_report(src)
    assert doc["status"] == "insufficient_data" and doc["reasons"]
    assert "test_metrics" not in doc  # no meaningless scores
    saved = json.loads((tmp_path / "rep" / "model_status.json").read_text())
    assert saved["status"] == "insufficient_data"
    assert saved["minimum"]["days"] == 14


def test_refuses_on_small_slice_of_real_shaped_data(synth, monkeypatch):
    full = T.load_examples(synth)
    small = full[full["polled_at_utc"] < full["polled_at_utc"].min() + timedelta(days=3)]
    monkeypatch.setattr(T, "load_examples", lambda s: small)
    doc = T.train_and_report(synth, write=False)
    assert doc["status"] == "insufficient_data"
    assert any("days" in r for r in doc["reasons"])


def test_time_split_has_purge_and_no_overlap(synth):
    df = T.load_examples(synth).dropna(subset=[T.LABEL])
    train, val, test, b = T.time_split(df)
    assert train["polled_at_utc"].max() + timedelta(minutes=60) <= val["polled_at_utc"].min()
    assert val["polled_at_utc"].max() + timedelta(minutes=60) <= test["polled_at_utc"].min()
    assert len(train) + len(val) + len(test) < len(df)  # purged rows were dropped
    assert not set(train.index) & set(test.index)


def test_labels_only_look_forward_features_only_look_back(synth):
    """Recompute one row's label/feature from the status series with plain pandas."""
    import duckdb

    con = duckdb.connect(str(synth.db_path), read_only=True)
    s = con.execute("select polled_at_utc, is_disrupted from intermediate.int_line_poll_intervals "
                    "where line_id = 'northern' order by 1").df()
    ex = con.execute("select * from ml.ml_disruption_examples where line_id = 'northern' "
                     "and label_onset_next_60m is not null order by polled_at_utc").df()
    con.close()
    row = ex.iloc[len(ex) // 2]
    t = row["polled_at_utc"]
    fut = s[(s["polled_at_utc"] > t) & (s["polled_at_utc"] <= t + pd.Timedelta(minutes=60))]
    past = s[(s["polled_at_utc"] >= t - pd.Timedelta(minutes=60)) & (s["polled_at_utc"] <= t)]
    assert int(fut["is_disrupted"].max()) == int(row["label_onset_next_60m"])
    assert past["is_disrupted"].mean() == row["disrupted_share_60m"]


def test_full_synthetic_run_trains_and_compares_with_baselines(synth):
    doc = T.train_and_report(synth, write=False)
    assert doc["status"] == "trained"
    assert "SYNTHETIC" in doc["data_label"]
    m = doc["test_metrics"]
    assert {"baseline_prevalence", "baseline_line_hour_rate", doc["chosen_model"]} <= set(m)
    assert abs(m["baseline_prevalence"]["roc_auc"] - 0.5) < 1e-6
    lo, hi = doc["chosen_vs_line_hour_baseline_pr_auc_diff_ci95"]
    assert lo <= hi and doc["beats_baseline"] == (lo > 0)
    assert doc["chosen_by"] == "validation PR-AUC"
