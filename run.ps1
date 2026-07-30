# IPH T&M Billing — start the app (self-bootstrapping).
# First run: creates a local venv, installs dependencies, seeds the database.
# Every run: starts the web server. Open the URL it prints. Ctrl+C to stop.

$ErrorActionPreference = "Stop"
$AppDir  = $PSScriptRoot
$VenvDir = Join-Path $env:USERPROFILE "tm-billing-venv"
$py      = Join-Path $VenvDir "Scripts\python.exe"
$Port    = 8770

if (-not (Test-Path $py)) {
    Write-Host "First-time setup — creating virtual environment (this runs once)..." -ForegroundColor Yellow
    python -m venv $VenvDir
    & $py -m pip install --upgrade pip | Out-Null
    Write-Host "Installing dependencies..." -ForegroundColor Yellow
    & $py -m pip install -r (Join-Path $AppDir "requirements.txt")
}

Push-Location $AppDir
# seed the database if it doesn't exist yet
if (-not (Test-Path (Join-Path $AppDir "data\tmbilling.db"))) {
    Write-Host "Seeding database (rate sets, demo + Hillside projects)..." -ForegroundColor Yellow
    & $py -m app.seed
}

Write-Host ""
Write-Host "==================================================================" -ForegroundColor Green
Write-Host "  IPH T&M Billing is running.  Open this in your browser:" -ForegroundColor Green
Write-Host "      http://127.0.0.1:$Port" -ForegroundColor Cyan
Write-Host "  Leave this window open. Press Ctrl+C here to stop the app." -ForegroundColor Green
Write-Host "==================================================================" -ForegroundColor Green
Write-Host ""

# open the browser automatically, then start the server (blocks until Ctrl+C)
Start-Process "http://127.0.0.1:$Port"
& $py -m uvicorn app.main:app --host 127.0.0.1 --port $Port
Pop-Location
