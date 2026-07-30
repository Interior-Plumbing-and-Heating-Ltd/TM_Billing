# Redeploy after code changes — run ON THE SERVER after editing with Claude Code.
#   powershell -ExecutionPolicy Bypass -File .\deploy\update.ps1
# Reinstalls dependencies (in case requirements changed) and restarts the service.
param([string]$TaskName = "IPH-TM-AppServer", [int]$Port = 0)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$py   = Join-Path $Root ".venv\Scripts\python.exe"
if ($Port -eq 0) {
    $Port = [int]([Environment]::GetEnvironmentVariable("TM_PORT", "Machine"))
    if (-not $Port) { $Port = 8770 }
}

Write-Host "Installing dependencies..." -ForegroundColor Yellow
& $py -m pip install -r (Join-Path $Root "requirements.txt") | Out-Null

Write-Host "Restarting $TaskName..." -ForegroundColor Yellow
Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'uvicorn app.main' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 2
Start-ScheduledTask -TaskName $TaskName
Start-Sleep -Seconds 6

$ok = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue).Count
if ($ok) { Write-Host "Updated and running on port $Port." -ForegroundColor Green }
else { Write-Host "Not listening after restart — run deploy\serve.ps1 by hand to see the error." -ForegroundColor Red }

# Optional: keep a version history. Uncomment to auto-commit each deploy.
# git -C $Root add -A; git -C $Root commit -m ("deploy " + (Get-Date -Format "yyyy-MM-dd HH:mm")) 2>$null
