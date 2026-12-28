#Requires -Version 5.1
<#
.SYNOPSIS
    Local quality gate for Windows / cross-platform PowerShell.
    Mirrors scripts/check_all.sh and .pre-commit-config.yaml plus the eval gate.
.EXAMPLE
    pwsh ./scripts/check_all.ps1
#>
$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
Push-Location $RepoRoot
try {
    if (Test-Path ".venv/Scripts/python.exe") {
        $Bin = ".venv/Scripts"
    } elseif (Test-Path ".venv/bin/python") {
        $Bin = ".venv/bin"
    } else {
        throw "Virtual environment (.venv) not found. Run: uv pip install -e '.[dev]'"
    }

    $PipelineTimer = [System.Diagnostics.Stopwatch]::StartNew()
    $MaxTotalSeconds = 600

    # Mirror the bash gate: point the eval engine at disposable project/global
    # scopes so it never opens or creates the developer's live memory.
    $EvalRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("agent-memory-eval-" + [System.Guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $EvalRoot -Force | Out-Null

    function Invoke-Step {
        param(
            [Parameter(Mandatory = $true)][string]$Title,
            [Parameter(Mandatory = $true)][scriptblock]$Command
        )
        Write-Host "`n==> $Title" -ForegroundColor Cyan
        $StepTimer = [System.Diagnostics.Stopwatch]::StartNew()
        & $Command
        $StepTimer.Stop()
        if ($LASTEXITCODE -ne 0) {
            throw "Step failed ($LASTEXITCODE): $Title"
        }
        Write-Host ("    [timing] {0}: {1}ms" -f $Title, $StepTimer.ElapsedMilliseconds) -ForegroundColor DarkGray
    }

    Invoke-Step "ruff lint" { & "$Bin/ruff" check src tests benchmarks examples scripts conformance }
    Invoke-Step "ruff format check" { & "$Bin/ruff" format --check src tests benchmarks examples scripts conformance }
    Invoke-Step "mypy --strict" { & "$Bin/mypy" --strict src/agent_memory }
    Invoke-Step "import-linter architecture contracts (lint-imports)" { & "$Bin/lint-imports" }
    Invoke-Step "vulture dead code" { & "$Bin/vulture" src/agent_memory --min-confidence 80 }
    Invoke-Step "deptry dependency check" { & "$Bin/deptry" src }
    Invoke-Step "feature flag census (no dead flags)" { & "$Bin/python" scripts/check_feature_flags.py }
    Invoke-Step "security review (no HIGH findings)" { & "$Bin/python" scripts/security_review.py --output (Join-Path $EvalRoot "security-report.md") }
    Invoke-Step "AGENTS.md freshness / file sizes / tech-debt / DRY" { & "$Bin/python" scripts/validate_docs.py }
    Invoke-Step "requirements.txt sync check" { & "$Bin/python" scripts/sync_requirements.py --check }
    Invoke-Step "release notes & version parity check" { & "$Bin/python" scripts/release.py --check }
    Invoke-Step "generated CLI & MCP docs are current" { & "$Bin/python" scripts/generate_docs.py --check }
    Invoke-Step "pytest (coverage gate >=65% + invariant oracle)" { & "$Bin/python" -m pytest }
    Invoke-Step "memory eval regression gate" {
        $SavedProjectDir = $env:AGENT_MEMORY_PROJECT_DIR
        $SavedGlobalDir = $env:AGENT_MEMORY_GLOBAL_DIR
        try {
            $env:AGENT_MEMORY_PROJECT_DIR = Join-Path $EvalRoot "project/.agent-memory"
            $env:AGENT_MEMORY_GLOBAL_DIR = Join-Path $EvalRoot "global"
            # --quality-only: the recall/precision targets are deterministic, the
            # p95 latency budget is hardware-dependent and is still reported.
            & "$Bin/memory" eval --quality-only --json | Out-Null
        } finally {
            if ($null -eq $SavedProjectDir) {
                Remove-Item Env:AGENT_MEMORY_PROJECT_DIR -ErrorAction SilentlyContinue
            } else {
                $env:AGENT_MEMORY_PROJECT_DIR = $SavedProjectDir
            }
            if ($null -eq $SavedGlobalDir) {
                Remove-Item Env:AGENT_MEMORY_GLOBAL_DIR -ErrorAction SilentlyContinue
            } else {
                $env:AGENT_MEMORY_GLOBAL_DIR = $SavedGlobalDir
            }
        }
    }

    $PipelineTimer.Stop()
    $TotalMs = $PipelineTimer.ElapsedMilliseconds
    $TotalSec = [int][Math]::Floor($PipelineTimer.Elapsed.TotalSeconds)
    Write-Host ("`nAll checks passed in {0}ms ({1}s, budget <= {2}s)." -f $TotalMs, $TotalSec, $MaxTotalSeconds) -ForegroundColor Green
    if ($TotalSec -gt $MaxTotalSeconds) {
        throw "Quality gate exceeded ${MaxTotalSeconds}s budget (${TotalSec}s)."
    }
} finally {
    if ($EvalRoot -and (Test-Path $EvalRoot)) {
        Remove-Item -Recurse -Force $EvalRoot -ErrorAction SilentlyContinue
    }
    Pop-Location
}
