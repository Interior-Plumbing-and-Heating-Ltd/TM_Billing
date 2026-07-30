"""Load IPH rate-builder workbooks into a RateSet.

Two source workbooks:
  * HVC labour sheet  — tab "IPH Mechanical Letterhead" (Schedule of Rates:
      Classification / Regular / Overtime / Double-time / Blended 12-hr) plus the
      Material / Subcontractor / Equipment markups and pickup-truck day rate;
      tab "RATE CALC" for the loaded straight-time labour cost per class.
  * Equipment template — tab "Schedule of Rates" (Description / Category /
      Daily / Weekly / 4-Week) plus tab "Assumptions" (billable hours per day).

Re-importing updates the same-named RateSet in place, so refreshing rates each
year is a re-import — no data re-entry.
"""
from __future__ import annotations

from datetime import date, datetime

from openpyxl import load_workbook
from sqlalchemy.orm import Session

from ..models import EquipmentRate, LaborRate, MarkupRule, RateSet
from .readers import parse_num

# Letterhead classification -> RATE CALC classification (for loaded cost lookup)
LABOUR_COST_ALIAS = {
    "general foreman": "general foreman",
    "foreman": "foreman",
    "lead hand": "leadhand",
    "leadhand": "leadhand",
    "journeyman": "journeyman",
    "uncertified journeyman": "uncertified",
    "uncertified": "uncertified",
    "apprentice": "apprentice 3",
    "labourer": "skilled laborer",
    "laborer": "skilled laborer",
    "field welder": "field welder",
    "shop welder": "shop welder",
    "safety advisor": "safety advisor",
    "project coordinator": "project coordinator",
}


def _norm(s) -> str:
    return str(s or "").strip().lower().replace("*", "").replace("  ", " ")


def _as_date(v):
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    return None


# --------------------------------------------------------------------------- #
# Parsers — two IPH rate-builder layouts, auto-detected
# --------------------------------------------------------------------------- #
def parse_labour(path: str) -> dict:
    """Detect the workbook layout and return a normalized labour-rate dict."""
    wb = load_workbook(path, data_only=True, read_only=True)
    sheets = wb.sheetnames
    try:
        if "IPH Mechanical Letterhead" in sheets:
            return _parse_hvc(wb)
        if any(_norm(s) in ("client rate sheet", "labour rate sheet") for s in sheets) \
                or "Rate Build-Up" in sheets or "Setup" in sheets:
            return _parse_ratebuilder2026(wb)
        # last resort: try the RB2026 finder (searches for the header text)
        return _parse_ratebuilder2026(wb)
    finally:
        wb.close()


def _parse_hvc(wb) -> dict:
    """HVC letterhead layout: RATE CALC (loaded cost) + IPH Mechanical Letterhead."""
    cost_by_class: dict[str, float] = {}
    if "RATE CALC" in wb.sheetnames:
        for row in wb["RATE CALC"].iter_rows(min_row=6, max_row=30, values_only=True):
            cls = row[0] if row else None
            if not cls or not str(cls).strip():
                continue
            g = parse_num(row[6]) if len(row) > 6 else 0            # Total ST
            burden = sum(parse_num(row[i]) for i in range(9, 16) if len(row) > i)  # EI..Extended
            loaded = round(g + burden, 2)
            if loaded > 0:
                cost_by_class[_norm(cls)] = loaded

    grid = list(wb["IPH Mechanical Letterhead"].iter_rows(values_only=True))
    meta = {"client": "", "project": "", "effective": None, "through": None}
    markups = {"M": 0.0, "S": 0.0, "E": 0.0}
    pickup, labour_hpd, header_row = 0.0, 8.0, None

    for i, row in enumerate(grid):
        cells = list(row) + [None] * 6
        lbl_d = str(cells[3] or "").strip().lower()
        if lbl_d.startswith("client"):
            meta["client"] = str(cells[4] or "").strip()
        elif lbl_d.startswith("project"):
            meta["project"] = str(cells[4] or "").strip()
        elif lbl_d.startswith("rates effective"):
            meta["effective"] = _as_date(cells[4])
        elif lbl_d.startswith("through"):
            meta["through"] = _as_date(cells[4])
        lbl_f = str(cells[5] or "").strip().lower()
        if lbl_f == "material markup":
            markups["M"] = parse_num(cells[6]) * 100
        elif lbl_f == "subcontractor markup":
            markups["S"] = parse_num(cells[6]) * 100
        elif lbl_f == "equipment markup":
            markups["E"] = parse_num(cells[6]) * 100
        elif lbl_f.startswith("pick-up truck"):
            pickup = parse_num(cells[6])
        elif lbl_f.startswith("regular hours per day"):
            labour_hpd = parse_num(cells[6]) or 8.0
        if str(cells[0] or "").strip().lower() == "labour classification":
            header_row = i

    labour = []
    if header_row is not None:
        for row in grid[header_row + 1:]:
            cells = list(row) + [None] * 5
            cls, reg = cells[0], parse_num(cells[1])
            if not cls or not str(cls).strip() or reg <= 0:
                continue
            key = _norm(cls)
            cost = cost_by_class.get(LABOUR_COST_ALIAS.get(key, key), 0.0)
            approx = cost <= 0
            if approx:
                cost = round(reg / 1.55, 2)
            labour.append({"class_name": str(cls).strip(), "regular": reg,
                           "ot": parse_num(cells[2]), "dt": parse_num(cells[3]),
                           "blended": parse_num(cells[4]), "cost": cost, "cost_approx": approx})
    return {"meta": meta, "markups": markups, "pickup": pickup,
            "labour_hours_per_day": labour_hpd, "shop_overhead": 0.0, "labour": labour}


