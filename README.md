# IPH T&M Material Billing

A standalone local web app for building **Time & Material billing packages** for IPH projects.
It captures time, equipment, materials, and daily logs from **Procore** and **Excel/CSV exports**
(Spectrum, Kojo, BuildCentrix), maps **phase / cost codes → Schedule-of-Values (SOV) lines**,
applies **cost + markup**, and tracks **budget vs forecast** with a PM projected-cost module.

> **DRAFT / internal tool.** All billing amounts, rates, and markup are drafts and require PM and
> accounting review before anything goes to a GC. Rates and margins are confidential.

---

## Quick start (Windows)

```powershell
cd "$env:USERPROFILE\OneDrive - Interior Plumbing & Heating LTD\Claude\TM_Billing"
.\setup.ps1     # one time: creates a local venv, installs deps, seeds a demo project
.\run.ps1       # starts the app
```

Then open **http://127.0.0.1:8770** in your browser.

`setup.ps1` puts the Python virtual environment in `%USERPROFILE%\tm-billing-venv` — **outside**
OneDrive on purpose, so thousands of package files don't sync. Only the app + the SQLite database sync.

---

## What it does

| Area | Tab | Notes |
|---|---|---|
| **Capture** | Import | Drop in Excel/CSV exports, or pull live from Procore (timecards, equipment, daily logs). Re-importing the same file is safe — duplicates are skipped. |
| **Map** | SOV / Phase Map | Map each phase/cost code to one or more SOV lines with allocation %. Splits supported (e.g. equipment 50/50 across two SOV lines). Flags unmapped phases. |
| **Bill** | T&M Billing | Cost → markup → billed, rolled up by category and by SOV line. Filter by date or ticket. Export CSV. Build **T&M ticket packages** that auto-pull the period's entries + daily logs. |
| **Track** | Budget & Projections | Budget vs cost-to-date vs committed vs ETC → forecast at completion and variance, per phase. |
| **Project** | Budget & Projections | PMs enter estimate-to-complete or % complete per phase; the forecast and variance update. |
| **Rates** | Rate Sets | Charge-out rates + markups loaded from IPH rate-builder workbooks, per client/division/year. Each project bills under a rate set. |
| **Plan** | Manpower | Assignments and requests from **Procore Resource Planning**, across every job. Sort by person, by job, by trade; week-by-week manpower loading; double-bookings and unfilled requests flagged. Export a branded Excel workbook, plan in it, and push the changes back to Procore after a reviewed confirmation. See `RESOURCE_PLANNING.md`. |

