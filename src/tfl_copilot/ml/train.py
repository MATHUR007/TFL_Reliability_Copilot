"""Disruption-ONSET risk model: will an open, currently-fine line become disrupted within 60 min?

Honesty features
  * refuses to train below a documented minimum amount of data (see ``MINIMUM``) and writes a
    ``model_status.json`` that says so - the dashboard shows that state instead of a score
  * time-based split (train < validation < test) with a PURGE gap equal to the label horizon, so
    no training label looks into the test period
  * every model is compared with simple baselines on the same untouched test period
  * the model-vs-baseline difference gets a day-block bootstrap interval; "better than the
    baseline" is only claimed if the whole interval is above zero
  * the model is chosen on VALIDATION data; the test set is scored once
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, brier_score_loss, log_loss, roc_auc_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, OrdinalEncoder, StandardScaler

from ..config import DataSource, get_source

HORIZON_MIN = 60


@dataclass(frozen=True)
class Minimum:
    """Documented minimum data. These are engineering judgements, not statistical laws:
    enough weeks to see weekday/weekend and hour-of-day patterns twice, and enough rare
    events in BOTH train and test that a metric is not decided by a handful of rows."""

    days: int = 14
    labelled_examples: int = 5000
    positives_train: int = 100
    positives_test: int = 50
    negatives_test: int = 50


MINIMUM = Minimum()
NUM_FEATURES = ["disrupted_share_60m", "disrupted_share_6h", "disrupted_share_24h"]
CAT_FEATURES = ["line_id", "local_hour", "day_of_week"]
BOOL_FEATURES = ["is_weekend"]
FEATURES = CAT_FEATURES + BOOL_FEATURES + NUM_FEATURES
LABEL = "label_onset_next_60m"


def load_examples(source: DataSource) -> pd.DataFrame:
    if not source.db_path.exists():
        return pd.DataFrame()
    con = duckdb.connect(str(source.db_path), read_only=True)
    try:
        df = con.execute("select * from ml.ml_disruption_examples").df()
    except duckdb.Error:
        return pd.DataFrame()
    finally:
        con.close()
    return df


def check_data(df: pd.DataFrame) -> dict:
    """Facts about the data, independent of any split."""
    labelled = df.dropna(subset=[LABEL]) if len(df) else df
    span_days = 0.0
    if len(labelled):
        span_days = (labelled["polled_at_utc"].max() - labelled["polled_at_utc"].min()
                     ).total_seconds() / 86400
    return {
        "examples": int(len(df)),
        "labelled_examples": int(len(labelled)),
        "positives": int(labelled[LABEL].sum()) if len(labelled) else 0,
        "span_days": round(span_days, 2),
    }


def time_split(df: pd.DataFrame, horizon_min: int = HORIZON_MIN
               ) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, dict]:
    """60/20/20 by TIME, with a purge so labels cannot peek across a boundary."""
    df = df.sort_values("polled_at_utc")
    t0, t1 = df["polled_at_utc"].min(), df["polled_at_utc"].max()
    span = t1 - t0
    b1, b2 = t0 + span * 0.6, t0 + span * 0.8
    purge = timedelta(minutes=horizon_min)
    train = df[df["polled_at_utc"] < b1 - purge]
    val = df[(df["polled_at_utc"] >= b1) & (df["polled_at_utc"] < b2 - purge)]
    test = df[df["polled_at_utc"] >= b2]
    bounds = {"train_end": str(b1 - purge), "val_start": str(b1), "val_end": str(b2 - purge),
              "test_start": str(b2), "purge_minutes": horizon_min}
    return train, val, test, bounds


def _metrics(y: np.ndarray, p: np.ndarray) -> dict:
    p = np.clip(p, 1e-6, 1 - 1e-6)
    return {"roc_auc": float(roc_auc_score(y, p)),
            "pr_auc": float(average_precision_score(y, p)),
            "brier": float(brier_score_loss(y, p)),
            "log_loss": float(log_loss(y, p))}


class HourLineBaseline:
    """Simple baseline: the training-period onset rate for (line, hour, weekend/weekday),
    shrunk toward the overall rate so rarely-seen cells are not overconfident."""

    def __init__(self, strength: float = 20.0):
        self.strength = strength

    def fit(self, df: pd.DataFrame) -> HourLineBaseline:
        self.prior = float(df[LABEL].mean())
        g = df.groupby(["line_id", "local_hour", "is_weekend"])[LABEL].agg(["sum", "count"])
        self.rates = ((g["sum"] + self.strength * self.prior) / (g["count"] + self.strength)
                      ).to_dict()
        return self

    def predict_proba1(self, df: pd.DataFrame) -> np.ndarray:
        keys = zip(df["line_id"], df["local_hour"], df["is_weekend"], strict=True)
        return np.array([self.rates.get(k, self.prior) for k in keys])


def _make_logreg() -> Pipeline:
    pre = ColumnTransformer([
        ("cat", OneHotEncoder(handle_unknown="ignore"), CAT_FEATURES),
        ("num", StandardScaler(), NUM_FEATURES + BOOL_FEATURES),
    ])
    return Pipeline([("pre", pre), ("clf", LogisticRegression(max_iter=500))])


def _make_gbm() -> Pipeline:
    pre = ColumnTransformer([
        ("cat", OrdinalEncoder(
            handle_unknown="use_encoded_value", unknown_value=-1), ["line_id"]),
        ("num", "passthrough", ["local_hour", "day_of_week", "is_weekend", *NUM_FEATURES]),
    ])
    clf = HistGradientBoostingClassifier(max_depth=4, learning_rate=0.08, max_iter=200,
                                         categorical_features=[0], random_state=0)
    return Pipeline([("pre", pre), ("clf", clf)])


def _prep(df: pd.DataFrame) -> pd.DataFrame:
    x = df[FEATURES].copy()
    x["is_weekend"] = x["is_weekend"].astype(int)
    return x


def _block_bootstrap_diff(test: pd.DataFrame, p_model: np.ndarray, p_base: np.ndarray,
                          n_boot: int = 200, seed: int = 0) -> tuple[float, float]:
    """95% interval for PR-AUC(model) - PR-AUC(baseline), resampling whole DAYS."""
    rng = np.random.default_rng(seed)
    days = test["polled_at_utc"].dt.floor("D").to_numpy()
    uniq = np.unique(days)
    y = test[LABEL].to_numpy().astype(int)
    idx_by_day = {d: np.where(days == d)[0] for d in uniq}
    diffs = []
    for _ in range(n_boot):
        pick = rng.choice(uniq, size=len(uniq), replace=True)
        idx = np.concatenate([idx_by_day[d] for d in pick])
        if y[idx].sum() == 0:
            continue
        diffs.append(average_precision_score(y[idx], p_model[idx])
                     - average_precision_score(y[idx], p_base[idx]))
    lo, hi = np.percentile(diffs, [2.5, 97.5])
    return float(lo), float(hi)


def train_and_report(source: DataSource, write: bool = True) -> dict:
    """Run the full procedure and return (and optionally write) the status document."""
    now = datetime.now(UTC).isoformat(timespec="seconds")
    base_doc = {
        "checked_at_utc": now, "source": source.name, "data_label": source.label,
        "horizon_minutes": HORIZON_MIN, "minimum": asdict(MINIMUM),
        "target": f"line becomes disrupted within {HORIZON_MIN} min, given it is open and not "
                  "currently disrupted",
    }
    df = load_examples(source)
    facts = check_data(df)
    reasons = []
    if facts["span_days"] < MINIMUM.days:
        reasons.append(f"only {facts['span_days']:.1f} days of labelled data (need >= "
                       f"{MINIMUM.days})")
    if facts["labelled_examples"] < MINIMUM.labelled_examples:
        reasons.append(f"only {facts['labelled_examples']} labelled examples (need >= "
                       f"{MINIMUM.labelled_examples})")
    doc = {**base_doc, "observed": facts}

    if not reasons:
        labelled = df.dropna(subset=[LABEL]).copy()
        labelled[LABEL] = labelled[LABEL].astype(int)
        train, val, test, bounds = time_split(labelled)
        doc["split"] = {**bounds, "n_train": len(train), "n_val": len(val), "n_test": len(test)}
        pos_tr, pos_te = int(train[LABEL].sum()), int(test[LABEL].sum())
        neg_te = len(test) - pos_te
        doc["observed"].update({"positives_train": pos_tr, "positives_test": pos_te,
                                "negatives_test": neg_te})
        if pos_tr < MINIMUM.positives_train:
            reasons.append(f"only {pos_tr} onset events in the training period (need >= "
                           f"{MINIMUM.positives_train})")
        if pos_te < MINIMUM.positives_test or neg_te < MINIMUM.negatives_test:
            reasons.append(f"test period has {pos_te} positives / {neg_te} negatives (need >= "
                           f"{MINIMUM.positives_test} / {MINIMUM.negatives_test})")

    if reasons:
        doc.update({"status": "insufficient_data", "reasons": reasons,
                    "message": "Not enough data to train a meaningful model. No scores are "
                               "reported because they would be meaningless."})
    else:
        base = HourLineBaseline().fit(train)
        prevalence = float(train[LABEL].mean())
        candidates = {"logistic_regression": _make_logreg(), "gradient_boosting": _make_gbm()}
        val_ap = {}
        for name, pipe in candidates.items():
            pipe.fit(_prep(train), train[LABEL])
            val_ap[name] = float(average_precision_score(
                val[LABEL], pipe.predict_proba(_prep(val))[:, 1]))
        best = max(val_ap, key=val_ap.get)
        y_te = test[LABEL].to_numpy()
        scores = {
            "baseline_prevalence": np.full(len(test), prevalence),
            "baseline_line_hour_rate": base.predict_proba1(test),
            "baseline_recent_disruption_share": test["disrupted_share_60m"].to_numpy(),
        }
        for name, pipe in candidates.items():
            scores[name] = pipe.predict_proba(_prep(test))[:, 1]
        metrics = {k: _metrics(y_te, v) if k != "baseline_recent_disruption_share"
                   else {"roc_auc": float(roc_auc_score(y_te, v + 1e-9)),
                         "pr_auc": float(average_precision_score(y_te, v)),
                         "brier": None, "log_loss": None}
                   for k, v in scores.items()}
        lo, hi = _block_bootstrap_diff(test, scores[best], scores["baseline_line_hour_rate"])
        doc.update({
            "status": "trained",
            "chosen_model": best,
            "chosen_by": "validation PR-AUC",
            "validation_pr_auc": val_ap,
            "test_metrics": metrics,
            "test_positive_rate": float(y_te.mean()),
            "chosen_vs_line_hour_baseline_pr_auc_diff_ci95": [lo, hi],
            "beats_baseline": bool(lo > 0),
            "note": ("SYNTHETIC data - this only demonstrates the pipeline; it is not a finding "
                     "about London." if source.is_synthetic else
                     "Real collected data. Check span and event counts before trusting."),
        })
    if write:
        source.reports_dir.mkdir(parents=True, exist_ok=True)
        (source.reports_dir / "model_status.json").write_text(json.dumps(doc, indent=2))
    return doc


def load_status(source: DataSource) -> dict | None:
    p: Path = source.reports_dir / "model_status.json"
    return json.loads(p.read_text()) if p.exists() else None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tfl-train")
    ap.add_argument("--source", choices=["real", "synthetic"], default="real")
    ns = ap.parse_args(argv)
    src = get_source(ns.source)
    doc = train_and_report(src)
    if src.is_synthetic:
        print("[SYNTHETIC data - pipeline demonstration only]")
    if doc["status"] == "insufficient_data":
        print("REFUSING TO TRAIN - insufficient data:")
        for r in doc["reasons"]:
            print("  -", r)
        return 3
    print(f"chosen model: {doc['chosen_model']}  beats baseline: {doc['beats_baseline']}")
    for k, m in doc["test_metrics"].items():
        print(f"  {k:36s} PR-AUC={m['pr_auc']:.3f} ROC-AUC={m['roc_auc']:.3f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
