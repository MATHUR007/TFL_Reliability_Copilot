# Opens the dashboard at http://localhost:8501 (Ctrl+C to stop).
#   powershell -ExecutionPolicy Bypass -File scripts\run_dashboard.ps1
Set-Location (Split-Path -Parent $PSScriptRoot)
uv run streamlit run src/tfl_copilot/dashboard/app.py
