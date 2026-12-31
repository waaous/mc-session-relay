param(
    [switch]$SkipTests,
    [switch]$NoClean,
    [switch]$Installer
)

# ASCII-only on purpose: Windows PowerShell 5.1 misreads BOM-less UTF-8 scripts.
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    throw "Missing .venv. Create it and install requirements-dev.txt first."
}

if (-not $SkipTests) {
    & $python -m pytest -q
    if ($LASTEXITCODE -ne 0) { throw "Tests failed; packaging aborted." }
}

$icon = Join-Path $PSScriptRoot "assets\app.ico"
if (-not (Test-Path $icon)) {
    throw "Missing assets\app.ico. Run tools/generate_icon.py first."
}

$arguments = @(
    "-m", "PyInstaller",
    "--noconfirm",
    "--onefile",
    "--windowed",
    "--name", "MCSessionRelay",
    "--icon", "assets\app.ico",
    "--add-data", "assets\app.ico;assets",
    "--version-file", "version_info.txt",
    "main.py"
)
if (-not $NoClean) {
    $arguments = @("-m", "PyInstaller", "--clean") + $arguments[2..($arguments.Length - 1)]
}

& $python @arguments
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed." }

Write-Host ""
Write-Host "Built: $(Join-Path $PSScriptRoot 'dist\MCSessionRelay.exe')"

if ($Installer) {
    & (Join-Path $PSScriptRoot "build-installer.ps1") -SkipTests
    if ($LASTEXITCODE -ne 0 -and $null -ne $LASTEXITCODE) { throw "Installer build failed." }
}
