# Starts the collector loop in THIS window (Ctrl+C to stop). One poll every 5 minutes.
#   powershell -ExecutionPolicy Bypass -File scripts\start_collector.ps1
Set-Location (Split-Path -Parent $PSScriptRoot)
uv run python -m tfl_copilot.collector --loop -v
