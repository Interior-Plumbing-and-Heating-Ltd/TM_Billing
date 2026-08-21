"""FastAPI app: routes + server-rendered UI for the IPH T&M Billing tool."""
from __future__ import annotations

import csv
import io
import json
import mimetypes
import re
import shutil
import zipfile
from urllib.parse import quote_plus
from datetime import date, datetime, timedelta
from pathlib import Path

from fastapi import Depends, FastAPI, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import billing as B
from . import budget as BUD
from . import invoicing as INV
from . import manpower as MP
from . import manpower_xlsx as MX
from . import sharepoint as sp
from .database import SessionLocal, UPLOAD_DIR, get_db, init_db
from .ingest import column_maps as cm
from .ingest import assignment_sheet as asheet
from .ingest import procore_api
from .ingest import resource_planning as rp
from .ingest.importers import import_file
from .ingest import rate_builder
from .ingest.job_setup import import_job_setup
from .lem_pdf import build_lem_pdf, merge_package
from .invoice_pdf import build_invoice_pdf
from .models import (
    Assignment, AssignmentPush, Attachment, ClassAlias, ClientInvoice, ClientInvoiceLine, CostEntry,
    DailyLog, EquipmentRate, ImportBatch, LaborRate, MarkupRule, PhaseCode, PhaseSOVMap,
    Project, Projection, RateSet, ResourcePerson, SOVItem, TMTicket,
    COST_CATEGORIES, RATE_TYPES,
)

ATTACH_DIR = UPLOAD_DIR / "attachments"
ATTACH_DIR.mkdir(exist_ok=True)

BASE = Path(__file__).resolve().parent
app = FastAPI(title="IPH T&M Material Billing")
app.mount("/static", StaticFiles(directory=str(BASE / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE / "templates"))
templates.env.filters["money"] = lambda v: f"${v:,.2f}" if v is not None else ""
templates.env.filters["num"] = lambda v: f"{v:,.1f}" if v is not None else ""


def _nav_projects():
    """Project list for the persistent top-nav switcher (used on every page)."""
    db = SessionLocal()
    try:
        return [{"id": p.id, "number": p.number, "name": p.name}
                for p in db.query(Project).filter(Project.status != "Archived").order_by(Project.number).all()]
    finally:
        db.close()


templates.env.globals["nav_projects"] = _nav_projects


@app.on_event("startup")
def _startup():
    init_db()


def _pdate(s: str | None):
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        return None


def _pint(v):
    """Parse an int from a form/query value, or None — never raises (a bad
    ticket_id in a stale/edited URL degrades to 'no filter' instead of a 500)."""
    try:
        return int(v) if (v is not None and str(v).strip()) else None
    except (TypeError, ValueError):
        return None


def _pfloat(v, default=0.0):
    """Parse a float from a form value, or the default — never raises."""
    try:
        s = str(v).strip() if v is not None else ""
        return float(s) if s else default
    except (TypeError, ValueError):
        return default


def render(name, request, **ctx):
    ctx.setdefault("msg", request.query_params.get("msg", ""))
    ctx.setdefault("cats", COST_CATEGORIES)
    return templates.TemplateResponse(request, name, ctx)


def get_project(db, pid) -> Project | None:
    return db.get(Project, pid)


def _rate_back(next: str, rsid, msg: str):
    """Redirect after a rate edit — back to the project rates tab if we came from
    there (next), otherwise the global rate-set page."""
    dest = next or f"/rates/{rsid}"
    sep = "&" if "?" in dest else "?"
    return RedirectResponse(f"{dest}{sep}msg={msg}", status_code=303)


# --------------------------------------------------------------------------- #
# Dashboard
# --------------------------------------------------------------------------- #
@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, archived: str = "", db: Session = Depends(get_db)):
    show_archived = bool(archived)
    q = db.query(Project)
    q = q.filter(Project.status == "Archived") if show_archived else q.filter(Project.status != "Archived")
    projects = q.order_by(Project.number).all()
    archived_count = db.query(func.count(Project.id)).filter(Project.status == "Archived").scalar()
    cards = []
    portfolio = {"contract": 0.0, "cost": 0.0, "billed": 0.0}
    for p in projects:
        roll = B.rollup_to_sov(db, p.id)
        cards.append({"p": p, "cost": roll["total_cost"], "billed": roll["total_billed"]})
        portfolio["contract"] += p.contract_value
        portfolio["cost"] += roll["total_cost"]
        portfolio["billed"] += roll["total_billed"]
    rate_sets = db.query(RateSet).order_by(RateSet.name).all()
    return render("dashboard.html", request, cards=cards, portfolio=portfolio,
                  rate_sets=rate_sets, procore_ready=procore_api.is_configured(),
                  show_archived=show_archived, archived_count=archived_count)


@app.post("/project/{pid}/archive")
def archive_project(pid: int, db: Session = Depends(get_db)):
    p = get_project(db, pid)
    if p:
        p.status = "Archived"
        db.commit()
    return RedirectResponse("/?msg=Project+archived", status_code=303)


@app.post("/project/{pid}/unarchive")
def unarchive_project(pid: int, db: Session = Depends(get_db)):
    p = get_project(db, pid)
    if p:
        p.status = "Active"
        db.commit()
    return RedirectResponse(f"/project/{pid}?msg=Project+reactivated", status_code=303)


# --------------------------------------------------------------------------- #
# Connect Procore
# --------------------------------------------------------------------------- #
@app.get("/procore", response_class=HTMLResponse)
def procore_page(request: Request, db: Session = Depends(get_db)):
    status = procore_api.config_status()
    projects = db.query(Project).filter(Project.status != "Archived").order_by(Project.number).all()
    return render("procore.html", request, status=status, projects=projects)


@app.post("/procore/save")
def procore_save(base: str = Form(""), company_id: str = Form(""), client_id: str = Form(""),
                 client_secret: str = Form(""), db: Session = Depends(get_db)):
    procore_api.save_credentials(base=base, company_id=company_id, client_id=client_id,
                                 client_secret=(client_secret or None))
    return RedirectResponse("/procore?msg=Credentials+saved+on+this+machine", status_code=303)


@app.post("/procore/test")
def procore_test(db: Session = Depends(get_db)):
    r = procore_api.test_connection()
    return RedirectResponse(f"/procore?msg={quote_plus(r['message'])}", status_code=303)


@app.post("/project/{pid}/procore_id")
def set_project_procore_id(pid: int, procore_project_id: str = Form(""), db: Session = Depends(get_db)):
    p = get_project(db, pid)
    if p:
        p.procore_project_id = procore_project_id.strip()
        db.commit()
    return RedirectResponse("/procore?msg=Project+mapping+saved", status_code=303)


@app.post("/project")
def create_project(number: str = Form(...), name: str = Form(...), gc: str = Form(""),
                   client: str = Form(""), contract_value: float = Form(0.0),
                   procore_project_id: str = Form(""), spectrum_job: str = Form(""),
                   rate_set_id: str = Form(""), db: Session = Depends(get_db)):
    if db.query(Project).filter(Project.number == number).first():
        return RedirectResponse(f"/?msg=Project+{number}+already+exists", status_code=303)
    p = Project(number=number, name=name, gc=gc, client=client, contract_value=contract_value,
                procore_project_id=procore_project_id, spectrum_job=spectrum_job,
                rate_set_id=int(rate_set_id) if rate_set_id else None)
    db.add(p); db.commit()
    return RedirectResponse(f"/project/{p.id}?msg=Project+created", status_code=303)


# --------------------------------------------------------------------------- #
# Project overview
# --------------------------------------------------------------------------- #
@app.get("/project/{pid}", response_class=HTMLResponse)
def project_view(pid: int, request: Request, db: Session = Depends(get_db)):
    p = get_project(db, pid)
    if not p:
        return RedirectResponse("/?msg=Not+found", status_code=303)
    summary = B.summarize_by_category(db, pid)
    roll = B.rollup_to_sov(db, pid)
    bud = BUD.budget_report(db, pid)
    logs = db.query(DailyLog).filter(DailyLog.project_id == pid).order_by(DailyLog.log_date.desc()).limit(5).all()
    batches = db.query(ImportBatch).filter(ImportBatch.project_id == pid).order_by(ImportBatch.imported_at.desc()).limit(8).all()
    entry_count = db.query(func.count(CostEntry.id)).filter(CostEntry.project_id == pid).scalar()
    rate_sets = db.query(RateSet).order_by(RateSet.name).all()
    return render("project.html", request, p=p, summary=summary, roll=roll, bud=bud,
                  logs=logs, batches=batches, entry_count=entry_count, rate_sets=rate_sets,
                  procore_ready=procore_api.is_configured())


@app.get("/project/{pid}/workflow", response_class=HTMLResponse)
def project_workflow(pid: int, request: Request, db: Session = Depends(get_db)):
    """Guided life-cycle walkthrough — the whole T&M process for a job, step by
    step, with a live status chip per step and a button that jumps to the action."""
    p = get_project(db, pid)
    if not p:
        return RedirectResponse("/?msg=Not+found", status_code=303)

    def n(model, *filters):
        return db.query(func.count(model.id)).filter(
            model.project_id == pid, *filters).scalar() or 0

    st = {
        "rate_set": bool(p.rate_set_id),
        "procore_id": bool(p.procore_project_id),
        "procore_ready": procore_api.is_configured(),
        "sov": n(SOVItem),
        "phases": n(PhaseCode),
        "maps": n(PhaseSOVMap),
        "mapped_phases": db.query(func.count(func.distinct(PhaseSOVMap.phase_code_id)))
            .filter(PhaseSOVMap.project_id == pid).scalar() or 0,
        "entries": n(CostEntry),
        "dailylogs": n(DailyLog),
        "labour_actual": n(CostEntry, CostEntry.category == "L", CostEntry.cost_basis == "actual"),
        "tickets": n(TMTicket),
        "posted": n(SOVItem, SOVItem.billed_to_date > 0),
        "invoices": n(ClientInvoice),
        "projections": n(Projection),
    }
    return render("workflow.html", request, p=p, st=st)


# --------------------------------------------------------------------------- #
# Import
# --------------------------------------------------------------------------- #
@app.get("/project/{pid}/summary", response_class=HTMLResponse)
def project_summary(pid: int, request: Request, db: Session = Depends(get_db)):
    p = get_project(db, pid)
    if not p:
        return RedirectResponse("/?msg=Not+found", status_code=303)
    ms = B.master_summary(db, pid)
    return render("summary.html", request, p=p, ms=ms)


@app.get("/project/{pid}/reconcile", response_class=HTMLResponse)
def project_reconcile(pid: int, request: Request, db: Session = Depends(get_db)):
    p = get_project(db, pid)
    if not p:
        return RedirectResponse("/?msg=Not+found", status_code=303)
    rec = B.labour_reconciliation(db, pid)
    return render("reconcile.html", request, p=p, rec=rec)


@app.get("/project/{pid}/summary.csv")
def project_summary_csv(pid: int, db: Session = Depends(get_db)):
    ms = B.master_summary(db, pid)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["LME #", "Title", "Period", "Status", "Labour hrs", "Labour cost", "Equipment",
                "Materials", "Subcontract", "Other", "LOA/Travel", "Total cost", "Billed",
                "Margin", "Margin %", "Labour est.", "Labour actual", "Billed to date"])
    for r in ms["rows"]:
        w.writerow([r["label"], r["title"], r["period"], r["status"], r["labour_hours"],
                    r["labour_cost"], r["equip_cost"], r["material"], r["sub"], r["other"],
                    r["loa_travel"], r["total_cost"], r["billed"], r["margin"], r["margin_pct"],
                    r["labour_est"], r["labour_actual"], r["billed_to_date"]])
    t = ms["totals"]
    w.writerow(["TOTAL", "", "", "", t["labour_hours"], t["labour_cost"], t["equip_cost"],
                t["material"], t["sub"], t["other"], t["loa_travel"], t["total_cost"], t["billed"],
                t["margin"], t["margin_pct"], t["labour_est"], t["labour_actual"], ""])
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=LME_master_summary_{pid}.csv"})


