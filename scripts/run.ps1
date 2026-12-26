$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $PSScriptRoot
$env:PYTHONPATH = Join-Path $projectRoot "src"
$python = Join-Path $projectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $python)) {
    throw "缺少 .venv。请按 README 的“环境准备”创建并复用本机依赖。"
}
& $python -m uvicorn naturestone.api:app --host 127.0.0.1 --port 8000

