$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

if (-not $env:AIGC_INIT_PASSWORD) {
    $env:AIGC_INIT_PASSWORD = "dev-local-pass-2026"
}
if (-not $env:AIGC_DEFAULT_PROVIDER) {
    $env:AIGC_DEFAULT_PROVIDER = "mock"
}

Write-Host "Starting AIGC Workbench on http://127.0.0.1:8080 (admin / $env:AIGC_INIT_PASSWORD)"
python -m backend.app --host 127.0.0.1 --port 8080 --with-worker
