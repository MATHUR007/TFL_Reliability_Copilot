"""Smoke-test the Streamlit app headlessly with Streamlit's AppTest (no browser needed).

    uv run python scripts/check_dashboard.py synthetic
    uv run python scripts/check_dashboard.py real

Exits non-zero if any page raises an exception.
"""

import os
import sys
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "src" / "tfl_copilot" / "dashboard" / "app.py"


def main(source: str) -> int:
    os.environ["TFL_DATA_SOURCE"] = source
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_file(str(APP), default_timeout=180).run()
    print(f"source={source}")
    print("exceptions:", [str(e.value)[:300] for e in at.exception])
    print("st.error  :", [e.value[:150] for e in at.error])
    print("st.warning:", [w.value[:150] for w in at.warning])
    print("tabs:", len(at.tabs), "| altair charts:", len(at.get("vega_lite_chart")),
          "| dataframes:", len(at.dataframe))
    return 1 if at.exception else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "synthetic"))
