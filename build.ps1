param(
    [switch]$Portable,
    [switch]$SkipInstall
)

$ErrorActionPreference = "Stop"
$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ProjectDir

$Python = if (Test-Path "$ProjectDir\.venv\Scripts\python.exe") {
    "$ProjectDir\.venv\Scripts\python.exe"
} else {
    "python"
}

if (-not $SkipInstall) {
    & $Python -m pip install -r requirements-dev.txt
    if ($LASTEXITCODE -ne 0) { throw "Dependency installation failed." }
}

& $Python make_icon.py
if ($LASTEXITCODE -ne 0) { throw "Icon generation failed." }

$env:INVOICEPRINTER_BUILD_MODE = if ($Portable) { "onedir" } else { "onefile" }
try {
    & $Python -m PyInstaller --noconfirm --clean InvoicePrinter.spec
    if ($LASTEXITCODE -ne 0) { throw "EXE build failed. Close InvoicePrinter.exe and try again." }
} finally {
    Remove-Item Env:INVOICEPRINTER_BUILD_MODE -ErrorAction SilentlyContinue
}

Write-Host ""
if ($Portable) {
    Write-Host "Build complete (portable onedir): $ProjectDir\dist\InvoicePrinter-portable\InvoicePrinter.exe"
} else {
    Write-Host "Build complete (onefile): $ProjectDir\dist\InvoicePrinter.exe"
}
