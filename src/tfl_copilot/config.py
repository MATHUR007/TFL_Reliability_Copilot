"""Central configuration: paths, data sources and environment variables.

Two completely separate "worlds" exist on disk and must never be mixed:

* ``real``       - data the collector gathered from the live TfL API.
* ``synthetic``  - deterministic, computer-generated data used for tests, the eval
                   fixture and the demo dashboard. It is *never* a finding.

Each world has its own raw directory, its own DuckDB file and its own reports directory.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[2]
DBT_DIR = REPO_ROOT / "dbt_project"

# Load .env once, without overriding variables that are already set in the shell.
load_dotenv(REPO_ROOT / ".env", override=False)

# Lines polled by the collector: all Tube lines + Elizabeth line + DLR + Overground lines.
MODES = ("tube", "dlr", "elizabeth-line", "overground")

# Collector cadence. dbt uses the same numbers to decide what counts as a "gap".
DEFAULT_POLL_INTERVAL_S = 300
MIN_POLL_INTERVAL_S = 60  # refuse to hammer the API
EXPECTED_POLL_MINUTES = 5
MAX_GAP_MINUTES = 15  # a poll "covers" at most this many minutes after it was taken

# LLM for the agent: Groq, which has a free tier. Model chosen from Groq's docs on 2026-12-21:
# `openai/gpt-oss-120b` is a *production* model, supports JSON-schema structured outputs
# (strict mode) and reasoning_effort, and Groq's deprecation page names it as the replacement
# for the retired Llama 3.3 70B. Override with GROQ_MODEL in .env (e.g. openai/gpt-oss-20b).
DEFAULT_MODEL = "openai/gpt-oss-120b"
# LIST prices in USD per million tokens (input, output) from console.groq.com/docs/models
# (2026-12-21). On the free tier you are NOT charged: reports label this figure
# "list-price equivalent" - what the same tokens would cost on the paid plan.
PRICE_PER_MTOK = {"openai/gpt-oss-120b": (0.33, 0.71), "openai/gpt-oss-20b": (0.17, 0.36)}
# Documented free-tier ceilings for gpt-oss-120b (console.groq.com/docs/rate-limits):
# 10 requests/min, 100 requests/day, 8,000 tokens/min, 200,000 tokens/day. Your own limits are
# on https://console.groq.com/settings/limits - override with GROQ_RPM / GROQ_TPM.
DEFAULT_RPM = 10
DEFAULT_TPM = 8000


@dataclass(frozen=True)
class DataSource:
    """Where one "world" of data lives."""

    name: str  # "real" | "synthetic"
    raw_dir: Path
    db_path: Path
    reports_dir: Path

    @property
    def is_synthetic(self) -> bool:
        return self.name == "synthetic"

    @property
    def label(self) -> str:
        return "SYNTHETIC DEMO DATA" if self.is_synthetic else "REAL TfL DATA"


def get_source(name: str | None = None) -> DataSource:
    """Return the DataSource for ``name`` (default: env TFL_DATA_SOURCE or ``real``)."""
    name = (name or os.environ.get("TFL_DATA_SOURCE") or "real").lower()
    if name == "real":
        base = Path(os.environ.get("TFL_DATA_DIR", REPO_ROOT / "data"))
        return DataSource("real", base / "raw", base / "warehouse" / "tfl_real.duckdb",
                          REPO_ROOT / "reports" / "real")
    if name == "synthetic":
        base = Path(os.environ.get("TFL_SYNTH_DIR", REPO_ROOT / "data_synthetic"))
        return DataSource("synthetic", base / "raw", base / "warehouse" / "tfl_synthetic.duckdb",
                          REPO_ROOT / "reports" / "synthetic")
    raise ValueError(f"Unknown data source {name!r}; expected 'real' or 'synthetic'")


def tfl_app_key() -> str | None:
    """Optional TfL app key. Never logged or written to disk."""
    return os.environ.get("TFL_APP_KEY") or None


def groq_api_key() -> str | None:
    """Groq API key from the environment / .env. Never logged or written to disk."""
    return os.environ.get("GROQ_API_KEY") or None


def groq_model() -> str:
    return os.environ.get("GROQ_MODEL") or DEFAULT_MODEL