def _parse_ratebuilder2026(wb) -> dict:
    """RATE BUILDER 2026 layout: 'Client Rate Sheet' schedule + 'Setup' markup factor.

    No per-class cost or blended column on the schedule; loaded cost is derived
    as Regular / labour-markup (equals the workbook's 'IPH COST ST').
    """
    # labour markup factor from Setup ("Labour Markup (x)")
    labour_markup = 1.37
    if "Setup" in wb.sheetnames:
        for row in wb["Setup"].iter_rows(values_only=True):
            for j, cell in enumerate(row):
                if isinstance(cell, str) and cell.strip().lower().startswith("labour markup"):
                    m = parse_num(row[j + 1]) if j + 1 < len(row) else 0
                    if m > 1:
                        labour_markup = m

    # find the schedule sheet + header row
    sheet = None
    for name in wb.sheetnames:
        if _norm(name) in ("client rate sheet", "labour rate sheet"):
            sheet = wb[name]
            break
    if sheet is None:
        for name in wb.sheetnames:
            ws = wb[name]
            for row in ws.iter_rows(min_row=1, max_row=20, values_only=True):
                if row and any(isinstance(c, str) and "labour classification" in c.lower() for c in row):
                    sheet = ws
                    break
            if sheet:
                break
    grid = list(sheet.iter_rows(values_only=True)) if sheet else []

    meta = {"client": "", "project": "", "effective": None, "through": None}
    markups = {"M": 0.0, "S": 0.0, "E": 0.0, "O": 0.0}
    shop_oh = 0.0
    labour = []
    header_row = None

    for i, row in enumerate(grid):
        cells = list(row) + [None] * 6
        for lbl_i, val_i in ((1, 2), (3, 4)):   # label/value pairs across the row
            lbl = str(cells[lbl_i] or "").strip().lower()
            val = cells[val_i]
            if lbl == "client":
                meta["client"] = str(val or "").strip()
            elif lbl == "project":
                meta["project"] = str(val or "").strip()
            elif lbl == "date":
                meta["effective"] = _as_date(val) or meta["effective"]
        lbl_b = str(cells[1] or "").strip().lower()
        if lbl_b == "materials":
            markups["M"] = parse_num(cells[2]) * 100
        elif lbl_b == "subtrades":
            markups["S"] = parse_num(cells[2]) * 100
        elif lbl_b == "rental equipment":
            markups["E"] = parse_num(cells[2]) * 100
        elif lbl_b in ("permits", "freight"):
            markups["O"] = max(markups["O"], parse_num(cells[2]) * 100)
        elif lbl_b.startswith("shop / fabrication overhead") or lbl_b.startswith("shop overhead"):
            shop_oh = parse_num(cells[2])
        if lbl_b == "labour classification":
            header_row = i

    if header_row is not None:
        for row in grid[header_row + 1:]:
            cells = list(row) + [None] * 5
            cls, reg = cells[1], parse_num(cells[2])
            if not cls or not str(cls).strip():
                break                      # end of labour block
            if reg <= 0:
                continue
            cost = round(reg / labour_markup, 2) if labour_markup else 0.0
            labour.append({"class_name": str(cls).strip(), "regular": reg,
                           "ot": parse_num(cells[3]), "dt": parse_num(cells[4]),
                           "blended": 0.0, "cost": cost, "cost_approx": False})

    return {"meta": meta, "markups": markups, "pickup": 0.0,
            "labour_hours_per_day": 8.0, "shop_overhead": shop_oh, "labour": labour}


