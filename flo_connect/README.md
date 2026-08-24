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

## What is deliberately NOT touched

`models.py`, `ingest/readers.py`, `ingest/column_maps.py`, `ingest/procore_api.py`
and `app/manpower.py` are all left alone — this drop-in carries its own models,
reader, column map and OAuth so that installing it is additive and removing it is
just deleting files. `requirements.txt` needs `pillow` only for the workbook logo;
without it the workbook still builds, just without the logo.
