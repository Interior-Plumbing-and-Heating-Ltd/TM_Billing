# Keep the IPH T&M Billing web server running automatically.
#
#   .\schedule_app_server.ps1            # register auto-start (at logon) + start now
#   .\schedule_app_server.ps1 -Remove    # stop auto-start and kill the server
#
# Registers a Windows Scheduled Task "IPH-TM-AppServer" that launches the app with
# pythonw.exe (no console window), at logon and immediately, and keeps it running.
# Then you just open http://127.0.0.1:8770 whenever you like — no window to keep open.

param([switch]$Remove)

$ErrorActionPreference = "Stop"
$TaskName = "IPH-TM-AppServer"
$AppDir   = $PSScriptRoot
$Venv     = Join-Path $env:USERPROFILE "tm-billing-venv"
$pyw      = Join-Path $Venv "Scripts\pythonw.exe"
$py       = Join-Path $Venv "Scripts\python.exe"
$exe      = if (Test-Path $pyw) { $pyw } else { $py }
$Port     = 8770

if ($Remove) {
    try { Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false; Write-Host "Removed $TaskName" -ForegroundColor Yellow } catch { Write-Host "No task named $TaskName." }
    Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }
    Write-Host "Server stopped." -ForegroundColor Yellow
    return
}

if (-not (Test-Path $py)) {
    Write-Host "App environment not found. Run .\run.ps1 once first to set it up." -ForegroundColor Red
    return
}
# make sure the DB is seeded before the background server starts
if (-not (Test-Path (Join-Path $env:LOCALAPPDATA "IPH\TM_Billing\tmbilling.db"))) {
    Push-Location $AppDir; & $py -m app.seed | Out-Null; Pop-Location
}

$action  = New-ScheduledTaskAction -Execute $exe `
    -Argument "-m uvicorn app.main:app --host 127.0.0.1 --port $Port --log-level warning" `
    -WorkingDirectory $AppDir
$trigger = New-ScheduledTaskTrigger -AtLogOn
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Settings $settings -Principal $principal -Force `
    -Description "Runs the IPH T&M Billing web app in the background." | Out-Null
Start-ScheduledTask -TaskName $TaskName

Write-Host "Auto-start registered and server started." -ForegroundColor Green
Write-Host "Open:  http://127.0.0.1:$Port" -ForegroundColor Cyan
Write-Host "It will restart automatically at each logon. Stop it with:  .\schedule_app_server.ps1 -Remove" -ForegroundColor Cyan
