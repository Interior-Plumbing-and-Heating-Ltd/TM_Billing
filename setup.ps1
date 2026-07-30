# IPH T&M Billing — one-time setup.
# Creates a local virtual environment OUTSIDE OneDrive (so thousands of package
# files don't sync), installs dependencies, and seeds the demo project.

$ErrorActionPreference = "Stop"
$AppDir = $PSScriptRoot
$VenvDir = Join-Path $env:USERPROFILE "tm-billing-venv"

Write-Host "IPH T&M Billing setup" -ForegroundColor Cyan
Write-Host "App:  $AppDir"
Write-Host "Venv: $VenvDir"

if (-not (Test-Path $VenvDir)) {
    Write-Host "Creating virtual environment..." -ForegroundColor Yellow
    python -m venv $VenvDir
}

$py = Join-Path $VenvDir "Scripts\python.exe"
& $py -m pip install --upgrade pip | Out-Null
Write-Host "Installing dependencies..." -ForegroundColor Yellow
& $py -m pip install -r (Join-Path $AppDir "requirements.txt")

Write-Host "Seeding database + demo project..." -ForegroundColor Yellow
Push-Location $AppDir
& $py -m app.seed
Pop-Location

Write-Host "`nSetup complete. Start the app with:  .\run.ps1" -ForegroundColor Green
