"""Billing engine: cost -> charge-out rate / markup -> billed, rolled up to SOV.

Rate resolution uses the project's RateSet (falls back to the default set):
  * Labour  -> quantity x class rate for the entry's rate_type (ST/OT/DT/Blended)
  * Equipment -> days x daily charge-out rate (hours converted at equip hrs/day)
  * No matching rate -> cost x (1 + category markup %)
Labour/equipment class names are matched loosely (rate class is a word-substring
of the imported class, e.g. "Journeyman" matches "Journeyman Plumber").
"""
from __future__ import annotations

from datetime import date

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from .models import (
    ClassAlias, CostEntry, EquipmentRate, LaborRate, MarkupRule, PhaseCode,
    PhaseSOVMap, Project, RateSet, SOVItem, TMTicket,
)

CATS = ["L", "M", "E", "S", "O"]
CAT_LABEL = {"L": "Labour", "M": "Material", "E": "Equipment", "S": "Subcontract", "O": "Other"}


def excluded_billing_phases(db, project_id) -> set:
    """Phase codes NOT billed on T&M: non-billable phases + lump-sum ('LS') phases.
    Their cost is still tracked for job costing; they just never hit an LME."""
    return {c for (c,) in db.query(PhaseCode.code).filter(
        PhaseCode.project_id == project_id,
        or_(PhaseCode.billable.is_(False), PhaseCode.billing_type == "LS")).all()}


def resolve_rate_set(db: Session, project: Project | None) -> RateSet | None:
    if project and project.rate_set_id:
        rs = db.get(RateSet, project.rate_set_id)
        if rs:
            return rs
    return db.query(RateSet).filter(RateSet.is_default.is_(True)).first()


def rate_context(db: Session, project_id: int) -> dict:
    """Preload everything bill_entry needs for a project (one set of queries)."""
    proj = db.get(Project, project_id)
    rs = resolve_rate_set(db, proj)
    mk = {c: 0.0 for c in CATS}
    labour: list[LaborRate] = []
    equip: list[EquipmentRate] = []
    if rs:
        for r in db.query(MarkupRule).filter(MarkupRule.rate_set_id == rs.id).all():
            mk[r.cost_category] = r.markup_pct / 100.0
        labour = db.query(LaborRate).filter(LaborRate.rate_set_id == rs.id).all()
        equip = db.query(EquipmentRate).filter(EquipmentRate.rate_set_id == rs.id).all()
    # classification aliases (source class -> rate-set class), matched lower-case
    aliases = {a.from_name.strip().lower(): a.to_class
               for a in db.query(ClassAlias).all() if a.from_name and a.to_class}
    return {"rs": rs, "mk": mk, "labour": labour, "equip": equip, "aliases": aliases}


def _best_match(rates, get_name, *entry_names):
    """Pick the rate whose class name best matches any of the entry names.

    Preference order (directional — the rate class is the generic form and the
    imported class is the specific one, e.g. rate "Foreman" ⊂ entry "Foreman",
    rate "Journeyman" ⊂ entry "Journeyman Plumber"):
      1. rate-class contained in entry (longest such rate wins) — so a plain
         "Foreman" matches "Foreman", not "General Foreman".
      2. otherwise entry contained in rate (entry is the generic form).
    """
    ents = [(e or "").lower().strip() for e in entry_names if e]
    best, best_len = None, 0
    for r in rates:
        a = (get_name(r) or "").lower().strip()
        if not a:
            continue
        for b in ents:
            if b and a in b and len(a) > best_len:
                best, best_len = r, len(a)
    if best:
        return best
    for r in rates:
        a = (get_name(r) or "").lower().strip()
        for b in ents:
            if a and b and b in a and len(b) > best_len:
                best, best_len = r, len(b)
    return best


