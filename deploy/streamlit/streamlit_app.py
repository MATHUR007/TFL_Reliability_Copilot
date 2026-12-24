"""Streamlit Community Cloud entrypoint.

Why this file exists: Community Cloud installs dependencies from the first dependency file it
finds, looking next to the entrypoint BEFORE the repository root. The root has ``uv.lock`` (the
full development stack: dbt, scikit-learn...), which the live app does not need. Putting the
entrypoint in this folder, with its own small ``requirements.txt``, makes the cloud install only
what the dashboard imports.

Set ``TFL_MODE = "cloud"`` in the app's secrets (see .streamlit/secrets.toml.example).
"""

import runpy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
runpy.run_path(str(ROOT / "src" / "tfl_copilot" / "dashboard" / "app.py"), run_name="__main__")