@app.get("/project/{pid}/rates", response_class=HTMLResponse)
def project_rates(pid: int, request: Request, db: Session = Depends(get_db)):
    p = get_project(db, pid)
    if not p:
        return RedirectResponse("/?msg=Not+found", status_code=303)
    rs = B.resolve_rate_set(db, p)
    labor, equip, markup, projects_on = [], [], {}, []
    if rs:
        labor = db.query(LaborRate).filter(LaborRate.rate_set_id == rs.id).order_by(LaborRate.bill_rate.desc()).all()
        equip = db.query(EquipmentRate).filter(EquipmentRate.rate_set_id == rs.id).order_by(EquipmentRate.category, EquipmentRate.class_name).all()
        markup = {m.cost_category: m.markup_pct for m in db.query(MarkupRule).filter(MarkupRule.rate_set_id == rs.id).all()}
        projects_on = db.query(Project).filter(Project.rate_set_id == rs.id).all()
    rate_sets = db.query(RateSet).order_by(RateSet.name).all()
    return render("rate_set.html", request, rs=rs, labor=labor, equip=equip, markup=markup,
                  projects=projects_on, p=p, rate_sets=rate_sets)


@app.get("/project/{pid}/import", response_class=HTMLResponse)
def import_page(pid: int, request: Request, db: Session = Depends(get_db)):
    p = get_project(db, pid)
    maps = cm.get_maps()
    sources = [(k, v.get("kind", "")) for k, v in maps.items()]
    batches = db.query(ImportBatch).filter(ImportBatch.project_id == pid).order_by(ImportBatch.imported_at.desc()).all()
    return render("import.html", request, p=p, sources=sources, batches=batches,
                  procore_ready=procore_api.is_configured())


@app.post("/project/{pid}/import/upload")
async def import_upload(pid: int, source: str = Form(...), sheet: str = Form(""),
                        file: UploadFile = None, db: Session = Depends(get_db)):
    p = get_project(db, pid)
    if not file or not file.filename:
        return RedirectResponse(f"/project/{pid}/import?msg=No+file+selected", status_code=303)
    dest = UPLOAD_DIR / f"{pid}_{datetime.utcnow():%Y%m%d%H%M%S}_{file.filename}"
    with open(dest, "wb") as f:
        shutil.copyfileobj(file.file, f)
    try:
        b = import_file(db, pid, source, str(dest), file.filename,
                        imported_by="web", sheet=sheet or None)
        msg = f"{file.filename}: {b.row_count}+imported,+{b.skipped}+skipped"
    except Exception as e:  # noqa: BLE001
        msg = f"Import+error:+{type(e).__name__}:+{e}"
    return RedirectResponse(f"/project/{pid}/import?msg={msg}", status_code=303)


@app.post("/project/{pid}/import/samples")
def import_samples(pid: int, db: Session = Depends(get_db)):
    from .seed import SAMPLE_IMPORTS, SAMPLES
    n = 0
    for source, fname in SAMPLE_IMPORTS:
        fp = SAMPLES / fname
        if fp.exists():
            b = import_file(db, pid, source, str(fp), fname, imported_by="web-sample")
            n += b.row_count
    return RedirectResponse(f"/project/{pid}/import?msg=Loaded+samples:+{n}+rows", status_code=303)


@app.post("/project/{pid}/import/procore")
def import_procore(pid: int, kinds: list[str] = Form([]), start: str = Form(""),
                   end: str = Form(""), db: Session = Depends(get_db)):
    p = get_project(db, pid)
    if not p.procore_project_id:
        return RedirectResponse(f"/project/{pid}/import?msg=Set+Procore+project+id+first", status_code=303)
    if not procore_api.is_configured():
        return RedirectResponse(f"/project/{pid}/import?msg=Connect+Procore+first+(Connect+Procore+page)", status_code=303)
    s, e = _pdate(start), _pdate(end)
    total, ok_parts, fails = 0, [], []
    # isolate each feed so one endpoint (e.g. a project with no Daily Log tool -> 404,
    # or missing project permission -> 403) doesn't abort the others.
    for feed in (kinds or ["time", "equipment", "dailylog"]):
        try:
            batches = procore_api.pull(db, pid, p.procore_project_id, [feed], s, e, imported_by="web-procore")
            n = sum(b.row_count for b in batches)
            total += n
            ok_parts.append(f"{feed} {n}")
        except procore_api.ProcoreNotConfigured:
            db.rollback()
            fails.append(f"{feed}: not configured")
        except Exception as ex:  # noqa: BLE001
            db.rollback()
            code = getattr(getattr(ex, "response", None), "status_code", None)
            hint = {403: "no project access", 404: "not available for this project",
                    429: "rate-limited, try again shortly"}.get(code, type(ex).__name__)
            fails.append(f"{feed}: {('HTTP '+str(code)+' — '+hint) if code else hint}")
    msg = f"Pulled {total} new row(s)"
    if ok_parts:
        msg += " (" + ", ".join(ok_parts) + ")"
    if fails:
        msg += " · skipped: " + "; ".join(fails)
    return RedirectResponse(f"/project/{pid}/import?msg={quote_plus(msg)}", status_code=303)


@app.post("/project/{pid}/import/procore_phases")
def import_procore_phases(pid: int, db: Session = Depends(get_db)):
    """Pull the project's cost-code list from Procore and create phase codes."""
    p = get_project(db, pid)
    back = f"/project/{pid}/mapping"
    if not p.procore_project_id:
        return RedirectResponse(f"{back}?msg=Set+Procore+project+id+first+(Connect+Procore+page)", status_code=303)
    if not procore_api.is_configured():
        return RedirectResponse(f"{back}?msg=Connect+Procore+first+(Connect+Procore+page)", status_code=303)
    try:
        r = procore_api.pull_cost_codes(db, pid, p.procore_project_id)
        msg = (f"Imported {r['created']} phase code(s) from Procore"
               + (f", {r['skipped']} already present" if r["skipped"] else "")
               + ". Review each code's category and TM/LS, then map to SOV.")
    except Exception as ex:  # noqa: BLE001
        db.rollback()
        code = getattr(getattr(ex, "response", None), "status_code", None)
        hint = {403: "no project access", 404: "cost codes not available for this project",
                429: "rate-limited, try again shortly"}.get(code, type(ex).__name__)
        msg = "Procore phase-code import failed: " + (f"HTTP {code} — {hint}" if code else hint)
    return RedirectResponse(f"{back}?msg={quote_plus(msg)}", status_code=303)


# --------------------------------------------------------------------------- #
# Mapping (phase codes, SOV, phase->SOV allocations)
# --------------------------------------------------------------------------- #
@app.get("/project/{pid}/mapping", response_class=HTMLResponse)
def mapping_page(pid: int, request: Request, db: Session = Depends(get_db)):
    p = get_project(db, pid)
    phases = db.query(PhaseCode).filter(PhaseCode.project_id == pid).order_by(PhaseCode.code).all()
    sovs = db.query(SOVItem).filter(SOVItem.project_id == pid).order_by(SOVItem.sort_order).all()
    maps = db.query(PhaseSOVMap).filter(PhaseSOVMap.project_id == pid).all()
    # allocation totals per phase for validation
    alloc_by_phase: dict[int, float] = {}
    map_rows = []
    sov_lookup = {s.id: s for s in sovs}
    phase_lookup = {ph.id: ph for ph in phases}
    for m in maps:
        alloc_by_phase[m.phase_code_id] = alloc_by_phase.get(m.phase_code_id, 0.0) + m.allocation_pct
        map_rows.append({"m": m, "phase": phase_lookup.get(m.phase_code_id),
                         "sov": sov_lookup.get(m.sov_item_id)})
    # phases missing a mapping
    mapped_phase_ids = {m.phase_code_id for m in maps}
    unmapped = [ph for ph in phases if ph.id not in mapped_phase_ids]
    # per-phase quick single-line map (the common case: whole phase -> one SOV,
    # category "all", 100%). Anything else (a split, a category-scoped map, or an
    # allocation != 100) is flagged 'custom' so the quick dropdown doesn't clobber it.
    maps_by_phase: dict[int, list] = {}
    for m in maps:
        maps_by_phase.setdefault(m.phase_code_id, []).append(m)
    quick_map: dict[int, dict] = {}
    for ph in phases:
        ms = maps_by_phase.get(ph.id, [])
        all_cat = [m for m in ms if not (m.cost_category or "")]
        simple = (len(ms) == 1 and len(all_cat) == 1
                  and abs((all_cat[0].allocation_pct or 0) - 100) < 0.01)
        quick_map[ph.id] = {"sov_id": all_cat[0].sov_item_id if simple else None,
                            "custom": bool(ms) and not simple, "n": len(ms)}
    return render("mapping.html", request, p=p, phases=phases, sovs=sovs,
                  map_rows=map_rows, alloc_by_phase=alloc_by_phase, unmapped=unmapped,
                  quick_map=quick_map)


@app.post("/project/{pid}/import/jobsetup")
async def import_jobsetup(pid: int, file: UploadFile = None, replace: str = Form(""),
                          default_billing_type: str = Form("TM"), tm_codes: str = Form(""),
                          db: Session = Depends(get_db)):
    if not file or not file.filename:
        return RedirectResponse(f"/project/{pid}/mapping?msg=No+file+selected", status_code=303)
    dest = UPLOAD_DIR / f"jobsetup_{pid}_{datetime.utcnow():%Y%m%d%H%M%S}_{file.filename}"
    with open(dest, "wb") as f:
        shutil.copyfileobj(file.file, f)
    try:
        codes = [c for c in re.split(r"[,\s]+", tm_codes) if c] if tm_codes else None
        r = import_job_setup(db, pid, str(dest), replace=bool(replace),
                             default_billing_type=default_billing_type, tm_codes=codes)
        # refresh contract value from SOV total
        p = get_project(db, pid)
        p.contract_value = round(sum(s.scheduled_value for s in
                                     db.query(SOVItem).filter(SOVItem.project_id == pid).all()), 2)
        db.commit()
        msg = f"Loaded+{r['sov']}+SOV+lines,+{r['phases']}+phases,+{r['maps']}+mappings"
    except Exception as e:  # noqa: BLE001
        msg = f"Job-setup+import+error:+{type(e).__name__}:+{e}"
    return RedirectResponse(f"/project/{pid}/mapping?msg={msg}", status_code=303)


@app.post("/project/{pid}/sov/add")
def add_sov(pid: int, sov_number: str = Form(...), description: str = Form(""),
            scheduled_value: float = Form(0.0), sort_order: int = Form(0),
            db: Session = Depends(get_db)):
    db.add(SOVItem(project_id=pid, sov_number=sov_number, description=description,
                   scheduled_value=scheduled_value, sort_order=sort_order))
    db.commit()
    return RedirectResponse(f"/project/{pid}/mapping?msg=SOV+line+added", status_code=303)


@app.post("/project/{pid}/phase/add")
def add_phase(pid: int, code: str = Form(...), description: str = Form(""),
              cost_category: str = Form("L"), budget_hours: float = Form(0.0),
              budget_cost: float = Form(0.0), billable: str = Form("on"),
              billing_type: str = Form("TM"), db: Session = Depends(get_db)):
    if db.query(PhaseCode).filter(PhaseCode.project_id == pid, PhaseCode.code == code).first():
        return RedirectResponse(f"/project/{pid}/mapping?msg=Phase+exists", status_code=303)
    db.add(PhaseCode(project_id=pid, code=code, description=description,
                     cost_category=cost_category, budget_hours=budget_hours,
                     budget_cost=budget_cost, billable=bool(billable),
                     billing_type=("LS" if billing_type == "LS" else "TM")))
    db.commit()
    return RedirectResponse(f"/project/{pid}/mapping?msg=Phase+added", status_code=303)