def parse_equipment(path: str) -> dict:
    wb = load_workbook(path, data_only=True, read_only=True)
    equip_hpd = 10.0
    if "Assumptions" in wb.sheetnames:
        for row in wb["Assumptions"].iter_rows(values_only=True):
            for j, c in enumerate(row):
                if isinstance(c, str) and c.strip().lower().startswith("billable hours per day"):
                    equip_hpd = parse_num(row[j + 1]) or 10.0

    rows = []
    ws = wb["Schedule of Rates"]
    for row in ws.iter_rows(min_row=7, values_only=True):
        cells = list(row) + [None] * 6
        num, desc, cat, daily, weekly, fourwk = cells[0], cells[1], cells[2], cells[3], cells[4], cells[5]
        if not isinstance(num, (int, float)):
            continue
        d = parse_num(daily)
        if not desc or d <= 0:
            continue
        rows.append({"class_name": str(desc).strip(), "category": str(cat or "").strip(),
                     "daily": d, "weekly": parse_num(weekly), "four_week": parse_num(fourwk)})
    wb.close()
    return {"equip_hours_per_day": equip_hpd, "rows": rows}


# --------------------------------------------------------------------------- #
# Loader
# --------------------------------------------------------------------------- #
def load_rate_set(db: Session, name: str, division: str = "", client: str = "",
                  basis: str = "", labour_path: str | None = None,
                  equip_path: str | None = None, is_default: bool = False) -> RateSet:
    rs = db.query(RateSet).filter(RateSet.name == name).first()
    if not rs:
        rs = RateSet(name=name)
        db.add(rs)
    rs.division, rs.client, rs.basis, rs.is_default = division, client, basis, is_default
    db.flush()

    counts = {"labour": 0, "equipment": 0, "markups": 0, "approx_cost": 0}

    if labour_path:
        data = parse_labour(labour_path)
        rs.labour_hours_per_day = data["labour_hours_per_day"]
        rs.pickup_day_rate = data["pickup"]
        rs.source_file = (rs.source_file + "; " if rs.source_file else "") + labour_path.split("/")[-1].split("\\")[-1]
        if data["meta"]["effective"]:
            rs.effective_date = data["meta"]["effective"]
        if data["meta"]["through"]:
            rs.through_date = data["meta"]["through"]
        if not client and data["meta"]["client"]:
            rs.client = data["meta"]["client"]
        if data.get("shop_overhead"):
            rs.notes = f"Shop / fabrication overhead ${data['shop_overhead']:.2f}/hr — billed separately per in-shop fab labour hour."
        # replace labour rows
        db.query(LaborRate).filter(LaborRate.rate_set_id == rs.id).delete()
        for l in data["labour"]:
            db.add(LaborRate(rate_set_id=rs.id, class_name=l["class_name"],
                             cost_rate=l["cost"], bill_rate=l["regular"],
                             ot_rate=l["ot"], dt_rate=l["dt"], blended_rate=l["blended"],
                             effective_date=rs.effective_date or date.today()))
            counts["labour"] += 1
            counts["approx_cost"] += 1 if l["cost_approx"] else 0
        # markups (labour billed via rate, so set L markup 0)
        db.query(MarkupRule).filter(MarkupRule.rate_set_id == rs.id).delete()
        mk = {"L": 0.0, "M": 0.0, "S": 0.0, "E": 0.0, "O": 0.0}
        mk.update(data["markups"])
        if not mk["O"]:
            mk["O"] = mk.get("M", 0.0)
        for cat, pct in mk.items():
            db.add(MarkupRule(rate_set_id=rs.id, cost_category=cat, markup_pct=round(pct, 2)))
            counts["markups"] += 1

    if equip_path:
        data = parse_equipment(equip_path)
        rs.equip_hours_per_day = data["equip_hours_per_day"]
        rs.source_file = (rs.source_file + "; " if rs.source_file else "") + equip_path.split("/")[-1].split("\\")[-1]
        db.query(EquipmentRate).filter(EquipmentRate.rate_set_id == rs.id).delete()
        for e in data["rows"]:
            db.add(EquipmentRate(rate_set_id=rs.id, class_name=e["class_name"], category=e["category"],
                                 unit="day", bill_rate=e["daily"], daily_rate=e["daily"],
                                 weekly_rate=e["weekly"], four_week_rate=e["four_week"],
                                 cost_rate=round(e["daily"] / 1.35, 2)))
            counts["equipment"] += 1
        # pickup truck as an equipment line
        if rs.pickup_day_rate:
            db.add(EquipmentRate(rate_set_id=rs.id, class_name="Pick-up Truck", category="Vehicle",
                                 unit="day", bill_rate=rs.pickup_day_rate, daily_rate=rs.pickup_day_rate))
            counts["equipment"] += 1

    db.commit()
    db.refresh(rs)
    rs._load_counts = counts  # transient, for reporting
    return rs