### How "billed" is calculated
- **Labour** → `hours × class charge-out rate` for the entry's rate type (Regular / Overtime / Double-time / Blended). Class names are matched loosely, so a Procore "Journeyman Plumber" bills at the "Journeyman" rate.
- **Equipment** → `days × daily charge-out rate` (Procore hours are converted to days at the rate set's equipment hours/day, e.g. 10).
- **Material / Subcontract / Other** → `cost × (1 + category markup %)`.
- Anything with no matching charge-out rate falls back to `cost × (1 + markup)`.
- Imports with no cost rate look up the loaded cost from the project's rate set.

### Rate sets (from your rate-builder workbooks)
Rates live in a **rate set** — a named collection of labour/equipment charge-out rates + markups tied to a client/division/year. A project bills under one rate set; the **default** set is the fallback. Import a rate set on the **Rate Sets** tab by uploading:
- a **labour** workbook — either the **HVC "IPH Mechanical Letterhead"** layout *or* the **RATE BUILDER 2026 "Client Rate Sheet"** layout (auto-detected); and/or
- the **IPH Equipment Rate Template** ("Schedule of Rates": daily/weekly/4-week by asset).

Re-importing with the same rate-set name refreshes it in place, so the yearly rate roll is a re-import — no re-keying. Two sets ship seeded: **HVC Industrial 2026** (Cantex) and **Vancouver DC 2026** (Lougheed Data Centre / TNIS — the first live job). Source workbooks are in `rate_sheets/`.

---

## Data sources & column mapping

Each import source has a configurable column map. Header names are matched **case-insensitively**,
and you can add new header variants **without touching code** by editing `data/column_maps.json`
(falls back to the built-in defaults in `app/ingest/column_maps.py`).

Built-in sources: `procore_time`, `procore_equipment`, `procore_dailylog`,
`procore_resource_planning`, `spectrum`, `kojo`, `buildcentrix`, `generic`. Sample files for each
are in `samples/`.

## Live Procore pull (optional — hybrid mode)

The app is fully usable in manual drop-in mode with no Procore setup. To enable live pull:

1. Copy `procore_config.example.json` → `data/procore_config.json` and fill in your Procore
   **data-connection** app credentials (client id/secret, company id), or set env vars
   `PROCORE_CLIENT_ID` / `PROCORE_CLIENT_SECRET` / `PROCORE_COMPANY_ID`.
2. Set the project's **Procore project id** (on the New Project form).
3. On the Import tab, click **Pull from Procore**.

> Field mappings in `app/ingest/procore_api.py` mirror Procore v1.0 payloads — verify against your
> tenant's actual responses on first run. Never commit real credentials.

---

## Manpower planning (Procore Resource Planning)

The **Manpower** tab is forward-looking crew planning, not cost: who is booked (or
requested) on which job, week by week, across every job at once.

- **Pull** assignments and requests from Procore Resource Planning — or drop in an
  exported list, which needs no API access at all.
- **See** the load by person (double-bookings flagged), by job, and by trade; plus
  the unfilled requests that are really a find-a-body list.
- **Export** a branded Excel workbook — Assignments, By Person, By Project,
  Manpower Loading (bodies per week), Requests — that honours the page's filter.
- **Plan in Excel**, upload the workbook back, review the exact change set
  field-by-field, then confirm the push to Procore.
- **Say what a job needs** in plain terms — "3 plumbers from Sep 2, another 3 from
  Sep 9, 4 pipefitters from Sep 9, all to Dec 12" — and get one individual request
  per body, each fillable by one person.
- **Handle shift rotations** (14/7 and friends) as a real cycle, not a weekly
  pattern, including the bit a weekly grid gets wrong: someone on the off half of
  a rotation is *committed, not spare*, and the shift board shows who is actually
  on the tools each day.

The push never deletes anything in Procore, sends only the fields that actually
changed, records every attempt in an audit table, and refuses to run against an
unconfirmed endpoint. Full setup and the round-trip walkthrough:
**`RESOURCE_PLANNING.md`**.

---

## Architecture

```
app/
  main.py            FastAPI routes + server-rendered UI
  models.py          SQLAlchemy data model (SQLite)
  database.py        engine / session
  billing.py         cost → markup → billed, phase→SOV rollup
  budget.py          budget vs forecast, PM projections
  manpower.py        assignments → week-by-week loading (person / job / trade)
  manpower_xlsx.py   the branded manpower workbook (and its Push-Back sheet)
  seed.py            reference data + demo project + sample import
  ingest/
    readers.py       CSV/XLSX reader + tolerant date/number parsing
    column_maps.py   configurable per-source column mappings
    importers.py     file → CostEntry/DailyLog, dedupe + audit batch
    procore_api.py   live Procore pull (OAuth client-credentials)
    resource_planning.py  Procore Resource Planning read + guarded push-back
    assignment_sheet.py   Procore export drop-in, and the workbook round-trip
    rate_builder.py  load IPH rate-builder workbooks into a RateSet (2 layouts)
  templates/  static/   UI
data/                SQLite db (tmbilling.db), uploads, config  ← synced
rate_sheets/         source rate-builder workbooks (labour + equipment)
samples/             sample export files, one per source
```

Stack: Python 3.14, FastAPI, SQLAlchemy 2 (SQLite or Postgres), Jinja2, openpyxl, httpx.

---

## Shared database (Supabase)

Set `DATABASE_URL` and the app runs on Postgres instead of SQLite. Same models, same code, and
everyone is looking at the same rows — which is what makes a company-wide view mean anything.

**1. Get the connection string.** Supabase → Project Settings → Database → Connection string → URI:

```
postgresql://postgres.<ref>:<password>@aws-0-<region>.pooler.supabase.com:6543/postgres
```

Port **6543** is the transaction pooler and is the right choice for a web app. Port 5432 (session
pooler, or a direct connection) works too — `database.py` adjusts pooling and prepared statements
to match, since the transaction pooler supports neither.

**2. Give it to the app**, either way:

```
setx DATABASE_URL "postgresql://..."                    # environment
```
```json
{"url": "postgresql://..."}                             ← db.json in the local config dir
```

That string contains the database password. It is gitignored, and the local config dir is used
rather than `data/` on purpose — putting it in `data/` would sync the production password to every
machine and into OneDrive file history. Nothing logs it: `database.safe_url()` masks the password and
that is what status output uses.

**3. Bring the existing data across:**

```bash
python -m tools.migrate_to_postgres --check     # counts both ends, writes nothing
python -m tools.migrate_to_postgres --dry-run   # creates the schema only
python -m tools.migrate_to_postgres             # copies, then resets the id sequences
```

It never writes to the SQLite file, and it refuses a target that already holds rows unless you pass
`--truncate` (empty it first) or `--append`. A failed run costs nothing — the original is untouched.

**4. Restart.** `pip install -r requirements.txt` first if `psycopg` isn't in yet.

### Lock the database down first

Supabase publishes the `public` schema through its REST API, and the anon key is a **public**
credential by design. Left alone, that puts employee names and job titles (BC PIPA), labour and
equipment charge-out rates, contract values and client billing figures on the open internet. So:

```bash
psql "$DATABASE_URL" -f sql/rls_lockdown.sql     # verify: rls_missing 0, anon_grants 0
```

Every table ends up with RLS enabled and **no policies**, which denies everything RLS applies to.
The app is unaffected — it connects as the table owner over a direct Postgres connection, and
ownership bypasses RLS. Re-run it after adding tables. Supabase's own linter will report each table
as "RLS enabled, no policy" at INFO level; that is the intended state, not a warning to fix.

`sql/schema_postgres.sql` is the schema generated from the models, for review or for provisioning a
database outside the app. You don't normally need it — `init_db()` creates what's missing on start.

To go back to SQLite, unset `DATABASE_URL` and remove `db.json`. Nothing else changes.

## Notes & limitations

- **Concurrency:** SQLite is a file, so it is single-writer and — more importantly — one file per
  machine. Two PMs each running their own copy are looking at two different databases, which is fine
  for billing drafts and wrong for anything company-wide. Either run the app on **one host** and have
  the others browse to `http://<that-host>:8770`, or point everyone at one Postgres database — see
  **Shared database (Supabase)** below.
- **Not accounting of record.** This produces T&M billing drafts and cost projections. Spectrum remains
  the system of record; the roadmap (see `Finance/SPECTRUM/Spectrum-MCP-Project-Brief.md`) is to push
  approved figures back to Spectrum (SOV import, pre-time cards, job cost projections).
- Reseed / reset the demo project: `python -m app.seed --reset`.