@app.post("/project/{pid}/phase/{phid}/billable")
def toggle_phase_billable(pid: int, phid: int, db: Session = Depends(get_db)):
    ph = db.get(PhaseCode, phid)
    if ph:
        ph.billable = not ph.billable
        db.commit()
    return RedirectResponse(f"/project/{pid}/mapping?msg=Phase+{'billable' if ph and ph.billable else 'non-billable'}", status_code=303)


@app.post("/project/{pid}/phase/{phid}/billing_type")
def toggle_phase_billing_type(pid: int, phid: int, db: Session = Depends(get_db)):
    ph = db.get(PhaseCode, phid)
    if ph:
        ph.billing_type = "LS" if ph.billing_type == "TM" else "TM"
        db.commit()
    return RedirectResponse(f"/project/{pid}/mapping?msg=Phase+set+to+{ph.billing_type if ph else ''}", status_code=303)


@app.post("/project/{pid}/phases/billing_type_bulk")
def bulk_billing_type(pid: int, value: str = Form(...), db: Session = Depends(get_db)):
    bt = "LS" if value == "LS" else "TM"
    db.query(PhaseCode).filter(PhaseCode.project_id == pid).update({PhaseCode.billing_type: bt}, synchronize_session=False)
    db.commit()
    return RedirectResponse(f"/project/{pid}/mapping?msg=All+phases+set+to+{bt}", status_code=303)


@app.post("/project/{pid}/map/add")
def add_map(pid: int, phase_code_id: int = Form(...), sov_item_id: int = Form(...),
            cost_category: str = Form(""), allocation_pct: float = Form(100.0),
            db: Session = Depends(get_db)):
    db.add(PhaseSOVMap(project_id=pid, phase_code_id=phase_code_id, sov_item_id=sov_item_id,
                       cost_category=cost_category, allocation_pct=allocation_pct))
    db.commit()
    return RedirectResponse(f"/project/{pid}/mapping?msg=Mapping+added", status_code=303)


@app.post("/project/{pid}/phase/{phid}/map_quick")
def map_quick(pid: int, phid: int, sov_item_id: str = Form(""), db: Session = Depends(get_db)):
    """Quick per-phase mapping: point a whole phase at one SOV line (category=all,
    100%), or unmap it. Refuses to touch a phase that already has a split or a
    category-scoped mapping ('custom') — those are edited in the mappings table —
    so a stale page or a concurrent edit can never silently collapse a real split.
    This server-side guard mirrors the client-side one in mapping_page/quick_map."""
    ph = db.get(PhaseCode, phid)
    if not ph or ph.project_id != pid:
        return RedirectResponse(f"/project/{pid}/mapping?msg=Phase+not+found", status_code=303)
    # resolve the target SOV first (empty = unmap); reject bad/foreign ids before mutating
    sid = (sov_item_id or "").strip()
    sov = None
    if sid:
        sov = db.get(SOVItem, int(sid)) if sid.isdecimal() else None
        if not sov or sov.project_id != pid:
            return RedirectResponse(f"/project/{pid}/mapping?msg=SOV+line+not+found#phasecodes",
                                    status_code=303)
    # only manage 'simple' phases (0 or 1 clean 100% all-category map)
    ms = db.query(PhaseSOVMap).filter(PhaseSOVMap.project_id == pid,
                                      PhaseSOVMap.phase_code_id == phid).all()
    all_cat = [m for m in ms if not (m.cost_category or "")]
    simple = (len(ms) == 1 and len(all_cat) == 1
              and abs((all_cat[0].allocation_pct or 0) - 100) < 0.01)
    if ms and not simple:
        return RedirectResponse(
            f"/project/{pid}/mapping?msg={quote_plus(ph.code + ' has a split/category mapping — edit it in the mappings table')}#mappings",
            status_code=303)
    for m in all_cat:  # 0 or 1 rows in this branch
        db.delete(m)
    label = f"{ph.code} unmapped"
    if sov:
        db.add(PhaseSOVMap(project_id=pid, phase_code_id=phid, sov_item_id=sov.id,
                           cost_category="", allocation_pct=100.0))
        label = f"{ph.code} → {sov.sov_number}"
    db.commit()
    return RedirectResponse(f"/project/{pid}/mapping?msg={quote_plus('Mapped ' + label)}#phasecodes",
                            status_code=303)


@app.post("/project/{pid}/map/{mid}/delete")
def del_map(pid: int, mid: int, db: Session = Depends(get_db)):
    m = db.get(PhaseSOVMap, mid)
    if m:
        db.delete(m); db.commit()
    return RedirectResponse(f"/project/{pid}/mapping?msg=Mapping+removed", status_code=303)


# --------------------------------------------------------------------------- #
# Billing
# --------------------------------------------------------------------------- #
@app.get("/project/{pid}/billing", response_class=HTMLResponse)
def billing_page(pid: int, request: Request, start: str = "", end: str = "",
                 ticket_id: str = "", db: Session = Depends(get_db)):
    p = get_project(db, pid)
    tid = _pint(ticket_id)
    s, e = _pdate(start), _pdate(end)
    summary = B.summarize_by_category(db, pid, s, e, tid)
    roll = B.rollup_to_sov(db, pid, s, e, tid)
    tickets = db.query(TMTicket).filter(TMTicket.project_id == pid).order_by(TMTicket.id.desc()).all()
    return render("billing.html", request, p=p, summary=summary, roll=roll,
                  tickets=tickets, start=start, end=end, ticket_id=ticket_id)


def _next_ticket_number(db, project_id, prefix="TM-") -> str:
    """Next sequential ticket number for a project, e.g. TM-001, TM-002.
    Only counts the TM- sequence, so a one-off custom number doesn't shift it."""
    existing = [(t.ticket_number or "").strip() for t in
                db.query(TMTicket.ticket_number).filter(TMTicket.project_id == project_id).all()]
    pat = re.compile(r"^" + re.escape(prefix) + r"0*(\d+)$", re.I)
    seq = [int(m.group(1)) for tn in existing for m in [pat.match(tn)] if m]
    nxt = (max(seq) + 1) if seq else 1
    taken = set(existing)
    while f"{prefix}{nxt:03d}" in taken:
        nxt += 1
    return f"{prefix}{nxt:03d}"


@app.post("/project/{pid}/ticket/add")
def add_ticket(pid: int, ticket_number: str = Form(""), title: str = Form(""),
               description: str = Form(""), period_start: str = Form(""),
               period_end: str = Form(""), db: Session = Depends(get_db)):
    p = get_project(db, pid)
    prefix = f"{p.number}-TM-" if p and p.number else "TM-"
    ticket_number = ticket_number.strip() or _next_ticket_number(db, pid, prefix)
    t = TMTicket(project_id=pid, ticket_number=ticket_number, title=title, description=description,
                 period_start=_pdate(period_start), period_end=_pdate(period_end))
    db.add(t); db.commit()
    # auto-assign unassigned entries in the period to this ticket
    if t.period_start and t.period_end:
        (db.query(CostEntry)
         .filter(CostEntry.project_id == pid, CostEntry.ticket_id.is_(None),
                 CostEntry.work_date >= t.period_start, CostEntry.work_date <= t.period_end)
         .update({CostEntry.ticket_id: t.id}, synchronize_session=False))
        db.commit()
    return RedirectResponse(f"/project/{pid}/ticket/{t.id}?msg=Ticket+created", status_code=303)


@app.get("/project/{pid}/ticket/{tid}", response_class=HTMLResponse)
def ticket_view(pid: int, tid: int, request: Request, db: Session = Depends(get_db)):
    p = get_project(db, pid)
    t = db.get(TMTicket, tid)
    summary = B.summarize_by_category(db, pid, ticket_id=tid)
    roll = B.rollup_to_sov(db, pid, ticket_id=tid)
    entries = db.query(CostEntry).filter(CostEntry.ticket_id == tid).order_by(CostEntry.work_date, CostEntry.category).all()
    ctx = B.rate_context(db, pid)
    rows = [{"e": e, "billed": B.bill_entry(ctx, e)[1]} for e in entries]
    logs = []
    if t and t.period_start and t.period_end:
        logs = db.query(DailyLog).filter(DailyLog.project_id == pid,
                                         DailyLog.log_date >= t.period_start,
                                         DailyLog.log_date <= t.period_end).order_by(DailyLog.log_date).all()
    atts = _ticket_attachments(db, pid, tid)
    return render("ticket.html", request, p=p, t=t, summary=summary, roll=roll, rows=rows,
                  logs=logs, attachments=atts, rate_types=RATE_TYPES)


@app.post("/project/{pid}/ticket/{tid}/status")
def ticket_status(pid: int, tid: int, status: str = Form(...), signed_by: str = Form(""),
                  db: Session = Depends(get_db)):
    t = db.get(TMTicket, tid)
    if t:
        t.status = status
        t.signed_by = signed_by
        db.commit()
    return RedirectResponse(f"/project/{pid}/ticket/{tid}?msg=Status+updated", status_code=303)


@app.post("/project/{pid}/sov/post")
def post_to_sov(pid: int, start: str = Form(""), end: str = Form(""), ticket_id: str = Form(""),
                db: Session = Depends(get_db)):
    """Post the period's billed amounts to each SOV line's billed-to-date (progress)."""
    tid = _pint(ticket_id)
    roll = B.rollup_to_sov(db, pid, _pdate(start), _pdate(end), tid)
    posted = 0.0
    for r in roll["sov"]:
        if r["this_period"]:
            s = db.get(SOVItem, r["id"])
            s.billed_to_date = round((s.billed_to_date or 0.0) + r["this_period"], 2)
            posted += r["this_period"]
    if tid:
        t = db.get(TMTicket, tid)
        if t and t.status in ("Draft", "Submitted", "Approved"):
            t.status = "Invoiced"
    db.commit()
    return RedirectResponse(f"/project/{pid}/billing?msg=Posted+{posted:,.2f}+to+SOV+progress"
                            f"&start={start}&end={end}&ticket_id={ticket_id}", status_code=303)


@app.post("/project/{pid}/sov/reset_progress")
def reset_sov_progress(pid: int, db: Session = Depends(get_db)):
    db.query(SOVItem).filter(SOVItem.project_id == pid).update({SOVItem.billed_to_date: 0.0})
    db.commit()
    return RedirectResponse(f"/project/{pid}/billing?msg=SOV+progress+reset", status_code=303)


# --------------------------------------------------------------------------- #
# Client invoices (month-end billing OUT to the client / AR)
# --------------------------------------------------------------------------- #
@app.get("/project/{pid}/clientinvoices", response_class=HTMLResponse)
def client_invoices_page(pid: int, request: Request, start: str = "", end: str = "",
                         ticket_id: str = "", holdback: str = "", gst: str = "",
                         db: Session = Depends(get_db)):
    p = get_project(db, pid)
    if not p:
        return RedirectResponse("/?msg=Not+found", status_code=303)
    invoices = (db.query(ClientInvoice).filter(ClientInvoice.project_id == pid)
                .order_by(ClientInvoice.id.desc()).all())
    tickets = db.query(TMTicket).filter(TMTicket.project_id == pid).order_by(TMTicket.id.desc()).all()
    # live preview of what a "generate" for the current filter + holdback/GST would bill.
    # holdback/gst default to the project settings but can be overridden here so the
    # preview total (and the confirm dialog) match exactly what gets generated.
    tid = _pint(ticket_id)
    eff_hb, eff_gst = INV.clamp_pcts(_pfloat(holdback, p.holdback_pct or 0.0),
                                     _pfloat(gst, p.gst_pct or 0.0))
    preview = INV.build_invoice_data(db, pid, _pdate(start), _pdate(end), tid)
    ptot = INV.compute_totals(preview["subtotal"], eff_hb, eff_gst)
    ar = {"issued": round(sum(i.total_due for i in invoices if i.status in ("Issued", "Paid")), 2),
          "outstanding": round(sum(i.total_due for i in invoices if i.status == "Issued"), 2),
          "count": len(invoices)}
    return render("client_invoices.html", request, p=p, invoices=invoices, tickets=tickets,
                  start=start, end=end, ticket_id=ticket_id, preview=preview, ptot=ptot, ar=ar,
                  eff_hb=eff_hb, eff_gst=eff_gst)