def _best_labour(ctx: dict, class_name: str) -> LaborRate | None:
    name = (class_name or "").strip()
    if not name:
        return None
    # an explicit alias (e.g. Procore 'Supervisor Level 2' -> 'Foreman') wins; fall
    # back to matching the original name if the aliased class isn't in the rate set.
    alias = (ctx.get("aliases") or {}).get(name.lower())
    if alias:
        hit = _best_match(ctx["labour"], lambda r: r.class_name, alias)
        if hit:
            return hit
    return _best_match(ctx["labour"], lambda r: r.class_name, name)


def _best_equip(ctx: dict, class_name: str, resource: str) -> EquipmentRate | None:
    return _best_match(ctx["equip"], lambda r: r.class_name, class_name, resource)


def bill_entry(ctx: dict, entry: CostEntry) -> tuple[float, float]:
    """Return (cost, billed) for one entry using the resolved rate context."""
    cost = entry.cost_amount or 0.0
    qty = entry.quantity or 0.0
    rs = ctx["rs"]

    if entry.category == "L":
        lr = _best_labour(ctx, entry.class_name) or _best_labour(ctx, entry.resource)
        if lr:
            rate = {"ST": lr.bill_rate, "OT": lr.ot_rate, "DT": lr.dt_rate,
                    "BL": lr.blended_rate}.get(entry.rate_type or "ST", lr.bill_rate) or lr.bill_rate
            if rate:
                return cost, round(qty * rate, 2)

    if entry.category == "E":
        er = _best_equip(ctx, entry.class_name, entry.resource)
        if er and er.bill_rate:
            hpd = (rs.equip_hours_per_day if rs and rs.equip_hours_per_day else 10.0)
            u = (entry.unit or "").lower()
            days = qty / hpd if u in ("hr", "hrs", "hour", "hours", "") else qty
            return cost, round(days * er.bill_rate, 2)

    return cost, round(cost * (1 + ctx["mk"].get(entry.category, 0.0)), 2)


def master_summary(db, project_id) -> dict:
    """LME Master Summary log: one row per LME ticket (+ an Unassigned bucket),
    rolling up labour hrs/cost, equipment, materials, subs, LOA/travel, total cost,
    billed and margin, with a running billed-to-date and an estimated-vs-actual
    labour-cost split (the reconciliation gap vs accounting)."""
    ctx = rate_context(db, project_id)
    nb = excluded_billing_phases(db, project_id)
    tickets = db.query(TMTicket).filter(TMTicket.project_id == project_id).all()
    tickets.sort(key=lambda t: (t.period_start is None, t.period_start or date.min, t.id))
    tmap = {t.id: t for t in tickets}
    order = [t.id for t in tickets] + [0]

    def blank():
        return {"L": 0.0, "M": 0.0, "E": 0.0, "S": 0.0, "O": 0.0, "total_cost": 0.0,
                "labour_hours": 0.0, "labour_est": 0.0, "labour_actual": 0.0,
                "billed": 0.0, "loa_travel": 0.0}

    buckets: dict = {}
    for e in db.query(CostEntry).filter(CostEntry.project_id == project_id).all():
        b = buckets.setdefault(e.ticket_id or 0, blank())
        cost = e.cost_amount or 0.0
        if not e.superseded:                       # job cost excludes superseded estimates
            b[e.category] = b.get(e.category, 0.0) + cost
            b["total_cost"] += cost
            if e.category == "L":
                if (e.cost_basis or "actual") == "estimated":
                    b["labour_est"] += cost
                else:
                    b["labour_actual"] += cost
        if e.category == "L" and e.billable:        # hours from Procore (billable) only
            b["labour_hours"] += e.quantity or 0.0
        if e.billable and e.phase_code not in nb:   # billing unaffected by supersede
            b["billed"] += bill_entry(ctx, e)[1]
    for t in tickets:
        if t.id in buckets:
            lt = loa_travel_amount(db, project_id, ctx, t.period_start, t.period_end, t.id)
            buckets[t.id]["billed"] += lt["amount"]
            buckets[t.id]["loa_travel"] = lt["amount"]

    rows, running = [], 0.0
    for key in order:
        b = buckets.get(key)
        if not b:
            continue
        cost = round(b["total_cost"], 2)
        billed = round(b["billed"], 2)
        running += billed
        t = tmap.get(key)
        rows.append({
            "label": t.ticket_number if t else "Unassigned",
            "title": t.title if t else "",
            "period": (f"{t.period_start} → {t.period_end}" if t and t.period_start else ""),
            "status": t.status if t else "",
            "ticket_id": key or None,
            "labour_hours": round(b["labour_hours"], 1), "labour_cost": round(b["L"], 2),
            "equip_cost": round(b["E"], 2), "material": round(b["M"], 2),
            "sub": round(b["S"], 2), "other": round(b["O"], 2), "loa_travel": round(b["loa_travel"], 2),
            "total_cost": cost, "billed": billed, "margin": round(billed - cost, 2),
            "margin_pct": round((billed - cost) / billed * 100, 1) if billed else 0.0,
            "labour_est": round(b["labour_est"], 2), "labour_actual": round(b["labour_actual"], 2),
            "billed_to_date": round(running, 2),
        })

    def s(k):
        return round(sum(r[k] for r in rows), 2)
    tb, tc = s("billed"), s("total_cost")
    totals = {"labour_hours": round(sum(r["labour_hours"] for r in rows), 1),
              "labour_cost": s("labour_cost"), "equip_cost": s("equip_cost"),
              "material": s("material"), "sub": s("sub"), "other": s("other"),
              "loa_travel": s("loa_travel"), "total_cost": tc, "billed": tb,
              "margin": round(tb - tc, 2), "margin_pct": round((tb - tc) / tb * 100, 1) if tb else 0.0,
              "labour_est": s("labour_est"), "labour_actual": s("labour_actual")}
    return {"rows": rows, "totals": totals}


