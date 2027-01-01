<#
.SYNOPSIS
    AgentEDA-Flow one-line environment setup, diagnostics & 47-tool MCP auto-installer (Windows).
.DESCRIPTION
    Supports both local repo execution and remote `irm ... | iex` bootstrap:
    - Prefers `uv` and automatically falls back to `pip` (Python >= 3.11) if `uv` is unavailable.
    - Installs dependencies, verifies local EDA toolchain via `agent-eda detect`.
    - Safely merges the 47-tool stdio MCP server entry into supported AI IDEs without overwriting existing servers.
    - Prints the direct v4.0.0 `.eext` EasyEDA Pro Companion Extension download link.
.EXAMPLE
    irm https://raw.githubusercontent.com/linxi27667/agent-eda-flow/main/scripts/setup.ps1 | iex
    pwsh -NoProfile -File scripts/setup.ps1 -Client cursor
    pwsh -NoProfile -File scripts/setup.ps1 -DryRun -SkipInstall -Client antigravity
#>
[CmdletBinding()]
param(
    [ValidateSet("all", "antigravity", "cursor", "claude", "codex", "workbuddy", "none")]
    [string]$Client = "all",
    [string]$InstallDir = "",
    [switch]$StartStudio,
    [switch]$SkipInstall,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$RepoUrl = "https://github.com/linxi27667/agent-eda-flow.git"
$ReleaseEextUrl = "https://github.com/linxi27667/agent-eda-flow/releases/download/v4.0.0/agent-eda-flow-companion-4.0.0.eext"

function Resolve-RepoRoot {
    param([string]$RequestedDir)
    if ($PSScriptRoot) {
        $candidate = (Resolve-Path (Join-Path $PSScriptRoot "..") -ErrorAction SilentlyContinue)
        if ($candidate -and (Test-Path (Join-Path $candidate.Path "pyproject.toml"))) {
            return $candidate.Path
        }
    }
    $cwdPyproject = Join-Path (Get-Location).Path "pyproject.toml"
    if ((Test-Path $cwdPyproject) -and ((Get-Content $cwdPyproject -Raw) -match 'name\s*=\s*"agent-eda-flow"')) {
        return (Get-Location).Path
    }
    $target = if ($RequestedDir) { $RequestedDir } else { Join-Path (Get-Location).Path "agent-eda-flow" }
    if (Test-Path (Join-Path $target "pyproject.toml")) {
        return (Resolve-Path $target).Path
    }
    if ($DryRun) {
        Write-Host "[DRY-RUN] Would clone $RepoUrl into $target"
        return $target
    }
    $gitCmd = Get-Command git -ErrorAction SilentlyContinue
    if (-not $gitCmd) {
        throw "git is required to bootstrap agent-eda-flow outside an existing clone. Install Git or clone manually: git clone $RepoUrl"
    }
    Write-Host "[BOOTSTRAP] Cloning $RepoUrl -> $target ..." -ForegroundColor Cyan
    & git clone --depth 1 $RepoUrl $target
    if ($LASTEXITCODE -ne 0) {
        throw "git clone failed with exit code $LASTEXITCODE"
    }
    return (Resolve-Path $target).Path
}

function Find-Python311 {
    foreach ($candidate in @("python", "py")) {
        $cmd = Get-Command $candidate -ErrorAction SilentlyContinue
        if (-not $cmd) { continue }
        $argsList = if ($candidate -eq "py") { @("-3", "-c", "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}')") } else { @("-c", "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}')") }
        try {
            $ver = (& $cmd.Source @argsList 2>$null | Select-Object -First 1).Trim()
            if ($ver -match '^(\d+)\.(\d+)$') {
                $maj = [int]$Matches[1]; $min = [int]$Matches[2]
                if ($maj -gt 3 -or ($maj -eq 3 -and $min -ge 11)) {
                    return @{ Exe = $cmd.Source; Prefix = $(if ($candidate -eq "py") { @("-3") } else { @() }); Version = $ver }
                }
            }
        } catch {
            continue
        }
    }
    return $null
}

$RepoRoot = Resolve-RepoRoot -RequestedDir $InstallDir
$EextPath = Join-Path $RepoRoot "extension\dist\agent-eda-flow-companion-4.0.0.eext"

Write-Host "=== AgentEDA-Flow v4.0.0 One-Click Setup (47 MCP Tools) ===" -ForegroundColor Cyan
Write-Host "RepoRoot : $RepoRoot"
Write-Host "Client   : $Client"
Write-Host "DryRun   : $($DryRun.IsPresent)"

$uvCmd = Get-Command uv -ErrorAction SilentlyContinue
$useUv = $null -ne $uvCmd
$pyInfo = $null
if ($useUv) {
    Write-Host "[OK] uv     : $($uvCmd.Source)"
} else {
    $pyInfo = Find-Python311
    if (-not $pyInfo) {
        Write-Host "[MISSING] Neither 'uv' nor Python >= 3.11 was found in PATH." -ForegroundColor Yellow
        Write-Host "Recommended: install uv -> powershell -ExecutionPolicy ByPass -c `"irm https://astral.sh/uv/install.ps1 | iex`""
        exit 1
    }
    Write-Host "[OK] python : $($pyInfo.Exe) (v$($pyInfo.Version)) [pip fallback mode]" -ForegroundColor Yellow
}

$nodeCmd = Get-Command node -ErrorAction SilentlyContinue
if ($nodeCmd) {
    Write-Host "[OK] node   : $($nodeCmd.Source) ($(node -v))"
} else {
    Write-Host "[WARN] node not found (optional; needed for vendored easyeda-eprj3 gates & extension checks)." -ForegroundColor Yellow
}

function Invoke-AgentEda {
    param([string[]]$CliArgs)
    if ($useUv) {
        & uv run agent-eda @CliArgs
    } else {
        $venvExe = Join-Path $RepoRoot ".venv\Scripts\agent-eda.exe"
        if (Test-Path $venvExe) {
            & $venvExe @CliArgs
        } else {
            & $pyInfo.Exe @($pyInfo.Prefix + @("-m", "agent_eda_flow.cli") + $CliArgs)
        }
    }
}

Push-Location $RepoRoot
try {
    if (-not $SkipInstall -and -not $DryRun) {
        if ($useUv) {
            Write-Host "`n[1/3] Installing environment via uv (uv sync --extra dev)..." -ForegroundColor Cyan
            & uv sync --extra dev
            if ($LASTEXITCODE -ne 0) { throw "uv sync failed with exit code $LASTEXITCODE" }
        } else {
            Write-Host "`n[1/3] Installing environment via pip fallback (.venv + pip install -e '.[dev]')..." -ForegroundColor Cyan
            $venvDir = Join-Path $RepoRoot ".venv"
            if (-not (Test-Path $venvDir)) {
                & $pyInfo.Exe @($pyInfo.Prefix + @("-m", "venv", $venvDir))
                if ($LASTEXITCODE -ne 0) { throw "venv creation failed with exit code $LASTEXITCODE" }
            }
            $venvPy = Join-Path $venvDir "Scripts\python.exe"
            & $venvPy -m pip install --upgrade pip
            & $venvPy -m pip install -e ".[dev]"
            if ($LASTEXITCODE -ne 0) { throw "pip install failed with exit code $LASTEXITCODE" }
        }
    } else {
        Write-Host "`n[1/3] Skipping dependency install (-SkipInstall or -DryRun)." -ForegroundColor DarkGray
    }

    Write-Host "`n[2/3] Detecting local EDA toolchain (agent-eda detect)..." -ForegroundColor Cyan
    if ($DryRun) {
        Write-Host "[DRY-RUN] Would run: agent-eda detect"
    } else {
        Invoke-AgentEda -CliArgs @("detect")
        if ($LASTEXITCODE -ne 0) {
            Write-Host "[WARN] agent-eda detect exited with code $LASTEXITCODE" -ForegroundColor Yellow
        }
    }

    if ($Client -ne "none") {
        Write-Host "`n[3/3] Configuring 47-tool MCP client ($Client)..." -ForegroundColor Cyan
        $mcpArgs = @("mcp-install", "--client", $Client)
        if ($DryRun) {
            $mcpArgs += "--dry-run"
            Write-Host "[DRY-RUN] Running: agent-eda $($mcpArgs -join ' ')"
        }
        Invoke-AgentEda -CliArgs $mcpArgs
        if ($LASTEXITCODE -ne 0) {
            throw "agent-eda mcp-install failed with exit code $LASTEXITCODE"
        }
    } else {
        Write-Host "`n[3/3] Skipping MCP client setup (-Client none)." -ForegroundColor DarkGray
    }

    Write-Host "`n=== EasyEDA Pro Companion Extension (.eext v4.0.0) ===" -ForegroundColor Cyan
    Write-Host "Direct Release URL : $ReleaseEextUrl"
    if (Test-Path $EextPath) {
        Write-Host "[OK] Local build   : $EextPath"
    } else {
        Write-Host "[INFO] Build local : uv run python scripts/build_extension.py"
    }
    Write-Host "Import in EasyEDA Pro: 高级(A) -> 扩展管理器(E) -> 导入 -> select .eext"
    Write-Host "Add AI Skill (optional): npx skills add linxi27667/agent-eda-flow"

    if ($StartStudio) {
        if ($DryRun) {
            Write-Host "`n[DRY-RUN] Would start local Studio: agent-eda studio"
        } else {
            Write-Host "`nStarting AgentEDA-Flow Studio..." -ForegroundColor Cyan
            Invoke-AgentEda -CliArgs @("studio")
        }
    }
}
finally {
    Pop-Location
}
