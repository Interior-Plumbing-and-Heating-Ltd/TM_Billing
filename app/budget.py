"""Budget tracking, PM cost projections, and job-profit forecasting.

Per phase code:
  budget_cost / budget_hours : from the estimate/Spectrum
  cost_to_date / hours_to_date : actual cost & hours booked
  committed                   : POs/subs not yet costed (from latest projection)
  Forecast cost at completion is driven by the PM's latest projection, in this order:
    1. Cost at completion ($)                 -> forecast = that
    2. Cost to complete ($)                   -> forecast = CTD + committed + CTC
    3. Hours at completion  (labour)          -> CTC = (HAC - hrs_to_date) x $/hr
    4. Hours to complete    (labour)          -> CTC = HTC x $/hr
    5. % complete                             -> total = CTD / %; CTC = total - CTD - committed
    6. none                                   -> burn the remaining budget
  $/hr for hours-based projections: manual override, budget $/hr (budget_cost/budget_hours),
  or actual average $/hr to date (cost_to_date/hours_to_date). 'auto' = actual if hours
  booked, else budget.

Revenue & profit (internal view): billed-to-date per phase is real revenue; projected
revenue at completion carries the realized billing ratio (billed/cost) forward over the
remaining forecast cost. Projected profit = projected revenue - forecast cost.
"""
from __future__ import annotations

from sqlalchemy import func
from sqlalchemy.orm import Session

from . import billing as B
from .models import CostEntry, PhaseCode, Projection


def _latest_projections(db: Session, project_id: int) -> dict[str, Projection]:
    out: dict[str, Projection] = {}
    for p in (db.query(Projection).filter(Projection.project_id == project_id)
              .order_by(Projection.as_of_date.asc(), Projection.id.asc()).all()):
        out[p.phase_code] = p
    return out


def _actuals_by_phase(db: Session, project_id: int) -> dict[str, dict]:
    out: dict[str, dict] = {}

    def d(phase):
        return out.setdefault(phase or "(none)", {"cost": 0.0, "hours": 0.0})

    # cost: exclude superseded estimates (actuals have replaced them)
    for phase, cost in (db.query(CostEntry.phase_code, func.coalesce(func.sum(CostEntry.cost_amount), 0.0))
                        .filter(CostEntry.project_id == project_id, CostEntry.superseded.is_(False))
                        .group_by(CostEntry.phase_code).all()):
        d(phase)["cost"] += cost or 0.0
    # hours: from billable labour (Procore) only, so cost-only Spectrum labour doesn't double them
    for phase, hrs in (db.query(CostEntry.phase_code, func.coalesce(func.sum(CostEntry.quantity), 0.0))
                       .filter(CostEntry.project_id == project_id, CostEntry.category == "L",
                               CostEntry.billable.is_(True))
                       .group_by(CostEntry.phase_code).all()):
        d(phase)["hours"] += hrs or 0.0
    return out


def _billed_by_phase(db: Session, project_id: int):
    """Revenue (billed) booked per phase, respecting billable flag + non-billable phases."""
    ctx = B.rate_context(db, project_id)
    nb = B.excluded_billing_phases(db, project_id)
    out: dict[str, float] = {}
    for e in db.query(CostEntry).filter(CostEntry.project_id == project_id,
                                        CostEntry.billable.is_(True)).all():
        if e.phase_code in nb:
            continue
        out[e.phase_code] = out.get(e.phase_code, 0.0) + B.bill_entry(ctx, e)[1]
    return out, ctx["mk"]


def budget_report(db: Session, project_id: int) -> dict:
    phases = db.query(PhaseCode).filter(PhaseCode.project_id == project_id).order_by(PhaseCode.code).all()
    actuals = _actuals_by_phase(db, project_id)
    projs = _latest_projections(db, project_id)
    billed_map, mk = _billed_by_phase(db, project_id)

    rows, seen = [], set()
    for ph in phases:
        seen.add(ph.code)
        act = actuals.get(ph.code, {"cost": 0.0, "hours": 0.0})
        rows.append(_row(ph.code, ph.description, ph.cost_category, ph.billable,
                         ph.budget_cost, ph.budget_hours, act, billed_map.get(ph.code, 0.0),
                         projs.get(ph.code), mk, ph.billing_type))
    for code, act in actuals.items():
        if code in seen or code == "(none)":
            continue
        rows.append(_row(code, "(unbudgeted)", "?", True, 0.0, 0.0, act,
                         billed_map.get(code, 0.0), projs.get(code), mk, "TM"))

    keys = ("budget_cost", "cost_to_date", "committed", "etc", "forecast", "variance",
            "billed_to_date", "proj_revenue", "proj_profit", "budget_hours", "hours_to_date")
    totals = {k: round(sum(r[k] for r in rows), 2) for k in keys}
    totals["margin_pct"] = round(totals["proj_profit"] / totals["proj_revenue"] * 100, 1) if totals["proj_revenue"] else 0.0
    return {"rows": rows, "totals": totals}


