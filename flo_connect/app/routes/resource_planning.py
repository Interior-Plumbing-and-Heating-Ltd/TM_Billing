"""Resource Planning — company-level crew planning across every job.

Procore's Resource Planning tells you who is booked where, but only one job or
one week at a time. This page holds the whole picture at once: the week-by-week
load per person and per job, who is spare, where the gaps are, and the unfilled
requests. It exports that to Excel to plan in, reads the edited workbook back,
and pushes the changes to Procore after a reviewed confirmation.

WHY THIS IS NOT A PROJECT MODULE
--------------------------------
Everything in app/modules.py is scoped to one project (`/project/{pid}/...`).
This is deliberately not: the question it answers — "is Dave double-booked across
three jobs, and who is free next week?" — cannot be asked one project at a time.
So it lives with the other company pages (Rate Sheets, Settings, Timesheets) and
is gated by GROUP below rather than by a per-project Tools toggle.

ACCESS
------
Company only, checked server-side on every route (`_denied`), not just hidden in
the nav — a push writes to Procore Resource Planning, which is the company's
record of who is where.

WIRING (one line, in main.py, next to the other routers)
--------------------------------------------------------
    from .routes import resource_planning
    app.include_router(resource_planning.router)

The Resource Planning tables are created on demand the first time any route here
is hit (rp_models.ensure_tables(), serialised the same way init_db() is), so this
works whichever entry point starts first. Nothing else needs to change: no edit to
models.py, ingest/readers.py, ingest/column_maps.py or ingest/procore_api.py.
"""
from __future__ import annotations

import json
import shutil
from datetime import date, datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from .. import resource_plan as RPL
from .. import resource_plan_xlsx as RPX
from .. import rp_client as RPC
from .. import rp_io as RPIO
from ..database import UPLOAD_DIR, get_db
from ..models import Project
from .. import rp_models as RPM
from ..rp_models import Assignment, AssignmentPush, ResourcePerson
from ..views import _pdate, _pfloat, _pint, render

router = APIRouter(prefix="/resource-planning", tags=["resource-planning"])

#: Which tool group may see this page and push to Procore.
GROUP = "Company"

RP_DIR = UPLOAD_DIR / "resource_planning"
RP_DIR.mkdir(parents=True, exist_ok=True)


# --------------------------------------------------------------------------- #
# Guard + small shared helpers
# --------------------------------------------------------------------------- #
def _denied(request: Request):
    """Guard every route: is this user allowed, and do our tables exist yet?

    Access is checked explicitly at the top of every route rather than through a
    dependency, so it cannot be defeated by a direct URL and does not depend on an
    exception handler being registered elsewhere.

    Table creation rides along here because it is the one place every route passes
    through. `init_db()` only creates what was registered on Base when it ran, and
    whether that included these tables depends on the entry point — see
    rp_models.ensure_tables().
    """
    RPM.ensure_tables()
    from .. import auth as AUTH
    if not AUTH.group_allowed(request, GROUP):
        return RedirectResponse("/?msg=You+don%27t+have+access+to+Resource+Planning",
                                status_code=303)
    return None


def _back(msg: str, dest: str = "/resource-planning"):
    from urllib.parse import quote_plus
    sep = "&" if "?" in dest else "?"
    return RedirectResponse(f"{dest}{sep}msg={quote_plus(msg[:400])}", status_code=303)


def _filters(start: str, end: str, kind: str, person: str, job: str, trade: str,
             unfilled: str) -> tuple[date, date, dict]:
    """Resolve the filter set, defaulting to the planning window (a little
    history, a lot of look-ahead)."""
    d_start, d_end = RPC.default_window()
    s = _pdate(start) or d_start
    e = _pdate(end) or d_end
    if e < s:
        s, e = e, s
    return s, e, {"start": s.isoformat(), "end": e.isoformat(), "kind": kind or "",
                  "person": person or "", "job": job or "", "trade": trade or "",
                  "unfilled": bool(unfilled)}


def _query(f: dict) -> str:
    from urllib.parse import quote_plus
    return "&".join(f"{k}=" + quote_plus("1" if v is True else str(v))
                    for k, v in f.items() if v)


