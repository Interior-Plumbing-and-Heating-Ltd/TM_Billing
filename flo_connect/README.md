# Flo Connect drop-in — Resource Planning

These are the **exact files** to add to IPH Flo Connect (the live app in
`…\OneDrive - …\Claude\TM_Billing`). They are the same logic as `app/manpower*.py`
and `app/ingest/assignment_sheet.py` in this repo, renamed and re-wired for Flo
Connect's conventions (its `routes/` package, `views.render`, `auth.group_allowed`,
and its own `manpower.py`, which is a different tool and is left alone).

Regenerate them from the repo sources with:

    python tools/build_flo_connect.py

## Already applied to the live app

In the live Flo Connect tree (`…\Claude\TM_Billing`) these are already done:

* `app/rp_models.py` and `app/rp_io.py` written
* `app/templates/base.html` — the **Resource Planning** nav link added inside the
  existing `'Company' in _ag` block

So what remains there is the other nine files below and the one `main.py` line.

## Install

Copy into the Flo Connect tree, preserving these paths:

    app/rp_models.py                            app/routes/resource_planning.py
    app/rp_io.py                                app/templates/resource_planning.html
    app/rp_client.py                            app/templates/resource_planning_review.html
    app/resource_plan.py                        app/templates/resource_planning_unassigned.html
    app/resource_plan_xlsx.py                   app/templates/resource_planning_needs.html
                                                app/templates/resource_planning_shifts.html

Then **one line in `main.py`**, next to the other routers:

    from .routes import resource_planning
    app.include_router(resource_planning.router)

…and a nav link in `app/templates/base.html`, inside the existing
`{% if _ag is none or 'Company' in _ag %}` block, alongside Rate Sheets and
Settings — the other company-level tools:

    <a href="/resource-planning">Resource Planning</a>

Restart. The page is at `/resource-planning`, gated to the **Company** group and
checked server-side on every route. Its three tables are created on first use.

## What is deliberately NOT touched

`models.py`, `ingest/readers.py`, `ingest/column_maps.py`, `ingest/procore_api.py`
and `app/manpower.py` are all left alone — this drop-in carries its own models,
reader, column map and OAuth so that installing it is additive and removing it is
just deleting files. `requirements.txt` needs `pillow` only for the workbook logo;
without it the workbook still builds, just without the logo.