def labour_reconciliation(db, project_id) -> dict:
    """Estimated (Procore) vs actual (Spectrum) labour by phase — the LEM-vs-accounting
    reconciliation. Estimated = category L, cost_basis 'estimated'; actual = cost_basis
    'actual' (Spectrum labour). Variance = actual − estimated."""
    rows_map: dict = {}

    def bucket(phase):
        return rows_map.setdefault(phase or "(none)",
                                   {"est_hours": 0.0, "est_cost": 0.0, "act_hours": 0.0, "act_cost": 0.0})

    for phase, hrs, cost in (db.query(CostEntry.phase_code,
                                      func.coalesce(func.sum(CostEntry.quantity), 0.0),
                                      func.coalesce(func.sum(CostEntry.cost_amount), 0.0))
                             .filter(CostEntry.project_id == project_id, CostEntry.category == "L",
                                     CostEntry.cost_basis == "estimated")
                             .group_by(CostEntry.phase_code).all()):
        b = bucket(phase); b["est_hours"] += hrs or 0.0; b["est_cost"] += cost or 0.0
    for phase, hrs, cost in (db.query(CostEntry.phase_code,
                                      func.coalesce(func.sum(CostEntry.quantity), 0.0),
                                      func.coalesce(func.sum(CostEntry.cost_amount), 0.0))
                             .filter(CostEntry.project_id == project_id, CostEntry.category == "L",
                                     CostEntry.cost_basis == "actual")
                             .group_by(CostEntry.phase_code).all()):
        b = bucket(phase); b["act_hours"] += hrs or 0.0; b["act_cost"] += cost or 0.0

    rows = []
    for phase, r in sorted(rows_map.items()):
        est, act = round(r["est_cost"], 2), round(r["act_cost"], 2)
        has_act = act != 0 or r["act_hours"] != 0
        variance = round(act - est, 2)
        rows.append({
            "phase": phase, "est_hours": round(r["est_hours"], 1), "est_cost": est,
            "act_hours": round(r["act_hours"], 1), "act_cost": act,
            "variance": variance if has_act else 0.0,
            "variance_pct": round(variance / est * 100, 1) if (has_act and est) else 0.0,
            "status": "reconciled" if has_act else "pending",
        })
    te = round(sum(r["est_cost"] for r in rows), 2)
    ta = round(sum(r["act_cost"] for r in rows), 2)
    pending = round(sum(r["est_cost"] for r in rows if r["status"] == "pending"), 2)
    totals = {"est_cost": te, "act_cost": ta, "variance": round(ta - te, 2),
              "pending_est": pending,
              "est_hours": round(sum(r["est_hours"] for r in rows), 1),
              "act_hours": round(sum(r["act_hours"] for r in rows), 1)}
    return {"rows": rows, "totals": totals}