def _build(db, s: date, e: date, f: dict) -> dict:
    return RPL.build(db, s, e, kind=f["kind"], person=f["person"], job=f["job"],
                     trade=f["trade"], unfilled_only=f["unfilled"])


def _who(request: Request) -> str:
    """Name to record against a staged edit or a push, for the audit trail."""
    u = getattr(request.state, "user", None)
    return getattr(u, "username", None) or "web"


def _save_upload(file: UploadFile, prefix: str) -> Path:
    dest = RP_DIR / f"{prefix}_{datetime.now():%Y%m%d_%H%M%S}_{Path(file.filename).name}"
    with open(dest, "wb") as out:
        shutil.copyfileobj(file.file, out)
    return dest


# --------------------------------------------------------------------------- #
# The picture
# --------------------------------------------------------------------------- #
@router.get("", response_class=HTMLResponse)
def page(request: Request, start: str = "", end: str = "", kind: str = "",
         person: str = "", job: str = "", trade: str = "", unfilled: str = "",
         db: Session = Depends(get_db)):
    if (d := _denied(request)):
        return d
    s, e, f = _filters(start, end, kind, person, job, trade, unfilled)
    data = _build(db, s, e, f)
    return render("resource_planning.html", request, rp=RPC.status(), f=f,
                  qs=_query(f), s=data["summary"], **data)


