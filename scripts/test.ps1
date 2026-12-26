$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $PSScriptRoot
$env:PYTHONPATH = Join-Path $projectRoot "src"
& (Join-Path $projectRoot ".venv\Scripts\python.exe") -m pytest -q