def loa_travel_amount(db, project_id, ctx, start=None, end=None, ticket_id=None) -> dict:
    """LOA + travel billed as a separate line (rate set mode='separate').

    Charged per worker-day = distinct (worker, work_date) among billable labour
    entries in the period. Returns zeros when the rate set bakes LOA/travel into
    the hourly rate (mode='included').
    """
    rs = ctx.get("rs")
    if not rs or rs.loa_travel_mode != "separate":
        return {"amount": 0.0, "worker_days": 0, "per_day": 0.0}
    per = round((rs.loa_per_day or 0.0) + (rs.travel_per_day or 0.0), 2)
    if per <= 0:
        return {"amount": 0.0, "worker_days": 0, "per_day": 0.0}
    rows = _entries_query(db, project_id, start, end, ticket_id).filter(CostEntry.category == "L").all()
    wd = {(e.resource or "", e.work_date) for e in rows if e.work_date}
    return {"amount": round(len(wd) * per, 2), "worker_days": len(wd), "per_day": per}


def lem_detail(db, project_id, start=None, end=None, ticket_id=None) -> dict:
    """Labour / Equipment / Material detail for a client LEM sign-off sheet."""
    ctx = rate_context(db, project_id)
    sections = {c: [] for c in CATS}
    q = _entries_query(db, project_id, start, end, ticket_id).order_by(
        CostEntry.category, CostEntry.work_date, CostEntry.resource)
    for e in q:
        _cost, billed = bill_entry(ctx, e)
        qty = e.quantity or 0.0
        # effective unit rate for this line (labour $/hr for the ST/OT/DT it carries)
        rate = round(billed / qty, 2) if qty else 0.0
        sections[e.category].append({"e": e, "billed": billed, "rate": rate})
    totals = {c: round(sum(x["billed"] for x in rows), 2) for c, rows in sections.items()}
    lt = loa_travel_amount(db, project_id, ctx, start, end, ticket_id)
    return {"sections": sections, "totals": totals,
            "grand": round(sum(totals.values()) + lt["amount"], 2),
            "loa_travel": lt, "labels": CAT_LABEL, "rate_set": ctx["rs"]}


def _entries_query(db, project_id, start=None, end=None, ticket_id=None, only_billable=True):
    q = db.query(CostEntry).filter(CostEntry.project_id == project_id)
    if only_billable:
        q = q.filter(CostEntry.billable.is_(True))
        # exclude non-billable + lump-sum phases from T&M billing (still tracked for cost)
        nb = list(excluded_billing_phases(db, project_id))
        if nb:
            q = q.filter(~CostEntry.phase_code.in_(nb))
    if ticket_id is not None:
        q = q.filter(CostEntry.ticket_id == ticket_id)
    if start:
        q = q.filter(CostEntry.work_date >= start)
    if end:
        q = q.filter(CostEntry.work_date <= end)
    return q