def _row(code, desc, cat, billable, budget_cost, budget_hours, act, billed_td, proj, mk, billing_type="TM") -> dict:
    ctd = round(act["cost"], 2)
    htd = round(act["hours"], 1)
    committed = round(proj.committed, 2) if proj else 0.0
    budget_rate = round(budget_cost / budget_hours, 2) if budget_hours else 0.0
    avg_rate = round(ctd / htd, 2) if htd else 0.0

    def rate():
        if proj:
            b = proj.rate_basis or "auto"
            if b == "manual" and proj.rate_per_hour:
                return proj.rate_per_hour
            if b == "budget":
                return budget_rate or avg_rate
            if b == "actual":
                return avg_rate or budget_rate
        return avg_rate or budget_rate  # auto

    forecast_hours, mode = 0.0, ""
    if proj and proj.cost_at_completion:
        forecast = round(proj.cost_at_completion, 2)
        etc = round(max(forecast - ctd - committed, 0.0), 2)
        mode = "cost at completion"
    elif proj and proj.est_to_complete:
        etc = round(proj.est_to_complete, 2)
        forecast = round(ctd + committed + etc, 2)
        mode = "cost to complete"
    elif proj and proj.hours_at_completion:
        etc = round(max(proj.hours_at_completion - htd, 0.0) * rate(), 2)
        forecast = round(ctd + committed + etc, 2)
        forecast_hours = round(proj.hours_at_completion, 1)
        mode = f"hrs @ completion @ {rate():.2f}/hr"
    elif proj and proj.hours_to_complete:
        etc = round(proj.hours_to_complete * rate(), 2)
        forecast = round(ctd + committed + etc, 2)
        forecast_hours = round(htd + proj.hours_to_complete, 1)
        mode = f"hrs to complete @ {rate():.2f}/hr"
    elif proj and proj.pct_complete and proj.pct_complete > 0:
        total = ctd / (proj.pct_complete / 100.0)
        etc = round(max(total - ctd - committed, 0.0), 2)
        forecast = round(ctd + committed + etc, 2)
        mode = f"{proj.pct_complete}% complete"
    else:
        etc = round(max(budget_cost - ctd - committed, 0.0), 2)
        forecast = round(ctd + committed + etc, 2)
        mode = "budget"
    variance = round(budget_cost - forecast, 2)

    # revenue / projected billed value ("external" uses avg billed rate for hours)
    avg_billed_rate = round(billed_td / htd, 2) if htd else 0.0
    if not billable:
        proj_rev = 0.0
    elif proj and (proj.hours_at_completion or proj.hours_to_complete) and avg_billed_rate:
        # value remaining hours at the average billed rate to date
        proj_rev = round(billed_td + max(forecast_hours - htd, 0.0) * avg_billed_rate, 2)
    elif ctd > 0:
        proj_rev = round(billed_td + max(forecast - ctd, 0.0) * (billed_td / ctd), 2)
    else:
        proj_rev = round(forecast * (1 + mk.get(cat, 0.0)), 2)
    proj_profit = round(proj_rev - forecast, 2)   # internal: value − our cost
    margin_pct = round(proj_profit / proj_rev * 100, 1) if proj_rev else 0.0

    return {
        "code": code, "description": desc, "category": cat, "billable": billable,
        "billing_type": billing_type, "lump_sum": billing_type == "LS",
        "budget_cost": round(budget_cost, 2), "budget_hours": round(budget_hours, 1),
        "cost_to_date": ctd, "hours_to_date": htd,
        "committed": committed, "etc": etc, "forecast": forecast, "variance": variance,
        "budget_rate": budget_rate, "avg_rate": avg_rate, "avg_billed_rate": avg_billed_rate,
        "forecast_hours": forecast_hours,
        "billed_to_date": round(billed_td, 2), "proj_revenue": proj_rev,
        "proj_profit": proj_profit, "margin_pct": margin_pct,
        "pct_spent": round(ctd / budget_cost * 100.0, 1) if budget_cost else 0.0,
        "proj_mode": mode,
        "proj_note": proj.note if proj else "", "proj_by": proj.created_by if proj else "",
        "proj_as_of": proj.as_of_date.isoformat() if proj else "",
    }