@app.post("/project/{pid}/invoice_settings")
def save_invoice_settings(pid: int, bill_to: str = Form(""), holdback_pct: float = Form(10.0),
                          gst_pct: float = Form(5.0), db: Session = Depends(get_db)):
    p = get_project(db, pid)
    if p:
        p.bill_to = bill_to.strip()
        p.holdback_pct = max(0.0, holdback_pct)
        p.gst_pct = max(0.0, gst_pct)
        db.commit()
    return RedirectResponse(f"/project/{pid}/clientinvoices?msg=Billing+defaults+saved", status_code=303)


@app.post("/project/{pid}/clientinvoices/generate")
def generate_client_invoice(pid: int, invoice_date: str = Form(""), start: str = Form(""),
                            end: str = Form(""), ticket_id: str = Form(""),
                            holdback_pct: str = Form(""), gst_pct: str = Form(""),
                            bill_to: str = Form(""), notes: str = Form(""),
                            post_to_sov: str = Form(""), db: Session = Depends(get_db)):
    p = get_project(db, pid)
    if not p:
        return RedirectResponse("/?msg=Not+found", status_code=303)
    tid = _pint(ticket_id)
    s, e = _pdate(start), _pdate(end)
    keep = f"&start={start}&end={end}&ticket_id={ticket_id}"

    def back(msg):
        return RedirectResponse(f"/project/{pid}/clientinvoices?msg={quote_plus(msg)}{keep}", status_code=303)

    # snapshot BEFORE any posting so 'previously billed' reflects the pre-invoice state
    data = INV.build_invoice_data(db, pid, s, e, tid)
    if data["subtotal"] <= 0:
        return back("Nothing to invoice for that period — check the dates/ticket and SOV mapping")
    # block accidental double-billing: a period that overlaps an existing (non-void) invoice
    if s and e:
        clash = (db.query(ClientInvoice)
                 .filter(ClientInvoice.project_id == pid, ClientInvoice.status != "Void",
                         ClientInvoice.period_start.isnot(None), ClientInvoice.period_end.isnot(None),
                         ClientInvoice.period_start <= e, ClientInvoice.period_end >= s)
                 .first())
        if clash:
            return back(f"Period overlaps invoice {clash.number} ({clash.period_start} to {clash.period_end}). "
                        "Void or delete it first, or pick a non-overlapping period.")
    # parse + clamp the percentages (compute_totals clamps too and returns the used values)
    hb = _pfloat(holdback_pct, p.holdback_pct or 0.0)
    gst = _pfloat(gst_pct, p.gst_pct or 0.0)
    tot = INV.compute_totals(data["subtotal"], hb, gst)
    prefix = f"{p.number}-INV-" if p.number else "INV-"
    try:
        inv = ClientInvoice(
            project_id=pid, number=INV.next_invoice_number(db, pid, prefix),
            invoice_date=_pdate(invoice_date) or date.today(), period_start=s, period_end=e,
            status="Draft", bill_to=(bill_to.strip() or p.bill_to or ""), notes=notes.strip(),
            ticket_filter=(ticket_id or ""), subtotal=tot["subtotal"], holdback_pct=tot["holdback_pct"],
            holdback_amount=tot["holdback"], gst_pct=tot["gst_pct"], gst_amount=tot["gst"],
            total_due=tot["total_due"])
        db.add(inv)
        db.flush()  # need inv.id for the lines
        order = 0
        for r in data["sov"]:
            db.add(ClientInvoiceLine(
                invoice_id=inv.id, line_type="sov", sort_order=order, ref=r["sov_number"],
                description=r["description"], scheduled_value=r["scheduled_value"],
                previously_billed=r["previously_billed"], this_period=r["this_period"],
                billed_to_date=r["billed_to_date"], pct_complete=r["pct_complete"], sov_item_id=r["id"]))
            order += 1
        loa = data["loa"]
        if loa.get("amount"):
            db.add(ClientInvoiceLine(
                invoice_id=inv.id, line_type="loa", sort_order=order, this_period=loa["amount"],
                description=f"Travel & LOA ({loa.get('worker_days', 0)} worker-days @ ${loa.get('per_day', 0):,.2f}/day)"))
            order += 1
        for b in data["tm_backup"]:
            desc = b["title"] + (f" — {b['period']}" if b["period"] else "")
            db.add(ClientInvoiceLine(invoice_id=inv.id, line_type="tm", sort_order=order,
                                     ref=b["ref"], description=desc, this_period=b["amount"]))
            order += 1
        posted = False
        if post_to_sov:
            for r in data["sov"]:
                if r["this_period"]:
                    sov = db.get(SOVItem, r["id"])
                    if sov:
                        sov.billed_to_date = round((sov.billed_to_date or 0.0) + r["this_period"], 2)
            inv.posted_to_sov = True
            posted = True
        db.commit()
    except IntegrityError:
        db.rollback()  # e.g. a concurrent generate grabbed the same number
        return back("Could not assign an invoice number (another invoice was created at the same time). Please try again.")
    msg = f"Invoice {inv.number} created — {tot['total_due']:,.2f} due" + (" · SOV progress advanced" if posted else "")
    unm = (data.get("unmapped") or {}).get("billed") or 0
    if unm:
        msg += f" · note: {unm:,.2f} billed this period is not mapped to an SOV line and is NOT on this invoice"
    return RedirectResponse(f"/project/{pid}/clientinvoices?msg={quote_plus(msg)}", status_code=303)


def _reverse_invoice_posting(db, inv) -> None:
    """Undo the SOV billed-to-date advance a posted invoice made (on void/delete)."""
    if not inv.posted_to_sov:
        return
    for l in inv.lines:
        if l.line_type == "sov" and l.sov_item_id and l.this_period:
            sov = db.get(SOVItem, l.sov_item_id)
            if sov:
                sov.billed_to_date = round((sov.billed_to_date or 0.0) - l.this_period, 2)
    inv.posted_to_sov = False


@app.post("/project/{pid}/clientinvoice/{iid}/status")
def client_invoice_status(pid: int, iid: int, value: str = Form(...), db: Session = Depends(get_db)):
    inv = db.get(ClientInvoice, iid)
    if not inv or inv.project_id != pid:
        return RedirectResponse(f"/project/{pid}/clientinvoices?msg=Invoice+not+found", status_code=303)
    if value not in ("Draft", "Issued", "Paid", "Void"):
        return RedirectResponse(f"/project/{pid}/clientinvoices?msg=Bad+status", status_code=303)
    # Void is terminal: it already gave the SOV progress back, so re-activating it
    # would leave billed-to-date understated (and re-open a double-bill). Regenerate instead.
    if inv.status == "Void" and value != "Void":
        return RedirectResponse(
            f"/project/{pid}/clientinvoices?msg={quote_plus(inv.number + ' is void — generate a new invoice instead of reactivating it')}",
            status_code=303)
    if value == "Void" and inv.posted_to_sov:
        _reverse_invoice_posting(db, inv)  # give the SOV progress back
    inv.status = value
    db.commit()
    return RedirectResponse(f"/project/{pid}/clientinvoices?msg={quote_plus(inv.number + ' → ' + value)}",
                            status_code=303)


@app.post("/project/{pid}/clientinvoice/{iid}/delete")
def client_invoice_delete(pid: int, iid: int, db: Session = Depends(get_db)):
    inv = db.get(ClientInvoice, iid)
    if not inv or inv.project_id != pid:
        return RedirectResponse(f"/project/{pid}/clientinvoices?msg=Invoice+not+found", status_code=303)
    num = inv.number
    _reverse_invoice_posting(db, inv)  # return any posted SOV progress before removing
    db.delete(inv)
    db.commit()
    return RedirectResponse(f"/project/{pid}/clientinvoices?msg={quote_plus(num + ' deleted')}", status_code=303)


