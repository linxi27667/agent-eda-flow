<#
.SYNOPSIS
    AgentEDA-Flow one-click environment setup, diagnostics & MCP auto-installer.
.DESCRIPTION
    Checks uv/Python/Node, installs dependencies, runs `agent-eda detect`,
    safely merges the 53-tool MCP server entry into your AI IDE(s) without
    overwriting existing servers, and optionally starts the local Studio UI.
.EXAMPLE
    pwsh -NoProfile -File scripts/setup.ps1
    pwsh -NoProfile -File scripts/setup.ps1 -Client cursor -StartStudio
    pwsh -NoProfile -File scripts/setup.ps1 -DryRun -SkipInstall -Client antigravity
#>
[CmdletBinding()]
param(
    [ValidateSet("all", "antigravity", "cursor", "claude", "codex", "workbuddy", "none")]
    [string]$Client = "all",
    [switch]$StartStudio,
    [switch]$SkipInstall,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$EextPath = Join-Path $RepoRoot "extension\dist\agent-eda-flow-companion-4.0.0.eext"

Write-Host "=== AgentEDA-Flow One-Click Setup ===" -ForegroundColor Cyan
Write-Host "RepoRoot : $RepoRoot"
Write-Host "Client   : $Client"
Write-Host "DryRun   : $($DryRun.IsPresent)"

$uvCmd = Get-Command uv -ErrorAction SilentlyContinue
if (-not $uvCmd) {
    Write-Host "[MISSING] 'uv' was not found in PATH." -ForegroundColor Yellow
    Write-Host "Install uv with: powershell -ExecutionPolicy ByPass -c `"irm https://astral.sh/uv/install.ps1 | iex`""
    Write-Host "Then re-run this script."
    exit 1
}
Write-Host "[OK] uv   : $($uvCmd.Source)"

$nodeCmd = Get-Command node -ErrorAction SilentlyContinue
if ($nodeCmd) {
    Write-Host "[OK] node : $($nodeCmd.Source) ($(node -v))"
} else {
    Write-Host "[WARN] node not found (optional, needed for easyeda-eprj3 gates & extension checks)." -ForegroundColor Yellow
}

Push-Location $RepoRoot
try {
    if (-not $SkipInstall -and -not $DryRun) {
        Write-Host "`n[1/3] Installing Python environment (uv sync --extra dev)..." -ForegroundColor Cyan
        & uv sync --extra dev
        if ($LASTEXITCODE -ne 0) {
            throw "uv sync failed with exit code $LASTEXITCODE"
        }
    } else {
        Write-Host "`n[1/3] Skipping uv sync (-SkipInstall or -DryRun)." -ForegroundColor DarkGray
    }

    Write-Host "`n[2/3] Detecting local EDA toolchain (uv run agent-eda detect)..." -ForegroundColor Cyan
    if ($DryRun) {
        Write-Host "[DRY-RUN] Would run: uv run agent-eda detect"
    } else {
        & uv run agent-eda detect
        if ($LASTEXITCODE -ne 0) {
            Write-Host "[WARN] agent-eda detect exited with code $LASTEXITCODE" -ForegroundColor Yellow
        }
    }

    if ($Client -ne "none") {
        Write-Host "`n[3/3] Configuring MCP client ($Client)..." -ForegroundColor Cyan
        $mcpArgs = @("run", "agent-eda", "mcp-install", "--client", $Client)
        if ($DryRun) {
            $mcpArgs += "--dry-run"
        }
        & uv @mcpArgs
        if ($LASTEXITCODE -ne 0) {
            throw "agent-eda mcp-install failed with exit code $LASTEXITCODE"
        }
    } else {
        Write-Host "`n[3/3] Skipping MCP client setup (-Client none)." -ForegroundColor DarkGray
    }

    Write-Host "`n=== EasyEDA Pro Companion Extension (.eext) ===" -ForegroundColor Cyan
    if (Test-Path $EextPath) {
        Write-Host "[OK] Ready to import: $EextPath"
    } else {
        Write-Host "[INFO] Build anytime with: uv run python scripts/build_extension.py"
    }
    Write-Host "In EasyEDA Pro: 高级(A) -> 扩展管理器(E) -> 导入 -> select the .eext file."

    if ($StartStudio) {
        if ($DryRun) {
            Write-Host "`n[DRY-RUN] Would start local Studio: uv run agent-eda studio"
        } else {
            Write-Host "`nStarting AgentEDA-Flow Studio..." -ForegroundColor Cyan
            & uv run agent-eda studio
        }
    }
}
finally {
    Pop-Location
}