def summarize_by_category(db, project_id, start=None, end=None, ticket_id=None) -> dict:
    ctx = rate_context(db, project_id)
    rows = {c: {"cost": 0.0, "billed": 0.0, "qty": 0.0} for c in CATS}
    for e in _entries_query(db, project_id, start, end, ticket_id):
        cost, billed = bill_entry(ctx, e)
        r = rows[e.category]
        r["cost"] += cost
        r["billed"] += billed
        r["qty"] += e.quantity or 0.0
    total_cost = sum(r["cost"] for r in rows.values())
    total_bill = sum(r["billed"] for r in rows.values())
    lt = loa_travel_amount(db, project_id, ctx, start, end, ticket_id)
    total_bill += lt["amount"]
    return {
        "rows": rows, "markup": ctx["mk"], "rate_set": ctx["rs"], "loa_travel": lt,
        "total_cost": round(total_cost, 2),
        "total_billed": round(total_bill, 2),
        "total_markup": round(total_bill - total_cost, 2),
        "labels": CAT_LABEL,
    }


def rollup_to_sov(db, project_id, start=None, end=None, ticket_id=None) -> dict:
    ctx = rate_context(db, project_id)
    phase_by_code = {p.code: p for p in db.query(PhaseCode).filter(PhaseCode.project_id == project_id).all()}
    maps = db.query(PhaseSOVMap).filter(PhaseSOVMap.project_id == project_id).all()
    sov_by_id = {s.id: s for s in db.query(SOVItem).filter(SOVItem.project_id == project_id).all()}
    # allocations keyed by (phase_code_id, category); "" category = applies to all
    alloc: dict[tuple[int, str], list[tuple[int, float]]] = {}
    for m in maps:
        alloc.setdefault((m.phase_code_id, m.cost_category or ""), []).append(
            (m.sov_item_id, m.allocation_pct / 100.0))

    sov_rows = {s.id: {"sov": s, "cost": 0.0, "billed": 0.0} for s in sov_by_id.values()}
    unmapped = {"cost": 0.0, "billed": 0.0, "phases": set()}

    for e in _entries_query(db, project_id, start, end, ticket_id):
        cost, billed = bill_entry(ctx, e)
        p = phase_by_code.get(e.phase_code)
        # prefer a category-specific mapping, fall back to the all-category one
        allocs = None
        if p:
            allocs = alloc.get((p.id, e.category)) or alloc.get((p.id, ""))
        if not allocs:
            unmapped["cost"] += cost
            unmapped["billed"] += billed
            if e.phase_code:
                unmapped["phases"].add(e.phase_code)
            continue
        for sov_id, pct in allocs:
            if sov_id in sov_rows:
                sov_rows[sov_id]["cost"] += cost * pct
                sov_rows[sov_id]["billed"] += billed * pct

    out = []
    for row in sorted(sov_rows.values(), key=lambda r: (r["sov"].sort_order, r["sov"].sov_number)):
        s = row["sov"]
        this_period = round(row["billed"], 2)
        prev = round(s.billed_to_date or 0.0, 2)
        to_date = round(prev + this_period, 2)
        sched = s.scheduled_value or 0.0
        out.append({
            "id": s.id, "sov_number": s.sov_number, "description": s.description,
            "scheduled_value": sched,
            "cost": round(row["cost"], 2), "billed": this_period,
            "markup": round(row["billed"] - row["cost"], 2),
            "previously_billed": prev, "this_period": this_period, "billed_to_date": to_date,
            "pct_complete": round(to_date / sched * 100, 1) if sched else 0.0,
            "remaining": round(sched - to_date, 2),
        })
    lt = loa_travel_amount(db, project_id, ctx, start, end, ticket_id)
    return {
        "sov": out,
        "unmapped": {"cost": round(unmapped["cost"], 2), "billed": round(unmapped["billed"], 2),
                     "phases": sorted(unmapped["phases"])},
        "loa_travel": lt,
        "total_cost": round(sum(r["cost"] for r in out) + unmapped["cost"], 2),
        "total_billed": round(sum(r["billed"] for r in out) + unmapped["billed"] + lt["amount"], 2),
    }
