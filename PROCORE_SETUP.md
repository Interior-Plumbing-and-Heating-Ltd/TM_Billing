# Procore automatic pull — setup

This connects the T&M app **directly to Procore with its own service account**, so it
syncs timecards, equipment logs and daily logs on a schedule. It does **not** depend on
Claude, on any Claude connector, or on any individual user's Procore login. Set it up once
on the machine that hosts the app; everyone else just opens the app in a browser.

> **Why a service account?** Procore "Data Connection" apps authenticate with a client
> id + secret (OAuth client-credentials / DMSA). The app acts as the integration identity
> with the permissions you grant it — perfect for unattended sync. Individual users need
> nothing.

---

## 1. Create the Data Connection app in Procore  *(Procore admin, one time)*

1. Go to the Procore **Developer Portal** → https://developer.procore.com → sign in.
2. **Create a new app** for Interior Plumbing & Heating Ltd.
3. Add the **Data Connection (Service Account / DMSA)** capability — the "client credentials"
   OAuth flow (server-to-server, no user login).
4. Under the app's **OAuth Credentials**, note the **Client ID** and **Client Secret**.
5. **Install** the app on the IPH company and grant it read access to the tools you want to
   pull: **Timesheets/Timecards, Equipment, Daily Log** (and Directory).
6. **Grant the service account access to each project you'll pull.** A company-level install
   does **not** automatically grant the project-scoped endpoints this app uses. In each
   Procore project's **Directory**, add the service account and assign a permission template
   with read access to Timesheets/Timecards, Equipment and Daily Log — or enable the company
   setting that auto-adds the service account to all projects. (Skipping this makes pulls
   return 403 or 0 rows even though everything looks installed.)
7. If Procore asks to allowlist an egress IP, use the static IP of the machine that will run
   the app (a small always-on VM/server is ideal; a laptop on a changing IP is not).

Keep the Client Secret somewhere safe (a password manager). **Do not paste it into chat, a
script, or any file inside this app folder** — this folder syncs to SharePoint.

## 2. Set the credentials as environment variables  *(on the host machine)*

Use Windows' own environment-variable UI so the secret never appears in a script or command
history:

1. Press Start, type **"Edit environment variables for your account"**, open it.
2. Under **User variables**, click **New…** and add:
   - `PROCORE_CLIENT_ID`  = *(your Client ID)*
   - `PROCORE_CLIENT_SECRET` = *(your Client Secret)*
3. (Company id is already set in `data/procore_config.json`. To override, add
   `PROCORE_COMPANY_ID`. For a non-US Procore zone, add `PROCORE_BASE`.)
4. **Sign out and back in** (or reboot) so the variables take effect for scheduled tasks.

The app reads credentials **only** from these environment variables — it never reads a secret
from `data/procore_config.json` (and warns if it finds one there), so the secret cannot land
in OneDrive/SharePoint.

## 3. Map each project to its Procore project

On a project's page, set the **Procore project id**. Hillside Data Centre TI is already
mapped (`562949955378848`). Only projects with a Procore id are pulled.

## 4. Turn on automatic pulling

Open PowerShell in the app folder and run:

```powershell
.\schedule_procore_pull.ps1
```

That registers a Windows Scheduled Task **IPH-TM-ProcorePull** that pulls every 6 hours
(14-day window). Options:

```powershell
.\schedule_procore_pull.ps1 -IntervalHours 3 -Days 21   # more often, wider window
.\schedule_procore_pull.ps1 -Remove                     # stop automatic pulling
```

Test it immediately and watch the log:

```powershell
Start-ScheduledTask -TaskName IPH-TM-ProcorePull
Get-Content .\data\procore_pull.log -Tail 20
```

Or run a pull by hand any time:

```powershell
& "$env:USERPROFILE\tm-billing-venv\Scripts\python.exe" -m app.pull_procore --days 14
```

---

## Notes

- **Data residency:** IPH's Procore data is in the Canadian zone. If `api.procore.com` is
  wrong for your account, set `PROCORE_BASE` to the correct API host (confirm with Procore).
- **Field mapping:** timecard/equipment/daily-log field names in `app/ingest/procore_api.py`
  mirror Procore v1.0 payloads — verify against your tenant's first real pull and adjust if a
  field is named differently.
- **Runs whether logged on or not** (the task uses S4U — no stored password). It sees the
  installing user's *User* environment variables; if you host the app under a different
  service account, set `PROCORE_CLIENT_ID` / `PROCORE_CLIENT_SECRET` as *machine* env vars.
  A non-running task leaves no log line, so also glance at the log's age occasionally.
- **Troubleshooting:** a feed logging `0 new row(s)` or `FAILED — HTTPStatusError` (403) for a
  project that should have data almost always means the service account lacks access to that
  project — recheck step 6 (project Directory + permission template).
- **Database location:** the live SQLite DB is stored **locally** at
  `%LOCALAPPDATA%\IPH\TM_Billing\tmbilling.db` (not in OneDrive) so cloud sync can't lock or
  corrupt it. Override with the `TM_DB` env var (point at a local path, never a synced one).
  Because the DB is per-machine, run the app + the scheduled pull on **one** host and have
  others use it via the browser.
- The pull only **reads** from Procore and only **writes to the local app database**. The
  secret is never written to the log.
