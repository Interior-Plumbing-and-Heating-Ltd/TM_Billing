# Flo Connect drop-in — Resource Planning

These are the **exact files** that make up the Resource Planning tool in IPH Flo
Connect (the live app in `…\OneDrive - …\Claude\TM_Billing`). They are the same
logic as `app/manpower*.py` and `app/ingest/assignment_sheet.py` in this repo,
renamed and re-wired for Flo Connect's conventions (its `routes/` package,
`views.render`, `auth.group_allowed`, and its own `manpower.py`, which is a
different tool and is left alone).

Regenerate them from the repo sources with:

    python tools/build_flo_connect.py

## Installed in the live app

All twelve items below are written into the live Flo Connect tree
(`…\Claude\TM_Billing`) and byte-verified against these sources:

    app/rp_models.py                            app/routes/resource_planning.py
    app/rp_io.py                                app/templates/resource_planning.html
    app/rp_client.py                            app/templates/resource_planning_review.html
    app/resource_plan.py                        app/templates/resource_planning_unassigned.html
    app/resource_plan_xlsx.py                   app/templates/resource_planning_needs.html
                                                app/templates/resource_planning_shifts.html

plus the **Resource Planning** nav link in `app/templates/base.html`, added inside
the existing `{% if _ag is none or 'Company' in _ag %}` block alongside Rate
Sheets and Settings — the other company-level tools.

Also written there, as reference rather than code:
`RESOURCE_PLANNING.md` and `sample_procore_resource_planning.csv`.

## The one remaining step

**One line in `main.py`**, next to the other routers:

    from .routes import resource_planning
    app.include_router(resource_planning.router)

Then restart. The page is at `/resource-planning`, gated to the **Company** group
and checked server-side on every route. Its three tables are created on first use
(`rp_models.ensure_tables()`, serialised the same way `database.init_db()` is), so
it works whichever entry point starts first — including a CLI or scheduled pull
that never imports `routes/`.

## Shared database (Supabase)

`app/database.py` is the **one existing file this changes** — everything else here is additive.
Unset `DATABASE_URL` and it behaves exactly as before, SQLite and all; set it and the whole app
(not just Resource Planning) runs on one Postgres database that everyone shares. That is the actual
fix for a company-wide view: SQLite is a file, so today each PC has its own copy and "who is spare
next week" has a different answer per desk.

Install:

1. Copy `app/database.py` and `migrate_to_postgres.py` in alongside the rest.
2. `pip install "psycopg[binary]>=3.1"`.
3. Put the Supabase URI in `DATABASE_URL`, or `{"url": "postgresql://..."}` in `db.json` in the
   **data** dir (`config_file()` finds it there). It holds the database password — keep it out of the
   code folder that gets copied around, and out of anything synced.
4. `python migrate_to_postgres.py --check`, then without the flag to copy the data across.
5. Restart.

Two things in that file exist only because of this:

* `portable_ddl()` — the migrations in `init_db` are written the SQLite way, and two of them are not
  valid Postgres: `BOOLEAN DEFAULT 0` (Postgres will not take an integer default on a boolean) and
  `DATETIME` (spelled `TIMESTAMP` there). They are translated on the way past rather than rewritten,
  which keeps the SQLite path byte-identical.
* `serialized_ddl()` — the `BEGIN EXCLUSIVE` that `init_db` has always taken, plus the Postgres
  equivalent (`pg_advisory_xact_lock`). Serialising still matters: concurrent `CREATE TABLE`s
  deadlock instead of corrupting a file, and the app server, the scheduled pull and any CLI command
  all call `init_db` on startup.

`migrate_to_postgres.py` imports `rp_models` as well as `models` — the Resource Planning tables are
registered on `Base` only by that module, and without it the migration would silently skip every
assignment and request.

## What is deliberately NOT touched

`models.py`, `ingest/readers.py`, `ingest/column_maps.py`, `ingest/procore_api.py`
and `app/manpower.py` are all left alone — this drop-in carries its own models,
reader, column map and OAuth so that installing it is additive and removing it is
just deleting files. `requirements.txt` needs `pillow` only for the workbook logo;
without it the workbook still builds, just without the logo.
