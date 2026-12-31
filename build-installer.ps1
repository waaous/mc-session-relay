param(
    [switch]$SkipTests,
    [string]$AppExe = ""
)

# ASCII-only on purpose: Windows PowerShell 5.1 misreads BOM-less UTF-8 scripts.
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    throw "Missing .venv. Create it and install requirements-dev.txt first."
}

if ($AppExe) {
    $appExe = (Resolve-Path -LiteralPath $AppExe).Path
} else {
    $appExe = Join-Path $PSScriptRoot "dist\MCSessionRelay.exe"
    if (-not (Test-Path $appExe)) {
        throw "Missing dist\MCSessionRelay.exe. Run .\build.ps1 first."
    }
}

if (-not $SkipTests) {
    & $python -m pytest -q
    if ($LASTEXITCODE -ne 0) { throw "Tests failed; installer build aborted." }
}

$isccCandidates = @(
    $env:ISCC,
    (Join-Path $env:LOCALAPPDATA "Programs\InnoSetup6\ISCC.exe"),
    (Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe"),
    "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
    "C:\Program Files\Inno Setup 6\ISCC.exe"
) | Where-Object { $_ -and (Test-Path $_) }

$iscc = $isccCandidates | Select-Object -First 1
if (-not $iscc) {
    $cmd = Get-Command iscc.exe -ErrorAction SilentlyContinue
    if ($cmd) { $iscc = $cmd.Source }
}
if (-not $iscc) {
    throw "Inno Setup 6 compiler (ISCC.exe) was not found. Install Inno Setup 6.5+ first, or set the ISCC environment variable to its full path."
}

$version = (& $python -c "import mc_relay; print(mc_relay.APP_VERSION)").Trim()
if (-not $version) { throw "Unable to read application version." }

$ErrorActionPreference = "Continue"
if ($AppExe) {
    & $iscc "/DMyAppVersion=$version" "/DMySourceExe=$appExe" "installer\MCSessionRelay.iss"
} else {
    & $iscc "/DMyAppVersion=$version" "installer\MCSessionRelay.iss"
}
$isccExit = $LASTEXITCODE
$ErrorActionPreference = "Stop"
if ($isccExit -ne 0) { throw "Inno Setup compilation failed." }

$setup = Join-Path $PSScriptRoot "dist\MCSessionRelay-Setup-$version.exe"
if (-not (Test-Path $setup)) { throw "Installer output was not created: $setup" }

Write-Host ""
Write-Host "Built installer: $setup"