@router.get("/workbook")
def workbook(request: Request, start: str = "", end: str = "", kind: str = "",
             person: str = "", job: str = "", trade: str = "", unfilled: str = "",
             db: Session = Depends(get_db)):
    """Build and download the workbook for whatever the page is filtered to."""
    if (d := _denied(request)):
        return d
    s, e, f = _filters(start, end, kind, person, job, trade, unfilled)
    data = _build(db, s, e, f)
    scope = ", ".join(f"{k}: {v}" for k, v in f.items()
                      if v and k not in ("start", "end")) or "All jobs, all people"
    name = RPX.default_filename(s, e)
    path = RPX.build_workbook(db, data, RP_DIR / name, scope=scope)
    return FileResponse(
        str(path), filename=name,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# --------------------------------------------------------------------------- #
# Getting data in
# --------------------------------------------------------------------------- #
@router.post("/pull")
def pull(request: Request, start: str = Form(""), end: str = Form(""),
         with_people: str = Form(""), db: Session = Depends(get_db)):
    if (d := _denied(request)):
        return d
    d_start, d_end = RPC.default_window()
    try:
        c = RPC.pull(db, _pdate(start) or d_start, _pdate(end) or d_end,
                     with_people=bool(with_people))
    except (RPC.ProcoreNotConfigured, RPC.NotDiscovered) as ex:
        return _back(str(ex))
    except Exception as ex:  # noqa: BLE001 — show the reason, don't 500 the page
        return _back(f"Pull failed - {type(ex).__name__}: {ex}")
    msg = (f"Pulled {c['assignments']} assignment(s), {c['requests']} request(s), "
           f"{c['updated']} updated, {c['people']} new people")
    if c["held"]:
        msg += f" - {c['held']} row(s) held back: they have unpushed local edits"
    if c["errors"]:
        msg += " - " + "; ".join(c["errors"])
    return _back(msg)


@router.post("/import")
def import_export(request: Request, file: UploadFile = None,
                  default_kind: str = Form("assignment"), db: Session = Depends(get_db)):
    """Drop in a Procore Resource Planning list export - no API access needed."""
    if (d := _denied(request)):
        return d
    if not file or not file.filename:
        return _back("Choose a file first")
    try:
        batch = RPIO.import_export(db, _save_upload(file, "export"),
                                   imported_by=_who(request),
                                   default_kind=default_kind or "assignment")
    except Exception as ex:  # noqa: BLE001
        return _back(f"Import failed - {type(ex).__name__}: {ex}")
    return _back(batch.notes)


@router.post("/upload")
def upload(request: Request, file: UploadFile = None, db: Session = Depends(get_db)):
    """Read back an edited workbook and stage what changed."""
    if (d := _denied(request)):
        return d
    if not file or not file.filename:
        return _back("Choose a file first")
    try:
        res = RPIO.import_roundtrip(db, _save_upload(file, "roundtrip"),
                                    imported_by=_who(request))
    except Exception as ex:  # noqa: BLE001
        return _back(f"Could not read that workbook - {type(ex).__name__}: {ex}")
    msg = (f"Staged {len(res['updates'])} change(s) and {len(res['creates'])} new row(s); "
           f"{res['unchanged']} unchanged")
    if res["skipped"]:
        msg += f", {res['skipped']} skipped"
    if res["problems"]:
        msg += " - " + "; ".join(res["problems"][:4])
    if not (res["updates"] or res["creates"]):
        return _back(msg)
    return _back(msg, "/resource-planning/review")


# --------------------------------------------------------------------------- #
# Who is spare, and putting them to work
# --------------------------------------------------------------------------- #
@router.get("/unassigned", response_class=HTMLResponse)
def unassigned(request: Request, start: str = "", end: str = "", min_gap: str = "",
               db: Session = Depends(get_db)):
    """Who isn't on anything, who has a gap, and the quick-assign form."""
    if (d := _denied(request)):
        return d
    s, e, f = _filters(start, end, "", "", "", "", "")
    gap = _pint(min_gap) or 3
    u = RPL.unassigned(db, s, e, min_gap=gap)
    pool = RPL.people_pool(db)
    projects = (db.query(Project).filter(Project.status != "Archived")
                .order_by(Project.number).all())
    return render("resource_planning_unassigned.html", request, u=u, f=f, min_gap=gap,
                  pool=pool, pool_size=len(pool), projects=projects,
                  requests=RPL.open_requests(db, s, e),
                  default_start=max(s, date.today()).isoformat(),
                  qs=_query(f) + f"&min_gap={gap}")


@router.post("/assign")
def assign(request: Request, people: list[str] = Form([]), start: str = Form(""),
           end: str = Form(""), duration: str = Form(""), unit: str = Form("weeks"),
           request_id: str = Form(""), project_id: str = Form(""),
           job_title: str = Form(""), hours_per_day: str = Form(""),
           percent_allocation: str = Form("100"), work_days: str = Form("1111100"),
           shift_mode: str = Form(""), rotation_on: str = Form("0"),
           rotation_off: str = Form("0"), rotation_anchor: str = Form(""),
           comment: str = Form(""), back: str = Form("/resource-planning/unassigned"),
           db: Session = Depends(get_db)):
    """Assign people to an open request or straight onto a job.

    The stop date comes from an end date if one was given, else from a duration
    counted in working days. Rows are staged for the reviewed push; nothing is
    sent to Procore here.
    """
    if (d := _denied(request)):
        return d
    res = RPL.quick_assign(
        db, people=people, start=_pdate(start), end=_pdate(end),
        duration=_pfloat(duration, 0.0), unit=unit or "weeks",
        request_id=_pint(request_id), project_id=_pint(project_id),
        job_title=job_title.strip(), hours_per_day=_pfloat(hours_per_day, 0.0),
        percent_allocation=_pfloat(percent_allocation, 100.0),
        work_days=work_days if len(work_days or "") == 7 else "1111100",
        # Passed through as-is: "" means "inherit the request's shift/hours",
        # which is not the same as explicitly choosing a working week.
        shift_mode=shift_mode, rotation_on=_pint(rotation_on) or 0,
        rotation_off=_pint(rotation_off) or 0, rotation_anchor=_pdate(rotation_anchor),
        comment=comment.strip(), created_by=_who(request),
    )
    made = res["created"]
    if not made:
        return _back("Nothing assigned - " + "; ".join(res["problems"]), back)
    who = ", ".join(a.person_name for a in made[:4]) + (" ..." if len(made) > 4 else "")
    msg = (f"Assigned {who} - {made[0].job_label}, "
           f"{made[0].start_date} to {made[0].end_date or 'open-ended'}")
    r = res.get("request")
    if r:
        msg += (" - request filled" if r["filled"]
                else f" - request still needs {r['still_needed']}")
    if res["problems"]:
        msg += " - note: " + "; ".join(res["problems"])
    msg += f". {len(made)} row(s) staged - review and push when ready."
    return _back(msg, back)


# --------------------------------------------------------------------------- #
# Review, then push
# --------------------------------------------------------------------------- #
@router.get("/review", response_class=HTMLResponse)
def review(request: Request, db: Session = Depends(get_db)):
    """The change set, before anything is sent. Read-only - writes no audit rows."""
    if (d := _denied(request)):
        return d
    items = RPC.preview(db)
    for it in items:
        it["payload_json"] = json.dumps(it["payload"], default=str)
    history = (db.query(AssignmentPush)
               .order_by(AssignmentPush.pushed_at.desc()).limit(25).all())
    return render("resource_planning_review.html", request,
                  items=[i for i in items if i["ok"]],
                  blocked=[i for i in items if not i["ok"]],
                  unverified=any(i["unverified_endpoint"] for i in items),
                  history=history)


@router.post("/push")
def push(request: Request, ids: list[str] = Form([]), confirm: str = Form(""),
         db: Session = Depends(get_db)):
    """Send the confirmed change set to Procore. Requires an explicit tick."""
    if (d := _denied(request)):
        return d
    dest = "/resource-planning/review"
    if not confirm:
        return _back("Tick the authorisation box to push", dest)
    picked = [int(i) for i in ids if str(i).strip().isdigit()]
    if not picked:
        return _back("Nothing selected to push", dest)
    try:
        res = RPC.push(db, picked, dry_run=False, pushed_by=_who(request))
    except (RPC.ProcoreNotConfigured, RPC.NotDiscovered) as ex:
        return _back(f"Nothing sent - {ex}", dest)
    except Exception as ex:  # noqa: BLE001 — a failed push must not 500 the page
        return _back(f"Push failed - {type(ex).__name__}: {ex}", dest)
    msg = f"Pushed {res['ok']} of {res['attempted']} row(s) to Procore"
    if res["failed"]:
        fails = "; ".join(f"{i['who']}: {i['detail']}" for i in res["items"] if not i["ok"])
        msg += f" - {res['failed']} failed: {fails}"
    return _back(msg, dest)


@router.post("/discard")
def discard(request: Request, confirm: str = Form(""), db: Session = Depends(get_db)):
    """Undo the staged edits - revert changed fields, drop unsent new rows."""
    if (d := _denied(request)):
        return d
    if not confirm:
        return _back("Tick the box to discard", "/resource-planning/review")
    r = RPC.discard_staged(db)
    return _back(f"Reverted {r['reverted']} edit(s), removed {r['deleted']} "
                 "unsent new row(s)")


# --------------------------------------------------------------------------- #
# Endpoint discovery / overrides
# --------------------------------------------------------------------------- #
@router.post("/discover")
def discover(request: Request, db: Session = Depends(get_db)):
    """Probe Procore for the Resource Planning endpoints this tenant serves."""
    if (d := _denied(request)):
        return d
    try:
        r = RPC.discover()
    except RPC.ProcoreNotConfigured as ex:
        return _back(str(ex))
    except Exception as ex:  # noqa: BLE001
        return _back(f"Discovery failed - {type(ex).__name__}: {ex}")
    msg = "Confirmed endpoints for: " + (", ".join(sorted(r["found"])) or "none")
    if r["missing"]:
        msg += (f" - no candidate answered for {', '.join(r['missing'])}. Paste the path "
                "from Procore's Resource Planning API docs into the override box.")
    return _back(msg)


@router.post("/override")
def override(request: Request, entity: str = Form(...), path: str = Form(""),
             db: Session = Depends(get_db)):
    """Pin an endpoint path by hand - a confirmed path from Procore beats a probe."""
    if (d := _denied(request)):
        return d
    if entity not in RPC.ENTITIES:
        return _back("Unknown entity")
    RPC.set_override(entity, path)
    return _back(f"{entity} endpoint " + ("set" if path.strip() else "cleared"))


# --------------------------------------------------------------------------- #
# Crew needs -> individual requests, and the shift board
# --------------------------------------------------------------------------- #
def _titles_and_groups(db) -> tuple[list[str], list[str]]:
    """Job titles and trade groups already in use, for the type-ahead lists."""
    titles = {r[0] for r in db.query(Assignment.job_title).distinct() if r[0]}
    titles |= {r[0] for r in db.query(ResourcePerson.job_title).distinct() if r[0]}
    groups = {r[0] for r in db.query(Assignment.trade_group).distinct() if r[0]}
    groups |= {r[0] for r in db.query(ResourcePerson.trade_group).distinct() if r[0]}
    return sorted(titles), sorted(groups)


def _needs_context(db, project_id, created=None, msg=None) -> dict:
    s, e = RPC.default_window()
    titles, groups = _titles_and_groups(db)
    ctx = {
        "projects": (db.query(Project).filter(Project.status != "Archived")
                     .order_by(Project.number).all()),
        "titles": titles, "groups": groups, "created": created, "default_end": "",
        "request_project": project_id,
        "requests": RPL.open_requests(db, s, e),
        "shift_of": RPL.cycle_label,
    }
    if msg is not None:
        ctx["msg"] = msg
    return ctx


@router.get("/needs", response_class=HTMLResponse)
def needs(request: Request, project_id: str = "", db: Session = Depends(get_db)):
    """The crew-need builder: say what a job needs, get individual requests."""
    if (d := _denied(request)):
        return d
    return render("resource_planning_needs.html", request,
                  **_needs_context(db, _pint(project_id)))


@router.post("/needs/create", response_class=HTMLResponse)
def needs_create(request: Request, project_id: str = Form(""),
                 count: list[str] = Form([]), job_title: list[str] = Form([]),
                 trade_group: list[str] = Form([]), start: list[str] = Form([]),
                 line_end: list[str] = Form([]), end: str = Form(""),
                 duration: str = Form(""), unit: str = Form("weeks"),
                 shift_mode: str = Form("week"), work_days: str = Form("1111100"),
                 rotation_on: str = Form("0"), rotation_off: str = Form("0"),
                 rotation_anchor: str = Form(""), hours_per_day: str = Form("8"),
                 comment: str = Form(""), db: Session = Depends(get_db)):
    """Explode the crew-need lines into one request row per body."""
    if (d := _denied(request)):
        return d
    hpd = _pfloat(hours_per_day, 8.0)
    lines = []
    for i in range(len(count)):
        def at(seq, idx=i):
            return seq[idx] if idx < len(seq) else ""
        lines.append({
            "count": at(count), "job_title": at(job_title), "trade_group": at(trade_group),
            "start": _pdate(at(start)), "end": _pdate(at(line_end)), "hours_per_day": hpd,
        })
    res = RPL.create_requests(
        db, project_id=_pint(project_id), lines=lines, end=_pdate(end),
        duration=_pfloat(duration, 0.0), unit=unit or "weeks",
        work_days=work_days if len(work_days or "") == 7 else "1111100",
        shift_mode=shift_mode or "week", rotation_on=_pint(rotation_on) or 0,
        rotation_off=_pint(rotation_off) or 0, rotation_anchor=_pdate(rotation_anchor),
        comment=comment.strip(), created_by=_who(request),
    )
    if not res["created"]:
        return _back("Nothing created - " + "; ".join(res["problems"]),
                     "/resource-planning/needs")
    msg = (f"Created {len(res['created'])} individual request(s) across "
           f"{len(res['by_line'])} line(s)")
    if res["problems"]:
        msg += " - note: " + "; ".join(res["problems"])
    msg += ". Staged - review and push when ready."
    return render("resource_planning_needs.html", request,
                  **_needs_context(db, _pint(project_id), res["by_line"], msg))


@router.get("/shifts", response_class=HTMLResponse)
def shifts(request: Request, start: str = "", days: str = "", rotation_only: str = "",
           db: Session = Depends(get_db)):
    """Day-by-day shift board - on shift, assigned but off, or free."""
    if (d := _denied(request)):
        return d
    n = min(max(_pint(days) or 28, 7), 56)
    s = _pdate(start) or RPL.monday(date.today())
    e = s + timedelta(days=n - 1)
    board = RPL.shift_board(db, s, e, days_cap=n, rotation_only=bool(rotation_only))
    today = date.today()
    on = off = 0
    for r in board["rows"]:
        cell = r["cells"].get(today)
        if cell:
            on += 1 if cell["state"] == "on" else 0
            off += 1 if cell["state"] == "off" else 0
    return render("resource_planning_shifts.html", request, board=board, days=n,
                  f={"start": s.isoformat(), "end": e.isoformat()},
                  rotation_only=bool(rotation_only), today_on=on, today_off=off,
                  rotation_count=sum(1 for r in board["rows"] if r["rotation"]))
