# Register a Windows Scheduled Task that auto-pulls Procore into the T&M app.
#
#   .\schedule_procore_pull.ps1                 # every 6 hours, 14-day window
#   .\schedule_procore_pull.ps1 -IntervalHours 3 -Days 21
#   .\schedule_procore_pull.ps1 -Remove         # delete the task
#
# The task runs the SAME machine's app venv and reads the Procore credentials
# from the PROCORE_CLIENT_ID / PROCORE_CLIENT_SECRET environment variables of the
# user it runs as (see PROCORE_SETUP.md). No credentials are stored in this task.

param(
    [int]$IntervalHours = 6,
    [int]$Days = 14,
    [int]$StartHour = 6,
    [switch]$Remove
)

$ErrorActionPreference = "Stop"
$TaskName = "IPH-TM-ProcorePull"
$AppDir = $PSScriptRoot
$Venv = Join-Path $env:USERPROFILE "tm-billing-venv"
$py = Join-Path $Venv "Scripts\python.exe"

if ($Remove) {
    try { Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false; Write-Host "Removed task $TaskName" -ForegroundColor Yellow }
    catch { Write-Host "No task named $TaskName found." }
    return
}

if (-not (Test-Path $py)) {
    Write-Host "App environment not found. Run .\run.ps1 once first to set it up." -ForegroundColor Red
    return
}

# Warn (do not print values) if the credentials aren't visible to this user yet.
if (-not $env:PROCORE_CLIENT_ID -or -not $env:PROCORE_CLIENT_SECRET) {
    Write-Host "WARNING: PROCORE_CLIENT_ID / PROCORE_CLIENT_SECRET are not set for your user." -ForegroundColor Yellow
    Write-Host "         The task will run but pull nothing until they are set (see PROCORE_SETUP.md)." -ForegroundColor Yellow
}

$action = New-ScheduledTaskAction -Execute $py `
    -Argument "-m app.pull_procore --days $Days" -WorkingDirectory $AppDir

$start = (Get-Date).Date.AddHours($StartHour)
$trigger = New-ScheduledTaskTrigger -Once -At $start
# repeat every N hours, indefinitely
$trigger.Repetition = (New-ScheduledTaskTrigger -Once -At $start `
    -RepetitionInterval (New-TimeSpan -Hours $IntervalHours) `
    -RepetitionDuration (New-TimeSpan -Days 3650)).Repetition

$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
    -DontStopOnIdleEnd -ExecutionTimeLimit (New-TimeSpan -Minutes 30)

# Runs as the current user whether logged on or not, WITHOUT storing a password (S4U).
# NOTE: with S4U the task sees this user's *User* environment variables. If you run the
# app under a different service account, set PROCORE_CLIENT_ID/SECRET as *machine* env vars.
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType S4U -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Settings $settings -Principal $principal -Force `
    -Description "Auto-pull Procore timecards/equipment/daily logs into the IPH T&M Billing app." | Out-Null

Write-Host "Scheduled task '$TaskName' created: every $IntervalHours h, ${Days}-day window, starting ${StartHour}:00." -ForegroundColor Green
Write-Host "Run now to test:  Start-ScheduledTask -TaskName $TaskName" -ForegroundColor Cyan
Write-Host "View log:         Get-Content '$AppDir\data\procore_pull.log' -Tail 20" -ForegroundColor Cyan