@app.get("/project/{pid}/clientinvoice/{iid}.pdf")
def client_invoice_pdf(pid: int, iid: int, db: Session = Depends(get_db)):
    inv = db.get(ClientInvoice, iid)
    if not inv or inv.project_id != pid:
        return RedirectResponse(f"/project/{pid}/clientinvoices?msg=Invoice+not+found", status_code=303)
    p = get_project(db, pid)
    pdf_bytes = build_invoice_pdf(p, inv)
    fname = "".join(c for c in f"Invoice_{inv.number}" if c.isalnum() or c in "_-.") + ".pdf"
    return Response(pdf_bytes, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"'})


def _lem_data(db, pid, start, end, ticket_id):
    p = get_project(db, pid)
    tid = _pint(ticket_id)
    s, e = _pdate(start), _pdate(end)
    t = db.get(TMTicket, tid) if tid else None
    if t:
        s, e = t.period_start, t.period_end
    lem = B.lem_detail(db, pid, s, e, tid)
    # 'Work performed' on the LEM shows only the narrative logs (notes/delays/
    # deliveries) the client asked for — NOT manpower/crew logs, since crew + hours
    # are already itemized in the Labour section above.
    logq = db.query(DailyLog).filter(DailyLog.project_id == pid, DailyLog.kind != "manpower")
    if s:
        logq = logq.filter(DailyLog.log_date >= s)
    if e:
        logq = logq.filter(DailyLog.log_date <= e)
    logs = logq.order_by(DailyLog.log_date, DailyLog.kind).all()
    return p, t, lem, logs, (s.isoformat() if s else ""), (e.isoformat() if e else "")


@app.get("/project/{pid}/lem", response_class=HTMLResponse)
def lem_view(pid: int, request: Request, start: str = "", end: str = "", ticket_id: str = "",
             db: Session = Depends(get_db)):
    p, t, lem, logs, s, e = _lem_data(db, pid, start, end, ticket_id)
    atts = _ticket_attachments(db, pid, t.id) if t else []
    return render("lem.html", request, p=p, lem=lem, t=t, logs=logs,
                  start=s, end=e, rate_types=RATE_TYPES, attachments=atts, ticket_id=ticket_id)


@app.get("/project/{pid}/lem.pdf")
def lem_pdf_download(pid: int, start: str = "", end: str = "", ticket_id: str = "",
                    db: Session = Depends(get_db)):
    p, t, lem, logs, s, e = _lem_data(db, pid, start, end, ticket_id)
    pdf_bytes = build_lem_pdf(p, lem, t, logs, s, e, RATE_TYPES)
    fname = _lem_filename(p, t, s, e, ext="pdf")
    return Response(pdf_bytes, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"'})


def _lem_filename(p, t, s, e, ext="pdf"):
    parts = ["LEM", p.number.replace(" ", "")]
    if t:
        parts.append(t.ticket_number.replace(" ", ""))
        if t.revision:
            parts.append(f"rev{t.revision}")
    if s:
        parts.append(s + ("_" + e if e and e != s else ""))
    safe = "_".join(x for x in parts if x)
    safe = "".join(c for c in safe if c.isalnum() or c in "_-.")
    return f"{safe}.{ext}"


def _ticket_attachments(db, pid, tid):
    return db.query(Attachment).filter(Attachment.project_id == pid, Attachment.ticket_id == tid)\
        .order_by(Attachment.uploaded_at).all()


# --------------------------------------------------------------------------- #
# Invoice / backup attachments
# --------------------------------------------------------------------------- #
@app.post("/project/{pid}/attachments/upload")
async def upload_attachments(pid: int, ticket_id: str = Form(""), kind: str = Form("invoice"),
                             reference: str = Form(""), vendor: str = Form(""),
                             description: str = Form(""), files: list[UploadFile] = None,
                             db: Session = Depends(get_db)):
    tid = _pint(ticket_id)
    n = 0
    for f in (files or []):
        if not f or not f.filename:
            continue
        dest = ATTACH_DIR / f"{pid}_{datetime.utcnow():%Y%m%d%H%M%S%f}_{f.filename}"
        with open(dest, "wb") as out:
            shutil.copyfileobj(f.file, out)
        db.add(Attachment(project_id=pid, ticket_id=tid, kind=kind, reference=reference,
                          vendor=vendor, description=description, filename=f.filename,
                          stored_path=str(dest), content_type=f.content_type or "",
                          size=dest.stat().st_size, uploaded_by="web"))
        n += 1
    db.commit()
    back = f"/project/{pid}/ticket/{tid}" if tid else f"/project/{pid}/import"
    return RedirectResponse(f"{back}?msg={n}+backup+file(s)+attached", status_code=303)


@app.get("/project/{pid}/attachment/{aid}")
def get_attachment(pid: int, aid: int, db: Session = Depends(get_db)):
    a = db.get(Attachment, aid)
    if not a or a.project_id != pid or not Path(a.stored_path).exists():
        return RedirectResponse(f"/project/{pid}?msg=Attachment+not+found", status_code=303)
    ctype = a.content_type or mimetypes.guess_type(a.filename)[0] or "application/octet-stream"
    return FileResponse(a.stored_path, media_type=ctype, filename=a.filename)


@app.post("/project/{pid}/attachment/{aid}/delete")
def delete_attachment(pid: int, aid: int, db: Session = Depends(get_db)):
    a = db.get(Attachment, aid)
    tid = a.ticket_id if a else None
    if a:
        try:
            Path(a.stored_path).unlink(missing_ok=True)
        except Exception:
            pass
        db.delete(a); db.commit()
    back = f"/project/{pid}/ticket/{tid}" if tid else f"/project/{pid}/import"
    return RedirectResponse(f"{back}?msg=Attachment+removed", status_code=303)


def _build_ticket_package(db, pid, tid):
    p, t, lem, logs, s, e = _lem_data(db, pid, "", "", str(tid))
    lem_bytes = build_lem_pdf(p, lem, t, logs, s, e, RATE_TYPES)
    atts = [{"path": a.stored_path, "filename": a.filename, "vendor": a.vendor,
             "reference": a.reference,
             "label": f"Backup: {a.vendor} {a.reference} — {a.filename}".strip(" —")}
            for a in _ticket_attachments(db, pid, tid)]
    merged = merge_package(lem_bytes, atts)
    fname = _lem_filename(p, t, s, e, ext="pdf").replace(".pdf", "_package.pdf")
    return merged, fname, atts, p, t


@app.get("/project/{pid}/ticket/{tid}/package.pdf")
def ticket_package_pdf(pid: int, tid: int, db: Session = Depends(get_db)):
    merged, fname, _atts, _p, _t = _build_ticket_package(db, pid, tid)
    return Response(merged, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"'})


@app.post("/project/{pid}/ticket/{tid}/save_to_folder")
def save_ticket_to_folder(pid: int, tid: int, db: Session = Depends(get_db)):
    merged, fname, atts, p, t = _build_ticket_package(db, pid, tid)
    res = sp.save_package(p, t, merged, fname, atts)
    if res["ok"]:
        if not p.folder_path:
            try:
                p.folder_path = str(Path(res["folder"]).parents[2])
                db.commit()
            except Exception:
                pass
        msg = "Saved+to+project+folder:+" + res["path"].replace(" ", "+")
    else:
        msg = f"Project+folder+not+found+under+{res.get('root','')}.+Set+the+folder+path+below."
    return RedirectResponse(f"/project/{pid}/ticket/{tid}?msg={msg}", status_code=303)


@app.post("/project/{pid}/folder")
def set_project_folder(pid: int, folder_path: str = Form(""), next: str = Form(""),
                       db: Session = Depends(get_db)):
    p = get_project(db, pid)
    if p:
        p.folder_path = folder_path.strip()
        db.commit()
    return RedirectResponse(next or f"/project/{pid}", status_code=303)


def _norm(x: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (x or "").lower())


def _invoice_register(db, pid, start=None, end=None, ticket_id=None):
    """Build an invoice register from material/subcontract/other cost entries
    (from the Spectrum drop-in), grouped by invoice # (CostEntry.reference), with
    each row matched to an uploaded backup PDF by invoice number in the filename."""
    ctx = B.rate_context(db, pid)
    q = db.query(CostEntry).filter(CostEntry.project_id == pid,
                                   CostEntry.category.in_(("M", "S", "O")))
    if start:
        q = q.filter(CostEntry.work_date >= start)
    if end:
        q = q.filter(CostEntry.work_date <= end)
    if ticket_id is not None:
        q = q.filter(CostEntry.ticket_id == ticket_id)

    groups: dict = {}
    for e in q.all():
        inv = (e.reference or "").strip()
        key = inv or f"~novendor~{e.vendor}|{e.phase_code}"
        g = groups.setdefault(key, {"invoice": inv, "vendor": set(), "phases": set(),
                                    "cats": set(), "cost": 0.0, "billed": 0.0, "lines": 0, "dates": []})
        cost, billed = B.bill_entry(ctx, e)
        g["cost"] += cost; g["billed"] += billed; g["lines"] += 1
        if e.vendor:
            g["vendor"].add(e.vendor)
        if e.phase_code:
            g["phases"].add(e.phase_code)
        g["cats"].add(e.category)
        if e.work_date:
            g["dates"].append(e.work_date)

    atts = db.query(Attachment).filter(Attachment.project_id == pid).all()
    att_idx = [(_norm(a.reference), _norm(a.filename), a) for a in atts]

    rows = []
    for g in groups.values():
        invn = _norm(g["invoice"])
        match = None
        if invn:
            for rn, fn, a in att_idx:
                if invn == rn or (invn in rn) or (invn in fn):
                    match = a
                    break
        rows.append({
            "invoice": g["invoice"], "vendor": ", ".join(sorted(g["vendor"])),
            "phases": ", ".join(sorted(g["phases"])), "cats": ", ".join(sorted(g["cats"])),
            "date": min(g["dates"]).isoformat() if g["dates"] else "",
            "cost": round(g["cost"], 2), "billed": round(g["billed"], 2),
            "markup": round(g["billed"] - g["cost"], 2), "lines": g["lines"],
            "attached": match is not None, "att": match,
        })
    rows.sort(key=lambda r: (r["invoice"] == "", r["invoice"]))
    totals = {"cost": round(sum(r["cost"] for r in rows), 2),
              "billed": round(sum(r["billed"] for r in rows), 2),
              "count": len(rows), "attached": sum(1 for r in rows if r["attached"])}
    return rows, totals


@app.get("/project/{pid}/invoices", response_class=HTMLResponse)
def invoices_page(pid: int, request: Request, start: str = "", end: str = "",
                  ticket_id: str = "", db: Session = Depends(get_db)):
    p = get_project(db, pid)
    tid = _pint(ticket_id)
    rows, totals = _invoice_register(db, pid, _pdate(start), _pdate(end), tid)
    tickets = db.query(TMTicket).filter(TMTicket.project_id == pid).order_by(TMTicket.id.desc()).all()
    return render("invoices.html", request, p=p, rows=rows, totals=totals, tickets=tickets,
                  start=start, end=end, ticket_id=ticket_id)


@app.post("/project/{pid}/invoices/batch")
async def batch_upload_invoices(pid: int, ticket_id: str = Form(""),
                                files: list[UploadFile] = None, db: Session = Depends(get_db)):
    """Batch-upload individual invoice PDFs; each file's invoice # is taken from its
    filename so it auto-matches the register."""
    tid = _pint(ticket_id)
    n = 0
    for f in (files or []):
        if not f or not f.filename:
            continue
        dest = ATTACH_DIR / f"{pid}_{datetime.utcnow():%Y%m%d%H%M%S%f}_{f.filename}"
        with open(dest, "wb") as out:
            shutil.copyfileobj(f.file, out)
        ref = Path(f.filename).stem  # invoice # from filename
        db.add(Attachment(project_id=pid, ticket_id=tid, kind="invoice", reference=ref,
                          filename=f.filename, stored_path=str(dest),
                          content_type=f.content_type or "", size=dest.stat().st_size,
                          uploaded_by="web-batch"))
        n += 1
    db.commit()
    return RedirectResponse(f"/project/{pid}/invoices?msg={n}+invoice(s)+uploaded+%26+matched", status_code=303)


@app.get("/project/{pid}/invoices/register.csv")
def invoices_csv(pid: int, start: str = "", end: str = "", ticket_id: str = "",
                 db: Session = Depends(get_db)):
    tid = _pint(ticket_id)
    rows, totals = _invoice_register(db, pid, _pdate(start), _pdate(end), tid)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Invoice #", "Vendor", "Cost code(s)", "Category", "Date",
                "Cost", "Markup", "Billed", "Lines", "Backup attached", "File"])
    for r in rows:
        w.writerow([r["invoice"], r["vendor"], r["phases"], r["cats"], r["date"],
                    r["cost"], r["markup"], r["billed"], r["lines"],
                    "Y" if r["attached"] else "N", r["att"].filename if r["att"] else ""])
    w.writerow(["TOTAL", "", "", "", "", totals["cost"], "", totals["billed"], "",
                f"{totals['attached']}/{totals['count']}", ""])
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=invoice_register_{pid}.csv"})


@app.get("/project/{pid}/ticket/{tid}/package.zip")
def ticket_package_zip(pid: int, tid: int, db: Session = Depends(get_db)):
    p, t, lem, logs, s, e = _lem_data(db, pid, "", "", str(tid))
    lem_bytes = build_lem_pdf(p, lem, t, logs, s, e, RATE_TYPES)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(_lem_filename(p, t, s, e, ext="pdf"), lem_bytes)
        for a in _ticket_attachments(db, pid, tid):
            if Path(a.stored_path).exists():
                z.write(a.stored_path, f"backup/{a.reference or a.vendor or 'doc'}_{a.filename}")
    fname = _lem_filename(p, t, s, e, ext="zip").replace(".zip", "_package.zip")
    return Response(buf.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"'})


@app.get("/project/{pid}/billing/export.csv")
def billing_export(pid: int, start: str = "", end: str = "", ticket_id: str = "",
                   db: Session = Depends(get_db)):
    tid = _pint(ticket_id)
    roll = B.rollup_to_sov(db, pid, _pdate(start), _pdate(end), tid)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["SOV #", "Description", "Scheduled Value", "T&M Cost", "Markup", "T&M Billed"])
    for r in roll["sov"]:
        w.writerow([r["sov_number"], r["description"], r["scheduled_value"],
                    r["cost"], r["markup"], r["billed"]])
    if roll["unmapped"]["billed"] or roll["unmapped"]["cost"]:
        w.writerow(["UNMAPPED", "; ".join(roll["unmapped"]["phases"]), "",
                    roll["unmapped"]["cost"], "", roll["unmapped"]["billed"]])
    w.writerow(["TOTAL", "", "", roll["total_cost"], "", roll["total_billed"]])
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=TM_billing_{pid}.csv"})


# --------------------------------------------------------------------------- #
# Budget + projections
# --------------------------------------------------------------------------- #
@app.get("/project/{pid}/budget", response_class=HTMLResponse)
def budget_page(pid: int, request: Request, view: str = "internal", db: Session = Depends(get_db)):
    p = get_project(db, pid)
    report = BUD.budget_report(db, pid)
    phases = db.query(PhaseCode).filter(PhaseCode.project_id == pid).order_by(PhaseCode.code).all()
    projections = db.query(Projection).filter(Projection.project_id == pid).order_by(Projection.as_of_date.desc(), Projection.id.desc()).limit(30).all()
    return render("budget.html", request, p=p, report=report, phases=phases, projections=projections,
                  view=("external" if view == "external" else "internal"),
                  today=date.today().isoformat())


@app.get("/project/{pid}/budget/export.csv")
def budget_export(pid: int, view: str = "internal", db: Session = Depends(get_db)):
    report = BUD.budget_report(db, pid)
    external = view == "external"
    buf = io.StringIO()
    w = csv.writer(buf)
    if external:
        w.writerow(["Phase", "Description", "Cat", "Budget", "Cost to date", "Committed",
                    "Cost to complete", "Forecast cost", "Variance"])
        for r in report["rows"]:
            w.writerow([r["code"], r["description"], r["category"], r["budget_cost"], r["cost_to_date"],
                        r["committed"], r["etc"], r["forecast"], r["variance"]])
        t = report["totals"]
        w.writerow(["TOTAL", "", "", t["budget_cost"], t["cost_to_date"], t["committed"],
                    t["etc"], t["forecast"], t["variance"]])
    else:
        w.writerow(["Phase", "Description", "Cat", "Budget", "Cost to date", "Committed",
                    "Cost to complete", "Forecast cost", "Variance", "Billed to date",
                    "Proj. revenue", "Proj. profit", "Margin %", "Basis"])
        for r in report["rows"]:
            w.writerow([r["code"], r["description"], r["category"], r["budget_cost"], r["cost_to_date"],
                        r["committed"], r["etc"], r["forecast"], r["variance"], r["billed_to_date"],
                        r["proj_revenue"], r["proj_profit"], r["margin_pct"], r["proj_mode"]])
        t = report["totals"]
        w.writerow(["TOTAL", "", "", t["budget_cost"], t["cost_to_date"], t["committed"], t["etc"],
                    t["forecast"], t["variance"], t["billed_to_date"], t["proj_revenue"],
                    t["proj_profit"], t["margin_pct"], ""])
    kind = "external_cost" if external else "internal_profit"
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={kind}_report_{pid}.csv"})


@app.post("/project/{pid}/projection/add")
def add_projection(pid: int, phase_code: str = Form(...), as_of_date: str = Form(""),
                   committed: float = Form(0.0), est_to_complete: float = Form(0.0),
                   cost_at_completion: float = Form(0.0), hours_to_complete: float = Form(0.0),
                   hours_at_completion: float = Form(0.0), rate_per_hour: float = Form(0.0),
                   rate_basis: str = Form("auto"), pct_complete: float = Form(0.0),
                   note: str = Form(""), created_by: str = Form(""), db: Session = Depends(get_db)):
    ctd = (db.query(func.coalesce(func.sum(CostEntry.cost_amount), 0.0))
           .filter(CostEntry.project_id == pid, CostEntry.phase_code == phase_code).scalar())
    db.add(Projection(project_id=pid, phase_code=phase_code, as_of_date=_pdate(as_of_date) or date.today(),
                      cost_to_date=ctd, committed=committed, est_to_complete=est_to_complete,
                      cost_at_completion=cost_at_completion, hours_to_complete=hours_to_complete,
                      hours_at_completion=hours_at_completion, rate_per_hour=rate_per_hour,
                      rate_basis=rate_basis if rate_basis in ("auto", "budget", "actual", "manual") else "auto",
                      pct_complete=pct_complete, note=note, created_by=created_by))
    db.commit()
    return RedirectResponse(f"/project/{pid}/budget?msg=Projection+saved", status_code=303)


# --------------------------------------------------------------------------- #
# Entries + daily logs
# --------------------------------------------------------------------------- #
@app.get("/project/{pid}/entries", response_class=HTMLResponse)
def entries_page(pid: int, request: Request, category: str = "", db: Session = Depends(get_db)):
    p = get_project(db, pid)
    q = db.query(CostEntry).filter(CostEntry.project_id == pid)
    if category:
        q = q.filter(CostEntry.category == category)
    entries = q.order_by(CostEntry.work_date.desc(), CostEntry.category).limit(500).all()
    ctx = B.rate_context(db, pid)
    rows = [{"e": e, "billed": B.bill_entry(ctx, e)[1]} for e in entries]
    return render("entries.html", request, p=p, rows=rows, category=category, rate_types=RATE_TYPES)


@app.post("/project/{pid}/entry/{eid}/billable")
def toggle_billable(pid: int, eid: int, db: Session = Depends(get_db)):
    e = db.get(CostEntry, eid)
    if e:
        e.billable = not e.billable
        db.commit()
    return RedirectResponse(f"/project/{pid}/entries?msg=Updated", status_code=303)


@app.post("/project/{pid}/entry/{eid}/edit")
def edit_entry(pid: int, eid: int, phase_code: str = Form(""), quantity: float = Form(0.0),
               cost_rate: float = Form(0.0), rate_type: str = Form("ST"), class_name: str = Form(""),
               billable: str = Form(""), db: Session = Depends(get_db)):
    """Correct a cost entry (fix phase, hours, rate type) — the basis of a LEM revision."""
    e = db.get(CostEntry, eid)
    if e:
        e.phase_code, e.quantity, e.cost_rate = phase_code, quantity, cost_rate
        e.rate_type = rate_type or "ST"
        e.class_name = class_name
        e.cost_amount = round(quantity * cost_rate, 2)
        e.billable = bool(billable)
        db.commit()
    return RedirectResponse(f"/project/{pid}/entries?msg=Entry+corrected", status_code=303)


@app.post("/project/{pid}/entry/add")
def add_entry(pid: int, category: str = Form("L"), phase_code: str = Form(""),
              work_date: str = Form(""), resource: str = Form(""), class_name: str = Form(""),
              quantity: float = Form(0.0), unit: str = Form(""), cost_rate: float = Form(0.0),
              rate_type: str = Form("ST"), description: str = Form(""), ticket_id: str = Form(""),
              db: Session = Depends(get_db)):
    """Add a missed line (e.g. hours someone forgot to enter)."""
    db.add(CostEntry(
        project_id=pid, category=category, rate_type=rate_type or "ST", source="manual",
        work_date=_pdate(work_date), phase_code=phase_code, description=description,
        resource=resource, class_name=class_name, quantity=quantity,
        unit=unit or ("hr" if category in ("L", "E") else ""),
        cost_rate=cost_rate, cost_amount=round(quantity * cost_rate, 2),
        ticket_id=_pint(ticket_id), billable=True,
        external_id=f"manual|{datetime.utcnow():%Y%m%d%H%M%S%f}",
    ))
    db.commit()
    back = f"/project/{pid}/ticket/{ticket_id}" if ticket_id else f"/project/{pid}/entries"
    return RedirectResponse(f"{back}?msg=Entry+added", status_code=303)


@app.post("/project/{pid}/ticket/{tid}/revise")
def revise_ticket(pid: int, tid: int, revision_note: str = Form(""), db: Session = Depends(get_db)):
    """Create a corrected revision of a LEM/ticket (bumps revision, back to Draft)."""
    t = db.get(TMTicket, tid)
    if t:
        t.revision += 1
        t.revision_note = revision_note
        t.status = "Draft"
        db.commit()
    return RedirectResponse(f"/project/{pid}/ticket/{tid}?msg=Revision+{t.revision if t else ''}+created", status_code=303)


@app.get("/project/{pid}/dailylogs", response_class=HTMLResponse)
def dailylogs_page(pid: int, request: Request, db: Session = Depends(get_db)):
    p = get_project(db, pid)
    logs = db.query(DailyLog).filter(DailyLog.project_id == pid).order_by(DailyLog.log_date.desc()).all()
    return render("dailylogs.html", request, p=p, logs=logs)


# --------------------------------------------------------------------------- #
# Rate sets (loaded from IPH rate-builder workbooks)
# --------------------------------------------------------------------------- #
@app.get("/rates", response_class=HTMLResponse)
def rates_page(request: Request, db: Session = Depends(get_db)):
    sets = db.query(RateSet).order_by(RateSet.name).all()
    cards = []
    for rs in sets:
        cards.append({
            "rs": rs,
            "labour": db.query(func.count(LaborRate.id)).filter(LaborRate.rate_set_id == rs.id).scalar(),
            "equip": db.query(func.count(EquipmentRate.id)).filter(EquipmentRate.rate_set_id == rs.id).scalar(),
            "projects": db.query(func.count(Project.id)).filter(Project.rate_set_id == rs.id).scalar(),
        })
    # classification aliases + coverage helper: which imported labour classes have
    # no matching rate class and no alias (so the user knows what to map).
    aliases = db.query(ClassAlias).order_by(ClassAlias.from_name).all()
    alias_keys = {a.from_name.strip().lower() for a in aliases}
    rate_classes = sorted({r[0] for r in db.query(LaborRate.class_name).distinct() if r[0]})
    rc_lower = [rc.lower() for rc in rate_classes]
    observed = sorted({e[0] for e in db.query(CostEntry.class_name)
                       .filter(CostEntry.category == "L", CostEntry.class_name != "").distinct() if e[0]})

    def _covered(c):
        cl = c.strip().lower()
        return cl in alias_keys or any(rc in cl or cl in rc for rc in rc_lower)

    unmatched = [c for c in observed if not _covered(c)]
    return render("rates.html", request, cards=cards, aliases=aliases,
                  rate_classes=rate_classes, observed=observed, unmatched=unmatched)


@app.post("/rates/alias/add")
def add_class_alias(from_name: str = Form(...), to_class: str = Form(...), db: Session = Depends(get_db)):
    fn, tc = from_name.strip(), to_class.strip()
    if fn and tc:
        row = db.query(ClassAlias).filter(func.lower(ClassAlias.from_name) == fn.lower()).first()
        if row:
            row.to_class = tc
        else:
            db.add(ClassAlias(from_name=fn, to_class=tc))
        db.commit()
    return RedirectResponse(f"/rates?msg={quote_plus('Classification alias saved')}", status_code=303)


@app.post("/rates/alias/{aid}/delete")
def delete_class_alias(aid: int, db: Session = Depends(get_db)):
    a = db.get(ClassAlias, aid)
    if a:
        db.delete(a)
        db.commit()
    return RedirectResponse("/rates?msg=Alias+removed", status_code=303)


@app.get("/rates/{rsid}", response_class=HTMLResponse)
def rate_set_view(rsid: int, request: Request, db: Session = Depends(get_db)):
    rs = db.get(RateSet, rsid)
    if not rs:
        return RedirectResponse("/rates?msg=Not+found", status_code=303)
    labor = db.query(LaborRate).filter(LaborRate.rate_set_id == rsid).order_by(LaborRate.bill_rate.desc()).all()
    equip = db.query(EquipmentRate).filter(EquipmentRate.rate_set_id == rsid).order_by(EquipmentRate.category, EquipmentRate.class_name).all()
    markup = {m.cost_category: m.markup_pct for m in db.query(MarkupRule).filter(MarkupRule.rate_set_id == rsid).all()}
    projects = db.query(Project).filter(Project.rate_set_id == rsid).all()
    return render("rate_set.html", request, rs=rs, labor=labor, equip=equip, markup=markup, projects=projects)


@app.post("/rates/import")
async def rates_import(name: str = Form(...), division: str = Form(""), client: str = Form(""),
                       basis: str = Form(""), is_default: str = Form(""),
                       labour_file: UploadFile = None, equip_file: UploadFile = None,
                       db: Session = Depends(get_db)):
    def _save(f):
        if not f or not f.filename:
            return None
        dest = UPLOAD_DIR / f"rate_{datetime.utcnow():%Y%m%d%H%M%S}_{f.filename}"
        with open(dest, "wb") as out:
            shutil.copyfileobj(f.file, out)
        return str(dest)
    lp, ep = _save(labour_file), _save(equip_file)
    if not lp and not ep:
        return RedirectResponse("/rates?msg=Provide+a+labour+and/or+equipment+workbook", status_code=303)
    try:
        rs = rate_builder.load_rate_set(db, name=name, division=division, client=client, basis=basis,
                                        labour_path=lp, equip_path=ep, is_default=bool(is_default))
        c = getattr(rs, "_load_counts", {})
        msg = f"Loaded+{name}:+{c.get('labour',0)}+labour,+{c.get('equipment',0)}+equipment"
    except Exception as e:  # noqa: BLE001
        msg = f"Rate+import+error:+{type(e).__name__}:+{e}"
    return RedirectResponse(f"/rates?msg={msg}", status_code=303)


@app.post("/rates/{rsid}/markup")
def set_markup(rsid: int, L: float = Form(0.0), M: float = Form(0.0), E: float = Form(0.0),
               S: float = Form(0.0), O: float = Form(0.0), next: str = Form(""),
               db: Session = Depends(get_db)):
    for cat, pct in (("L", L), ("M", M), ("E", E), ("S", S), ("O", O)):
        row = db.query(MarkupRule).filter(MarkupRule.rate_set_id == rsid, MarkupRule.cost_category == cat).first()
        if row:
            row.markup_pct = pct
        else:
            db.add(MarkupRule(rate_set_id=rsid, cost_category=cat, markup_pct=pct))
    db.commit()
    return _rate_back(next, rsid, "Markup+saved")


@app.post("/rates/{rsid}/settings")
def rate_set_settings(rsid: int, loa_travel_mode: str = Form("included"),
                      loa_per_day: float = Form(0.0), travel_per_day: float = Form(0.0),
                      labour_hours_per_day: float = Form(8.0), equip_hours_per_day: float = Form(10.0),
                      next: str = Form(""), db: Session = Depends(get_db)):
    rs = db.get(RateSet, rsid)
    if rs:
        rs.loa_travel_mode = loa_travel_mode if loa_travel_mode in ("included", "separate") else "included"
        rs.loa_per_day, rs.travel_per_day = loa_per_day, travel_per_day
        rs.labour_hours_per_day = labour_hours_per_day or 8.0
        rs.equip_hours_per_day = equip_hours_per_day or 10.0
        db.commit()
    return _rate_back(next, rsid, "Settings+saved")


@app.post("/rates/{rsid}/default")
def set_default_rateset(rsid: int, next: str = Form(""), db: Session = Depends(get_db)):
    db.query(RateSet).update({RateSet.is_default: False})
    rs = db.get(RateSet, rsid)
    if rs:
        rs.is_default = True
    db.commit()
    return _rate_back(next, rsid, "Set+as+default")


@app.post("/rates/labor/add")
def add_labor(rate_set_id: int = Form(...), class_name: str = Form(...), cost_rate: float = Form(0.0),
              bill_rate: float = Form(0.0), ot_rate: float = Form(0.0), dt_rate: float = Form(0.0),
              blended_rate: float = Form(0.0), next: str = Form(""), db: Session = Depends(get_db)):
    existing = db.query(LaborRate).filter(LaborRate.rate_set_id == rate_set_id, LaborRate.class_name == class_name).first()
    if existing:
        existing.cost_rate, existing.bill_rate = cost_rate, bill_rate
        existing.ot_rate, existing.dt_rate, existing.blended_rate = ot_rate, dt_rate, blended_rate
    else:
        db.add(LaborRate(rate_set_id=rate_set_id, class_name=class_name, cost_rate=cost_rate,
                         bill_rate=bill_rate, ot_rate=ot_rate, dt_rate=dt_rate, blended_rate=blended_rate))
    db.commit()
    return _rate_back(next, rate_set_id, "Labour+rate+saved")


@app.post("/rates/equip/add")
def add_equip(rate_set_id: int = Form(...), class_name: str = Form(...), category: str = Form(""),
              daily_rate: float = Form(0.0), weekly_rate: float = Form(0.0),
              four_week_rate: float = Form(0.0), next: str = Form(""), db: Session = Depends(get_db)):
    existing = db.query(EquipmentRate).filter(EquipmentRate.rate_set_id == rate_set_id, EquipmentRate.class_name == class_name).first()
    if existing:
        existing.category, existing.daily_rate, existing.bill_rate = category, daily_rate, daily_rate
        existing.weekly_rate, existing.four_week_rate = weekly_rate, four_week_rate
    else:
        db.add(EquipmentRate(rate_set_id=rate_set_id, class_name=class_name, category=category, unit="day",
                             daily_rate=daily_rate, bill_rate=daily_rate, weekly_rate=weekly_rate,
                             four_week_rate=four_week_rate))
    db.commit()
    return _rate_back(next, rate_set_id, "Equipment+rate+saved")


@app.post("/rates/labor/{lid}/update")
def update_labor(lid: int, cost_rate: float = Form(0.0), bill_rate: float = Form(0.0),
                 ot_rate: float = Form(0.0), dt_rate: float = Form(0.0),
                 blended_rate: float = Form(0.0), next: str = Form(""), db: Session = Depends(get_db)):
    r = db.get(LaborRate, lid)
    if r:
        r.cost_rate, r.bill_rate = cost_rate, bill_rate
        r.ot_rate, r.dt_rate, r.blended_rate = ot_rate, dt_rate, blended_rate
        db.commit()
        return _rate_back(next, r.rate_set_id, "Saved")
    return RedirectResponse("/rates?msg=Not+found", status_code=303)


@app.post("/rates/labor/{lid}/delete")
def delete_labor(lid: int, next: str = Form(""), db: Session = Depends(get_db)):
    r = db.get(LaborRate, lid)
    rsid = r.rate_set_id if r else None
    if r:
        db.delete(r); db.commit()
    return _rate_back(next, rsid or "", "Removed")


@app.post("/rates/equip/{eid}/update")
def update_equip(eid: int, daily_rate: float = Form(0.0), weekly_rate: float = Form(0.0),
                 four_week_rate: float = Form(0.0), next: str = Form(""), db: Session = Depends(get_db)):
    r = db.get(EquipmentRate, eid)
    if r:
        r.daily_rate, r.bill_rate = daily_rate, daily_rate
        r.weekly_rate, r.four_week_rate = weekly_rate, four_week_rate
        db.commit()
        return _rate_back(next, r.rate_set_id, "Saved")
    return RedirectResponse("/rates?msg=Not+found", status_code=303)


@app.post("/rates/equip/{eid}/delete")
def delete_equip(eid: int, next: str = Form(""), db: Session = Depends(get_db)):
    r = db.get(EquipmentRate, eid)
    rsid = r.rate_set_id if r else None
    if r:
        db.delete(r); db.commit()
    return _rate_back(next, rsid or "", "Removed")


@app.post("/project/{pid}/rateset")
def set_project_rateset(pid: int, rate_set_id: str = Form(""), db: Session = Depends(get_db)):
    p = get_project(db, pid)
    if p:
        p.rate_set_id = int(rate_set_id) if rate_set_id else None
        db.commit()
    return RedirectResponse(f"/project/{pid}?msg=Rate+set+updated", status_code=303)


# --------------------------------------------------------------------------- #
# Manpower & Resource Planning
#
# Company-level, not per-project: assignments and requests live across all jobs,
# and the point is to see one person's commitments across several of them.
# Round trip: Procore -> here -> Excel -> here (staged) -> review -> Procore.
# --------------------------------------------------------------------------- #
MANPOWER_DIR = UPLOAD_DIR / "manpower"
MANPOWER_DIR.mkdir(exist_ok=True)


def _mp_filters(start: str, end: str, kind: str, person: str, job: str, trade: str,
                unfilled: str) -> tuple[date, date, dict]:
    """Resolve the manpower filter set, defaulting to the planning window."""
    d_start, d_end = rp.default_window()
    s = _pdate(start) or d_start
    e = _pdate(end) or d_end
    if e < s:
        s, e = e, s
    f = {"start": s.isoformat(), "end": e.isoformat(), "kind": kind or "",
         "person": person or "", "job": job or "", "trade": trade or "",
         "unfilled": bool(unfilled)}
    return s, e, f


def _mp_query(f: dict) -> str:
    """The filter set as a query string, so the workbook link matches the view."""
    parts = []
    for k, v in f.items():
        if not v:
            continue
        parts.append(f"{k}=" + quote_plus("1" if v is True else str(v)))
    return "&".join(parts)


def _mp_build(db, s: date, e: date, f: dict) -> dict:
    return MP.build(db, s, e, kind=f["kind"], person=f["person"], job=f["job"],
                    trade=f["trade"], unfilled_only=f["unfilled"])


def _mp_back(msg: str, dest: str = "/manpower"):
    return RedirectResponse(f"{dest}?msg={quote_plus(msg[:400])}", status_code=303)


@app.get("/manpower", response_class=HTMLResponse)
def manpower_page(request: Request, start: str = "", end: str = "", kind: str = "",
                  person: str = "", job: str = "", trade: str = "", unfilled: str = "",
                  db: Session = Depends(get_db)):
    s, e, f = _mp_filters(start, end, kind, person, job, trade, unfilled)
    data = _mp_build(db, s, e, f)
    return render("manpower.html", request, rp=rp.status(), f=f, qs=_mp_query(f),
                  s=data["summary"], **data)


@app.get("/manpower/workbook")
def manpower_workbook(start: str = "", end: str = "", kind: str = "", person: str = "",
                      job: str = "", trade: str = "", unfilled: str = "",
                      db: Session = Depends(get_db)):
    """Build and download the manpower workbook for the current filter."""
    s, e, f = _mp_filters(start, end, kind, person, job, trade, unfilled)
    data = _mp_build(db, s, e, f)
    scope = ", ".join(f"{k}: {v}" for k, v in f.items()
                      if v and k not in ("start", "end")) or "All jobs, all people"
    name = MX.default_filename(s, e)
    path = MX.build_workbook(db, data, MANPOWER_DIR / name, scope=scope)
    return FileResponse(str(path), filename=name,
                        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.post("/manpower/pull")
def manpower_pull(start: str = Form(""), end: str = Form(""), with_people: str = Form(""),
                  db: Session = Depends(get_db)):
    d_start, d_end = rp.default_window()
    try:
        c = rp.pull(db, _pdate(start) or d_start, _pdate(end) or d_end,
                    with_people=bool(with_people))
    except (procore_api.ProcoreNotConfigured, rp.NotDiscovered) as ex:
        return _mp_back(str(ex))
    except Exception as ex:  # noqa: BLE001 — show the reason, don't 500 the page
        return _mp_back(f"Pull failed — {type(ex).__name__}: {ex}")
    msg = (f"Pulled {c['assignments']} assignment(s), {c['requests']} request(s), "
           f"{c['updated']} updated, {c['people']} new people")
    if c["held"]:
        msg += f" — {c['held']} row(s) held back: they have unpushed local edits"
    if c["errors"]:
        msg += " — " + "; ".join(c["errors"])
    return _mp_back(msg)


def _save_upload(file: UploadFile, prefix: str) -> Path:
    dest = MANPOWER_DIR / f"{prefix}_{datetime.now():%Y%m%d_%H%M%S}_{Path(file.filename).name}"
    with open(dest, "wb") as out:
        shutil.copyfileobj(file.file, out)
    return dest


@app.post("/manpower/import")
def manpower_import(file: UploadFile = None, default_kind: str = Form("assignment"),
                    db: Session = Depends(get_db)):
    """Drop in a Procore Resource Planning list export — no API access needed."""
    if not file or not file.filename:
        return _mp_back("Choose a file first")
    try:
        batch = asheet.import_export(db, _save_upload(file, "export"), imported_by="web",
                                     default_kind=default_kind or "assignment")
    except Exception as ex:  # noqa: BLE001
        return _mp_back(f"Import failed — {type(ex).__name__}: {ex}")
    return _mp_back(batch.notes)


@app.post("/manpower/upload")
def manpower_upload(file: UploadFile = None, db: Session = Depends(get_db)):
    """Read back an edited manpower workbook and stage what changed."""
    if not file or not file.filename:
        return _mp_back("Choose a file first")
    try:
        res = asheet.import_roundtrip(db, _save_upload(file, "roundtrip"), imported_by="web")
    except Exception as ex:  # noqa: BLE001
        return _mp_back(f"Could not read that workbook — {type(ex).__name__}: {ex}")
    msg = (f"Staged {len(res['updates'])} change(s) and {len(res['creates'])} new row(s); "
           f"{res['unchanged']} unchanged")
    if res["skipped"]:
        msg += f", {res['skipped']} skipped"
    if res["problems"]:
        msg += " — " + "; ".join(res["problems"][:4])
    if not (res["updates"] or res["creates"]):
        return _mp_back(msg)
    return _mp_back(msg, "/manpower/review")


@app.get("/manpower/review", response_class=HTMLResponse)
def manpower_review(request: Request, db: Session = Depends(get_db)):
    """The change set, before anything is sent. Read-only — writes no audit rows."""
    items = rp.preview(db)
    for it in items:
        it["payload_json"] = json.dumps(it["payload"], default=str)
    history = db.query(AssignmentPush).order_by(AssignmentPush.pushed_at.desc()).limit(25).all()
    return render("manpower_review.html", request,
                  items=[i for i in items if i["ok"]],
                  blocked=[i for i in items if not i["ok"]],
                  unverified=any(i["unverified_endpoint"] for i in items),
                  history=history)


@app.post("/manpower/push")
def manpower_push(ids: list[str] = Form([]), confirm: str = Form(""),
                  db: Session = Depends(get_db)):
    """Send the confirmed change set to Procore. Requires an explicit tick."""
    if not confirm:
        return _mp_back("Tick the authorisation box to push", "/manpower/review")
    picked = [int(i) for i in ids if str(i).strip().isdigit()]
    if not picked:
        return _mp_back("Nothing selected to push", "/manpower/review")
    try:
        res = rp.push(db, picked, dry_run=False, pushed_by="web")
    except (procore_api.ProcoreNotConfigured, rp.NotDiscovered) as ex:
        return _mp_back(f"Nothing sent — {ex}", "/manpower/review")
    except Exception as ex:  # noqa: BLE001 — a failed push must not 500 the page
        return _mp_back(f"Push failed — {type(ex).__name__}: {ex}", "/manpower/review")
    msg = f"Pushed {res['ok']} of {res['attempted']} row(s) to Procore"
    if res["failed"]:
        fails = "; ".join(f"{i['who']}: {i['detail']}" for i in res["items"] if not i["ok"])
        msg += f" — {res['failed']} failed: {fails}"
    return _mp_back(msg, "/manpower/review")


@app.post("/manpower/discard")
def manpower_discard(confirm: str = Form(""), db: Session = Depends(get_db)):
    """Undo the staged edits — revert changed fields, drop unsent new rows."""
    if not confirm:
        return _mp_back("Tick the box to discard", "/manpower/review")
    r = rp.discard_staged(db)
    return _mp_back(f"Reverted {r['reverted']} edit(s), removed {r['deleted']} unsent new row(s)")


@app.post("/manpower/discover")
def manpower_discover(db: Session = Depends(get_db)):
    """Probe Procore for the Resource Planning endpoints this tenant serves."""
    try:
        r = rp.discover()
    except procore_api.ProcoreNotConfigured as ex:
        return _mp_back(str(ex))
    except Exception as ex:  # noqa: BLE001
        return _mp_back(f"Discovery failed — {type(ex).__name__}: {ex}")
    msg = "Confirmed endpoints for: " + (", ".join(sorted(r["found"])) or "none")
    if r["missing"]:
        msg += (f" — no candidate answered for {', '.join(r['missing'])}. Paste the path from "
                "Procore's Resource Planning API docs into the override box.")
    return _mp_back(msg)


@app.post("/manpower/override")
def manpower_override(entity: str = Form(...), path: str = Form(""),
                      db: Session = Depends(get_db)):
    """Pin an endpoint path by hand — a confirmed path from Procore beats a probe."""
    if entity not in rp.ENTITIES:
        return _mp_back("Unknown entity")
    rp.set_override(entity, path)
    return _mp_back(f"{entity} endpoint " + ("set" if path.strip() else "cleared"))


@app.get("/manpower/unassigned", response_class=HTMLResponse)
def manpower_unassigned(request: Request, start: str = "", end: str = "",
                        min_gap: str = "", db: Session = Depends(get_db)):
    """Who isn't on anything, and the quick-assign form that fixes it."""
    s, e, f = _mp_filters(start, end, "", "", "", "", "")
    gap = _pint(min_gap) or 3
    u = MP.unassigned(db, s, e, min_gap=gap)
    pool = MP.people_pool(db)
    projects = (db.query(Project).filter(Project.status != "Archived")
                .order_by(Project.number).all())
    return render("manpower_unassigned.html", request, u=u, f=f, min_gap=gap,
                  pool=pool, pool_size=len(pool), projects=projects,
                  requests=MP.open_requests(db, s, e),
                  default_start=max(s, date.today()).isoformat(),
                  qs=_mp_query(f) + f"&min_gap={gap}")


@app.post("/manpower/assign")
def manpower_assign(people: list[str] = Form([]), start: str = Form(""), end: str = Form(""),
                    duration: str = Form(""), unit: str = Form("weeks"),
                    request_id: str = Form(""), project_id: str = Form(""),
                    job_title: str = Form(""), hours_per_day: str = Form(""),
                    percent_allocation: str = Form("100"), work_days: str = Form("1111100"),
                    shift_mode: str = Form(""), rotation_on: str = Form("0"),
                    rotation_off: str = Form("0"), rotation_anchor: str = Form(""),
                    comment: str = Form(""), back: str = Form("/manpower/unassigned"),
                    db: Session = Depends(get_db)):
    """Assign people to an open request or straight onto a job.

    Stages the new rows for the reviewed push — nothing is sent to Procore here.
    """
    res = MP.quick_assign(
        db, people=people, start=_pdate(start), end=_pdate(end),
        duration=_pfloat(duration, 0.0), unit=unit or "weeks",
        request_id=_pint(request_id), project_id=_pint(project_id),
        job_title=job_title.strip(), hours_per_day=_pfloat(hours_per_day, 0.0),
        percent_allocation=_pfloat(percent_allocation, 100.0),
        work_days=work_days if len(work_days or "") == 7 else "1111100",
        # Passed through as-is on purpose: "" means "inherit the request's shift",
        # which is not the same as explicitly choosing a working week.
        shift_mode=shift_mode, rotation_on=_pint(rotation_on) or 0,
        rotation_off=_pint(rotation_off) or 0, rotation_anchor=_pdate(rotation_anchor),
        comment=comment.strip(), created_by="web",
    )
    made = res["created"]
    if not made:
        return _mp_back("Nothing assigned — " + "; ".join(res["problems"]), back)
    who = ", ".join(a.person_name for a in made[:4]) + (" …" if len(made) > 4 else "")
    span = f"{made[0].start_date} to {made[0].end_date or 'open-ended'}"
    msg = f"Assigned {who} — {made[0].job_label}, {span}"
    r = res.get("request")
    if r:
        msg += (" · request filled" if r["filled"]
                else f" · request still needs {r['still_needed']}")
    if res["problems"]:
        msg += " — note: " + "; ".join(res["problems"])
    msg += f". {len(made)} row(s) staged — review and push when ready."
    return _mp_back(msg, back)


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


@app.get("/manpower/needs", response_class=HTMLResponse)
def manpower_needs(request: Request, project_id: str = "", db: Session = Depends(get_db)):
    """The crew-need builder: say what a job needs, get individual requests."""
    s, e = rp.default_window()
    titles, groups = _titles_and_groups(db)
    projects = (db.query(Project).filter(Project.status != "Archived")
                .order_by(Project.number).all())
    return render("manpower_needs.html", request, projects=projects, titles=titles,
                  groups=groups, created=None, default_end="",
                  request_project=_pint(project_id),
                  requests=MP.open_requests(db, s, e), shift_of=MP.cycle_label)


@app.post("/manpower/needs/create", response_class=HTMLResponse)
def manpower_needs_create(request: Request, project_id: str = Form(""),
                          count: list[str] = Form([]), job_title: list[str] = Form([]),
                          trade_group: list[str] = Form([]), start: list[str] = Form([]),
                          line_end: list[str] = Form([]), end: str = Form(""),
                          duration: str = Form(""), unit: str = Form("weeks"),
                          shift_mode: str = Form("week"), work_days: str = Form("1111100"),
                          rotation_on: str = Form("0"), rotation_off: str = Form("0"),
                          rotation_anchor: str = Form(""), hours_per_day: str = Form("8"),
                          comment: str = Form(""), db: Session = Depends(get_db)):
    """Explode the crew-need lines into one request row per body."""
    hpd = _pfloat(hours_per_day, 8.0)
    lines = []
    for i in range(len(count)):
        def at(seq, idx=i):
            return seq[idx] if idx < len(seq) else ""
        lines.append({
            "count": at(count), "job_title": at(job_title), "trade_group": at(trade_group),
            "start": _pdate(at(start)), "end": _pdate(at(line_end)), "hours_per_day": hpd,
        })
    res = MP.create_requests(
        db, project_id=_pint(project_id), lines=lines, end=_pdate(end),
        duration=_pfloat(duration, 0.0), unit=unit or "weeks",
        work_days=work_days if len(work_days or "") == 7 else "1111100",
        shift_mode=shift_mode or "week", rotation_on=_pint(rotation_on) or 0,
        rotation_off=_pint(rotation_off) or 0, rotation_anchor=_pdate(rotation_anchor),
        comment=comment.strip(), created_by="web",
    )
    if not res["created"]:
        return _mp_back("Nothing created — " + "; ".join(res["problems"]), "/manpower/needs")
    msg = f"Created {len(res['created'])} individual request(s) across {len(res['by_line'])} line(s)"
    if res["problems"]:
        msg += " — note: " + "; ".join(res["problems"])
    msg += ". Staged — review and push when ready."

    s, e = rp.default_window()
    titles, groups = _titles_and_groups(db)
    projects = (db.query(Project).filter(Project.status != "Archived")
                .order_by(Project.number).all())
    return render("manpower_needs.html", request, projects=projects, titles=titles,
                  groups=groups, created=res["by_line"], default_end="",
                  request_project=_pint(project_id), msg=msg,
                  requests=MP.open_requests(db, s, e), shift_of=MP.cycle_label)


@app.get("/manpower/shifts", response_class=HTMLResponse)
def manpower_shifts(request: Request, start: str = "", days: str = "",
                    rotation_only: str = "", db: Session = Depends(get_db)):
    """Day-by-day shift board — on shift, assigned but off, or free."""
    n = _pint(days) or 28
    n = min(max(n, 7), 56)
    s = _pdate(start) or MP.monday(date.today())
    e = s + timedelta(days=n - 1)
    board = MP.shift_board(db, s, e, days_cap=n, rotation_only=bool(rotation_only))
    today = date.today()
    on = off = 0
    for r in board["rows"]:
        cell = r["cells"].get(today)
        if cell:
            on += 1 if cell["state"] == "on" else 0
            off += 1 if cell["state"] == "off" else 0
    return render("manpower_shifts.html", request, board=board, days=n,
                  f={"start": s.isoformat(), "end": e.isoformat()},
                  rotation_only=bool(rotation_only), today_on=on, today_off=off,
                  rotation_count=sum(1 for r in board["rows"] if r["rotation"]))
