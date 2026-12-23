param(
    [switch]$SkipTests,
    [string]$Python,
    [switch]$Frontend
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$python = $Python
if (-not $python) {
    $python = Join-Path $root ".venv\Scripts\python.exe"
}
if (-not (Test-Path -LiteralPath $python) -and $python -ne "python") {
    $python = "python"
}

function Invoke-CheckedPython {
    & $python @args
    if ($LASTEXITCODE -ne 0) {
        throw "Python check failed with exit code $LASTEXITCODE ($args)"
    }
}

Invoke-CheckedPython --version
$compileTargets = @(
    "apps",
    "config",
    "core",
    "database",
    "dev_bootstrap",
    "runtime",
    "scripts",
    "skills",
    "tests",
    "trading_core",
    "utils",
    "main.py",
    "dev_up.py",
    "merge.py"
) | Where-Object { Test-Path -LiteralPath (Join-Path $root $_) }
Invoke-CheckedPython -m compileall -q @compileTargets
Invoke-CheckedPython -m ruff check .
Invoke-CheckedPython scripts/check_complexity_governance.py --fail-on-critical
Invoke-CheckedPython scripts/check_cognitive_coherence.py --fail-on-critical
Invoke-CheckedPython scripts/check_core_contracts.py --fail-on-critical
Invoke-CheckedPython scripts/check_subsystem_constitution.py --fail-on-critical
Invoke-CheckedPython scripts/check_year34_readiness.py --fail-below 90

if (-not $SkipTests) {
    Invoke-CheckedPython -m pytest -q
    if ($Frontend) {
        & npm.cmd --prefix frontend test
        if ($LASTEXITCODE -ne 0) {
            throw "Frontend tests failed with exit code $LASTEXITCODE"
        }
    }
}

Write-Host "Quality gate passed."
