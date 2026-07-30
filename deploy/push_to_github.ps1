<#
  Push the IPH T&M Billing app to GitHub (PRIVATE by default).

  Run this YOURSELF in a terminal - it will prompt you to sign in to GitHub.
  It refuses to upload confidential data (database, rate sheets, secrets).

  Two ways to use it:

  A) You already made an EMPTY private repo on github.com (no README/.gitignore):
       .\deploy\push_to_github.ps1 -RemoteUrl https://github.com/<org>/tm-billing.git

  B) You have the GitHub CLI installed and signed in (gh auth login):
       .\deploy\push_to_github.ps1 -Org <github-org-or-username>

  Add -Public only if you deliberately want a public repo (NOT recommended).
#>
param(
    [string]$Org,
    [string]$Repo = "tm-billing",
    [string]$RemoteUrl,
    [switch]$Public
)

$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root
Write-Host "Repo folder: $Root" -ForegroundColor Cyan

function Die($m) { Write-Host $m -ForegroundColor Red; exit 1 }
if (-not (Get-Command git -ErrorAction SilentlyContinue)) { Die "git is not installed." }

# 1) Ensure a git repo with an up-to-date commit on 'main'
if (-not (Test-Path (Join-Path $Root ".git"))) { git init | Out-Null }
git branch -M main
git add -A | Out-Null
if (@(git status --porcelain).Count -gt 0) {
    git commit -m ("Update {0}" -f (Get-Date -Format "yyyy-MM-dd HH:mm")) | Out-Null
    Write-Host "Committed pending changes." -ForegroundColor Green
}
if (@(git rev-list --all).Count -eq 0) { Die "Nothing committed to push." }

# 2) SAFETY GUARD - never upload confidential data
$tracked = @(git ls-files)
$bad = $tracked | Where-Object {
    $_ -match '^(data/|rate_sheets/|job_setups/)' -or $_ -match '\.db($|-)' -or $_ -match 'procore_creds'
}
if ($bad.Count -gt 0) {
    Write-Host "ABORTING - these confidential files are tracked and would be pushed:" -ForegroundColor Red
    $bad | ForEach-Object { Write-Host "   $_" -ForegroundColor Red }
    Write-Host "Untrack them first:  git rm --cached <file>   (check .gitignore), then re-run." -ForegroundColor Red
    exit 1
}
Write-Host ("Tracked files: {0} - confidential data excluded (OK)" -f $tracked.Count) -ForegroundColor Green

# 3) Confirm before anything leaves the machine
$vis = if ($Public) { "PUBLIC" } else { "private" }
function Confirm-Push($target) {
    Write-Host ""
    Write-Host ("About to push {0} files to a {1} repo:" -f $tracked.Count, $vis) -ForegroundColor Yellow
    Write-Host ("   {0}" -f $target) -ForegroundColor Yellow
    if ((Read-Host "Type YES to upload") -ne "YES") { Write-Host "Cancelled." -ForegroundColor Yellow; exit 0 }
}

function Find-Gh {
    $c = Get-Command gh -ErrorAction SilentlyContinue
    if ($c) { return $c.Source }
    $candidates = @(
        (Join-Path $env:ProgramFiles 'GitHub CLI\gh.exe'),
        (Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Links\gh.exe')
    )
    $pf86 = [Environment]::GetEnvironmentVariable('ProgramFiles(x86)')
    if ($pf86) { $candidates += (Join-Path $pf86 'GitHub CLI\gh.exe') }
    foreach ($p in $candidates) { if ($p -and (Test-Path $p)) { return $p } }
    return $null
}

if ($RemoteUrl) {
    # You already created the repo; just wire the remote and push.
    Confirm-Push $RemoteUrl
    if (git remote | Select-String -SimpleMatch "origin") { git remote remove origin }
    git remote add origin $RemoteUrl
    git push -u origin main
    if ($LASTEXITCODE -ne 0) { Die "Push failed (check sign-in / repo URL / access)." }
}
else {
    # Turnkey: install the GitHub CLI if needed, sign you in, create the repo, push.
    $ghExe = Find-Gh
    if (-not $ghExe) {
        if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
            Die "GitHub CLI isn't installed and winget is unavailable. Install gh (https://cli.github.com), or re-run with -RemoteUrl <repo url>."
        }
        Write-Host "Installing GitHub CLI (one-time)..." -ForegroundColor Yellow
        winget install --id GitHub.cli --source winget --accept-package-agreements --accept-source-agreements
        $ghExe = Find-Gh
        if (-not $ghExe) { Die "GitHub CLI installed but not found on PATH - open a NEW PowerShell window and re-run this script." }
    }

    & $ghExe auth status
    if ($LASTEXITCODE -ne 0) {
        Write-Host "Opening GitHub sign-in in your browser..." -ForegroundColor Yellow
        & $ghExe auth login --hostname github.com --git-protocol https --web
        if ($LASTEXITCODE -ne 0) { Die "Sign-in didn't complete. Re-run this script once you're signed in." }
    }

    $target = if ($Org) { "$Org/$Repo" } else { $Repo }   # no -Org => your own account
    Confirm-Push ("github.com/{0}  ({1})" -f $target, $vis)
    $flag = if ($Public) { "--public" } else { "--private" }
    & $ghExe repo create $target $flag --source "." --remote origin --push
    if ($LASTEXITCODE -ne 0) { Die "gh repo create failed (check the org name and your access)." }
}

Write-Host ""
Write-Host "Done. Pushed to:" -ForegroundColor Green
git remote -v | Select-String "origin.*push"
