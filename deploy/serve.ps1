# Launcher for the IPH T&M Billing service — the Scheduled Task runs THIS.
# Sets server config (local DB path + network bind) then starts the web server.
# Do not run by hand for production; use deploy\server_setup.ps1 to install it.
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot          # repo root (deploy\ sits under it)
$py   = Join-Path $Root ".venv\Scripts\python.exe"

# DB always on local disk under the app (never a network share — SQLite corrupts on SMB).
$env:TM_DB = Join-Path $Root "data\tmbilling.db"
if (-not $env:TM_HOST) { $env:TM_HOST = "0.0.0.0" }   # listen on the network, not just localhost
if (-not $env:TM_PORT) { $env:TM_PORT = "8770" }

Set-Location $Root
& $py -m uvicorn app.main:app --host $env:TM_HOST --port $env:TM_PORT --log-level warning
