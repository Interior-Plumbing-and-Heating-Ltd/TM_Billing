# ============================================================================
#  IPH T&M Billing — one-time SERVER install.  Run ON THE SERVER as Administrator.
#
#    cd C:\IPH\TM_Billing
#    powershell -ExecutionPolicy Bypass -File .\deploy\server_setup.ps1
#
#  Optional:  -Port 8770   -Subnet LocalSubnet   (tighten e.g. -Subnet 10.0.0.0/24)
#
#  Creates the Python venv, installs dependencies, migrates/seeds the database,
#  registers an always-on Windows Scheduled Task (starts at boot as SYSTEM, whether
#  or not anyone is logged in, auto-restarts on failure), and opens the firewall
#  for the app port to the local network only.
# ============================================================================
param(
    [int]$Port = 8770,
    [string]$Subnet = "LocalSubnet",         # or "10.0.0.0/24" etc. to restrict tighter
    [string]$TaskName = "IPH-TM-AppServer"
)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Venv = Join-Path $Root ".venv"
$py   = Join-Path $Venv "Scripts\python.exe"
Write-Host "== IPH T&M Billing server install ==" -ForegroundColor Cyan
Write-Host "Location: $Root   Port: $Port" -ForegroundColor Cyan

# 1) Python venv + dependencies
if (-not (Test-Path $py)) {
    Write-Host "Creating Python virtual environment..." -ForegroundColor Yellow
    python -m venv $Venv
}
& $py -m pip install --upgrade pip | Out-Null
& $py -m pip install -r (Join-Path $Root "requirements.txt")

# 2) Data dir + DB (migrate existing / seed fresh)
$dataDir = Join-Path $Root "data"
New-Item -ItemType Directory -Force -Path $dataDir | Out-Null
$env:TM_DB = Join-Path $dataDir "tmbilling.db"
if (Test-Path $env:TM_DB) {
    Write-Host "Existing database found — schema migrations apply automatically on start." -ForegroundColor Green
} else {
    Write-Host "No database — seeding a fresh one (demo + rate sets)..." -ForegroundColor Yellow
    Push-Location $Root; & $py -m app.seed; Pop-Location
}

# 3) Firewall — LAN only, Domain + Private profiles (never Public)
Get-NetFirewallRule -DisplayName "IPH TM Billing" -ErrorAction SilentlyContinue | Remove-NetFirewallRule -ErrorAction SilentlyContinue
New-NetFirewallRule -DisplayName "IPH TM Billing" -Direction Inbound -Action Allow `
    -Protocol TCP -LocalPort $Port -Profile Domain,Private -RemoteAddress $Subnet | Out-Null
Write-Host "Firewall: inbound TCP $Port allowed from $Subnet (Domain/Private only)." -ForegroundColor Green

# 4) Always-on Scheduled Task (boot, SYSTEM, auto-restart)
[Environment]::SetEnvironmentVariable("TM_PORT", "$Port", "Machine")   # serve.ps1 + firewall agree
$serve  = Join-Path $PSScriptRoot "serve.ps1"
$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$serve`"" -WorkingDirectory $Root
$trigger  = New-ScheduledTaskTrigger -AtStartup
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)
$principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Settings $settings -Principal $principal -Force `
    -Description "IPH T&M Billing web app (always-on)." | Out-Null
Start-ScheduledTask -TaskName $TaskName

# 5) Verify + report
Start-Sleep -Seconds 6
$listening = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue).Count
Write-Host ""
if ($listening) {
    Write-Host "RUNNING.  Staff open in a browser:  http://$($env:COMPUTERNAME):$Port" -ForegroundColor Green
    Write-Host "(or http://<this-server-ip>:$Port)" -ForegroundColor Green
} else {
    Write-Host "Task registered but not listening yet. Check:" -ForegroundColor Red
    Write-Host "  Get-ScheduledTaskInfo -TaskName $TaskName" -ForegroundColor Red
    Write-Host "  powershell -ExecutionPolicy Bypass -File `"$serve`"   # run once to see the error" -ForegroundColor Red
}
