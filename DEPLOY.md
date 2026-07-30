# IPH T&M Billing — Server Deployment & Maintenance

This app runs as an always-on web service on one Windows Server. Staff use it from
their own computers in a browser. It is maintained with Claude Code **on the server**.

---

## 1. Where it lives

| What | Where (on the server) | Notes |
|------|-----------------------|-------|
| Application code | `C:\IPH\TM_Billing` | Local disk. **Not** OneDrive/SharePoint. |
| Database | `C:\IPH\TM_Billing\data\tmbilling.db` | Local disk only — never a network share (SQLite corrupts over SMB). |
| Uploads / LEM backups | `C:\IPH\TM_Billing\data\uploads` | |
| Python environment | `C:\IPH\TM_Billing\.venv` | Created by the setup script. |

> Do **not** put the folder in OneDrive/SharePoint. Cloud sync + a live database = lock errors and conflict-copy corruption.

---

## 2. First-time install (once, on the server)

1. **Copy the app** to `C:\IPH\TM_Billing` (all files from this folder — the setup
   script excludes nothing you need). Git history comes along if you copy the whole folder.

2. **Bring your existing data over** so nothing is lost (do this from the current PC):
   - Copy `%LOCALAPPDATA%\IPH\TM_Billing\tmbilling.db` → `C:\IPH\TM_Billing\data\tmbilling.db`
   - Copy the current `...\TM_Billing\data\uploads\` folder → `C:\IPH\TM_Billing\data\uploads\`
   - Also copy the confidential `rate_sheets\` and `job_setups\` folders if you want them on the
     server for future re-imports (they're intentionally kept out of version control).

3. **Install Python 3.12+** on the server (python.org) if it isn't already. Tick "Add to PATH".

4. **Run the setup script as Administrator** (right-click PowerShell → Run as administrator):
   ```powershell
   cd C:\IPH\TM_Billing
   powershell -ExecutionPolicy Bypass -File .\deploy\server_setup.ps1
   ```
   This creates the environment, installs dependencies, migrates the database, registers the
   always-on service (auto-starts at boot, restarts on failure), and opens the firewall to the LAN.
   It prints the address staff will use.

5. **Tell staff the address:** `http://<server-name>:8770` (the script prints the exact one).

---

## 3. How staff access it

- Any office computer, in a browser: **`http://<server-name>:8770`** (e.g. `http://IPH-SVR01:8770`).
- Add it as a browser bookmark / pinned tab.
- Access is limited by the firewall to the office network. There is **no login** (see Security).

---

## 4. Security — read this

- **No sign-in.** Anyone who can reach the URL sees everything, including confidential costs,
  margins, and rate sheets. Access is controlled by the **firewall**, scoped to the local network.
- Tighten it further if you want: re-run with a specific subnet, e.g.
  `.\deploy\server_setup.ps1 -Subnet 10.0.0.0/24`, or edit the "IPH TM Billing" rule in
  Windows Defender Firewall to list only allowed computer IPs.
- Keep the port **off the public internet** — do not port-forward `8770` on the router.
- If you later want per-user logins, that's a follow-up build (say the word).

---

## 5. Procore connection on the server

The service runs as **SYSTEM**, so set the Procore Data Connection secret as a **machine
environment variable** (once, as admin), rather than the per-user Connect-Procore file:

```powershell
[Environment]::SetEnvironmentVariable("PROCORE_CLIENT_ID", "<your id>", "Machine")
[Environment]::SetEnvironmentVariable("PROCORE_CLIENT_SECRET", "<your secret>", "Machine")
```
Put the non-secret bits (base URL, company id) in `data\procore_config.json`. Restart the
service after setting these (`.\deploy\update.ps1`). See `PROCORE_SETUP.md` for the rest.

---

## 6. Maintaining it with Claude Code

Everything is in a **git repo** at `C:\IPH\TM_Billing`, so every change is tracked and reversible.

1. On the server, install Claude Code and open it in `C:\IPH\TM_Billing`.
2. Ask for the change you want. Claude edits the files.
3. Apply it live:
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\deploy\update.ps1
   ```
   (reinstalls any new dependencies and restarts the service.)
4. Keep a version history (optional but recommended):
   ```powershell
   git add -A ; git commit -m "what changed"
   ```
   Roll back a bad change any time with `git log` + `git revert`.

> Editing from your own PC instead: put the repo on a private/on-prem git remote, edit there,
> `git push`, then on the server `git pull` and run `update.ps1`. (Never push the confidential
> rate data — it's already git-ignored.)

---

## 7. Backups

The database is the only irreplaceable thing. Back up the **`data\`** folder nightly
(Task Scheduler + `robocopy` to another disk/NAS). A safe hot copy while running:

```powershell
Copy-Item C:\IPH\TM_Billing\data\tmbilling.db "\\backup\iph\tmbilling-$(Get-Date -f yyyyMMdd).db"
```

---

## 8. Service controls (cheat sheet)

```powershell
Get-ScheduledTaskInfo -TaskName IPH-TM-AppServer      # status / last result
Start-ScheduledTask   -TaskName IPH-TM-AppServer      # start
Stop-ScheduledTask    -TaskName IPH-TM-AppServer      # stop
.\deploy\update.ps1                                   # restart after a change
Get-NetTCPConnection -LocalPort 8770 -State Listen    # is it listening?
```

Known limitation: the "Save LEM to SharePoint folder" button needs a user's synced SharePoint
library, which a SYSTEM service doesn't have — download the package instead, or run that step
from a workstation. Everything else works headless.
