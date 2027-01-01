<#
.SYNOPSIS
    Build a zero-Python portable bundle or single-file executable of AgentEDA-Flow (`agent-eda`).
.DESCRIPTION
    Packages `agent-eda` via PyInstaller using `packaging/pyinstaller_agent_eda.spec`, bundles
    offline LCSC/JLCPCB catalogs, optionally stages the EasyEDA Pro `.eext` companion extension,
    generates a one-click `init-mcp.bat` launcher, and emits SHA-256 checksums.
.EXAMPLE
    pwsh -NoProfile -File packaging/build_portable_bundle.ps1 -DryRun
    pwsh -NoProfile -File packaging/build_portable_bundle.ps1 -Mode onefile -OutDir dist/portable
#>
[CmdletBinding()]
param(
    [ValidateSet("onedir", "onefile")]
    [string]$Mode = "onedir",
    [string]$OutDir = "dist/portable",
    [string]$PythonExe = "",
    [switch]$IncludeExtension,
    [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$SpecFile = Join-Path $RepoRoot "packaging\pyinstaller_agent_eda.spec"
$EntryFile = Join-Path $RepoRoot "packaging\pyinstaller_entry.py"
$DataDir = Join-Path $RepoRoot "src\agent_eda_flow\data"
$ResolvedOutDir = if ([System.IO.Path]::IsPathRooted($OutDir)) { $OutDir } else { Join-Path $RepoRoot $OutDir }

function Resolve-BuildPython {
    param([string]$ExplicitExe, [string]$Root)
    if ($ExplicitExe) {
        if (-not (Test-Path $ExplicitExe)) {
            throw "Specified Python executable not found: $ExplicitExe"
        }
        return (Resolve-Path $ExplicitExe).Path
    }
    $venvPy = Join-Path $Root ".venv\Scripts\python.exe"
    if (Test-Path $venvPy) {
        return $venvPy
    }
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) {
        return $cmd.Source
    }
    return ""
}

Write-Host "=== AgentEDA-Flow Portable Bundle Builder ===" -ForegroundColor Cyan
Write-Host "RepoRoot : $RepoRoot"
Write-Host "Mode     : $Mode"
Write-Host "SpecFile : $SpecFile"
Write-Host "OutDir   : $ResolvedOutDir"
Write-Host "DryRun   : $($DryRun.IsPresent)"

foreach ($req in @($SpecFile, $EntryFile, $DataDir)) {
    if (-not (Test-Path $req)) {
        throw "Required packaging asset missing: $req"
    }
}

$PyBin = Resolve-BuildPython -ExplicitExe $PythonExe -Root $RepoRoot
if ($PyBin) {
    Write-Host "[OK] Python : $PyBin"
} elseif (-not $DryRun) {
    throw "No Python 3.11+ interpreter found. Pass -PythonExe or run 'uv sync' first."
} else {
    Write-Host "[WARN] Python not found in PATH or .venv (continuing DryRun syntax checks)." -ForegroundColor Yellow
}

if ($PyBin) {
    & $PyBin -c "import ast, pathlib; ast.parse(pathlib.Path(r'$SpecFile').read_text(encoding='utf-8')); ast.parse(pathlib.Path(r'$EntryFile').read_text(encoding='utf-8')); print('[OK] PyInstaller spec and entry syntax valid.')"
    if ($LASTEXITCODE -ne 0) {
        throw "Spec/entry Python syntax validation failed."
    }
}

if ($DryRun) {
    Write-Host "[DRY-RUN] Would set AEF_BUNDLE_MODE=$Mode"
    Write-Host "[DRY-RUN] Would execute: $PyBin -m PyInstaller --noconfirm --clean --distpath `"$ResolvedOutDir`" --workpath `"$ResolvedOutDir\_build`" `"$SpecFile`""
    if ($IncludeExtension) {
        Write-Host "[DRY-RUN] Would copy extension/dist/*.eext into `"$ResolvedOutDir`""
    }
    Write-Host "[DRY-RUN] Would generate init-mcp.bat and SHA256SUMS.txt in `"$ResolvedOutDir`""
    Write-Host "[DRY-RUN] Validation passed cleanly." -ForegroundColor Green
    exit 0
}

& $PyBin -c "import PyInstaller" 2>$null
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller is not installed in '$PyBin'. Install with: uv pip install pyinstaller (or pip install pyinstaller)."
}

New-Item -ItemType Directory -Force -Path $ResolvedOutDir | Out-Null
$WorkDir = Join-Path $ResolvedOutDir "_build"

$prevMode = $env:AEF_BUNDLE_MODE
$env:AEF_BUNDLE_MODE = $Mode
Push-Location $RepoRoot
try {
    & $PyBin -m PyInstaller --noconfirm --clean --distpath $ResolvedOutDir --workpath $WorkDir $SpecFile
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller build failed with exit code $LASTEXITCODE"
    }

    $LicenseFile = Join-Path $RepoRoot "LICENSE"
    if (Test-Path $LicenseFile) {
        Copy-Item -Force $LicenseFile (Join-Path $ResolvedOutDir "LICENSE")
    }

    if ($IncludeExtension) {
        $ExtDist = Join-Path $RepoRoot "extension\dist"
        if (Test-Path $ExtDist) {
            Get-ChildItem -Path $ExtDist -Filter "*.eext" -File | ForEach-Object {
                Copy-Item -Force $_.FullName (Join-Path $ResolvedOutDir $_.Name)
            }
        }
    }

    $ExeRel = if ($Mode -eq "onefile") { "agent-eda.exe" } else { "agent-eda\agent-eda.exe" }
    $BatContent = @"
@echo off
setlocal
"%~dp0$ExeRel" init-mcp --client all %*
"@
    Set-Content -Path (Join-Path $ResolvedOutDir "init-mcp.bat") -Value $BatContent -Encoding ASCII

    $HashLines = Get-ChildItem -Path $ResolvedOutDir -Recurse -File |
        Where-Object { $_.FullName -notlike "*\_build\*" -and $_.Name -ne "SHA256SUMS.txt" } |
        Sort-Object FullName |
        ForEach-Object {
            $h = (Get-FileHash -Path $_.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
            $rel = [System.IO.Path]::GetRelativePath($ResolvedOutDir, $_.FullName).Replace("\", "/")
            "$h  $rel"
        }
    Set-Content -Path (Join-Path $ResolvedOutDir "SHA256SUMS.txt") -Value ($HashLines -join "`n") -Encoding UTF8
    Write-Host "[OK] Portable bundle ready in: $ResolvedOutDir" -ForegroundColor Green
}
finally {
    if ($null -eq $prevMode) {
        Remove-Item Env:AEF_BUNDLE_MODE -ErrorAction SilentlyContinue
    } else {
        $env:AEF_BUNDLE_MODE = $prevMode
    }
    Pop-Location
}
