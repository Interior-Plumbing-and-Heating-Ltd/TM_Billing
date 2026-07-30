"""Import a project's SOV + phase codes + category-aware phase→SOV mapping from
an IPH 'T&M Budget' workbook (e.g. the Job Set Up file).

Reads two tabs:
  * 'SOV For Submittal'  — the schedule of values (Pay Item # / Description / Budget Value)
  * 'Phase Code Detail'  — one row per phase+category, with the SOV each maps to,
                            plus hours and net (cost) budget.

The same phase can map to different SOV lines by category (e.g. Sprinkler MA →
Fire Protection Material, LA → Fire Protection Install), so mappings are written
per category. Re-importing replaces the project's SOV/phases/mapping.
"""
from __future__ import annotations

from openpyxl import load_workbook
from sqlalchemy.orm import Session

from ..models import PhaseCode, PhaseSOVMap, Project, SOVItem
from .readers import parse_num

# IPH category suffix -> our L/M/E/S/O
IPH_CAT = {"MA": "M", "LA": "L", "EQ": "E", "ER": "E", "ST": "S",
           "PL": "O", "AC": "O", "FR": "O", "": "O"}


def _txt(v) -> str:
    return "" if v is None else str(v).strip()


def _find_header(grid, needle, col_hint=None):
    needle = needle.lower()
    for i, row in enumerate(grid):
        for j, cell in enumerate(row):
            if isinstance(cell, str) and cell.strip().lower() == needle:
                return i, j
    return None, None


def parse_workbook(path: str) -> dict:
    wb = load_workbook(path, data_only=True, read_only=True)
    sov = _parse_sov(wb)
    phases, maps = _parse_phase_detail(wb)
    wb.close()
    return {"sov": sov, "phases": phases, "maps": maps}


def _parse_sov(wb) -> list[dict]:
    """Return [{number, description, value}] from 'SOV For Submittal'."""
    name = next((n for n in wb.sheetnames if "sov" in n.lower() and "submittal" in n.lower()), None)
    if not name:
        name = next((n for n in wb.sheetnames if n.lower().startswith("sov")), None)
    if not name:
        return []
    grid = list(wb[name].iter_rows(values_only=True))
    # header row: has 'Pay Item #' and 'Budget Value'
    hdr = None
    for i, row in enumerate(grid):
        joined = " ".join(_txt(c).lower() for c in row)
        if "pay item" in joined and ("budget value" in joined or "conract value" in joined or "contract value" in joined):
            hdr = i
            break
    if hdr is None:
        return []
    out = []
    for row in grid[hdr + 1:]:
        cells = list(row) + [None] * 4
        num, desc, val = _txt(cells[0]), _txt(cells[1]), parse_num(cells[2])
        if not desc:
            continue
        low = desc.lower()
        if low in ("base scope", "change order total", "grand total", "change orders"):
            break                       # end of base-scope block
        if not num or num.lower() in ("xx", "co#"):
            continue
        out.append({"number": num, "description": desc, "value": val})
    return out


def _parse_phase_detail(wb):
    """Return (phases, maps).

    phases: {code: {desc, category, budget_cost, budget_hours}}
    maps:   [{phase, category(L/M/E/S/O), sov_name, pct}]
    """
    name = next((n for n in wb.sheetnames if n.lower().strip() == "phase code detail"), None)
    if not name:
        name = next((n for n in wb.sheetnames if "phase code detail" in n.lower()), None)
    if not name:
        return {}, []
    grid = list(wb[name].iter_rows(values_only=True))
    # header row with 'Phase' and 'Cat.'
    hdr = None
    for i, row in enumerate(grid):
        joined = " ".join(_txt(c).lower() for c in row)
        if "phase description" in joined and "sov" in joined:
            hdr = i
            break
    if hdr is None:
        return {}, []

    phases: dict[str, dict] = {}
    seen_map: set[tuple[str, str]] = set()
    maps: list[dict] = []

    for row in grid[hdr + 1:]:
        cells = list(row) + [None] * 12
        sov_name = _txt(cells[2])          # C
        hrs = parse_num(cells[6])          # G
        phase = _txt(cells[7])             # H
        desc = _txt(cells[8])              # I
        raw_cat = _txt(cells[9]).upper()   # J
        net = parse_num(cells[11])         # L (net cost budget)
        if not phase:
            continue
        cat = IPH_CAT.get(raw_cat, "O")

        p = phases.setdefault(phase, {"desc": desc, "cats": set(),
                                      "budget_cost": 0.0, "budget_hours": 0.0})
        if desc and not p["desc"]:
            p["desc"] = desc
        p["cats"].add(cat)
        p["budget_cost"] += net
        if cat == "L":
            p["budget_hours"] += hrs

        if sov_name:
            key = (phase, cat)
            if key not in seen_map:
                seen_map.add(key)
                maps.append({"phase": phase, "category": cat, "sov_name": sov_name, "pct": 100.0})

    return phases, maps


def import_job_setup(db: Session, project_id: int, path: str, replace: bool = True,
                     default_billing_type: str = "TM", tm_codes: list | None = None) -> dict:
    data = parse_workbook(path)
    tm_codes = [t.strip() for t in (tm_codes or []) if t.strip()]

    def billing_type_for(code: str) -> str:
        if tm_codes:  # explicit T&M list/prefixes -> those are T&M, everything else lump sum
            return "TM" if any(code == t or code.startswith(t) for t in tm_codes) else "LS"
        return "LS" if default_billing_type == "LS" else "TM"
    if replace:
        db.query(PhaseSOVMap).filter(PhaseSOVMap.project_id == project_id).delete()
        db.query(SOVItem).filter(SOVItem.project_id == project_id).delete()
        db.query(PhaseCode).filter(PhaseCode.project_id == project_id).delete()
        db.flush()

    sov_by_name: dict[str, SOVItem] = {}
    for i, s in enumerate(data["sov"], 1):
        item = SOVItem(project_id=project_id, sov_number=s["number"],
                       description=s["description"], scheduled_value=s["value"], sort_order=i)
        db.add(item); db.flush()
        sov_by_name[s["description"].strip().lower()] = item

    phase_by_code: dict[str, PhaseCode] = {}
    for code, info in data["phases"].items():
        if info["budget_cost"] <= 0 and info["budget_hours"] <= 0 and \
           not any(m["phase"] == code for m in data["maps"]):
            continue  # skip empty, unmapped phases
        cats = info["cats"]
        cat = next(iter(cats)) if len(cats) == 1 else ""
        pc = PhaseCode(project_id=project_id, code=code, description=info["desc"],
                       cost_category=cat, budget_hours=round(info["budget_hours"], 1),
                       budget_cost=round(info["budget_cost"], 2),
                       billing_type=billing_type_for(code))
        db.add(pc); db.flush()
        phase_by_code[code] = pc

    made_maps = skipped_maps = 0
    for m in data["maps"]:
        pc = phase_by_code.get(m["phase"])
        sov = sov_by_name.get(m["sov_name"].strip().lower())
        if not pc or not sov:
            skipped_maps += 1
            continue
        db.add(PhaseSOVMap(project_id=project_id, phase_code_id=pc.id, sov_item_id=sov.id,
                           cost_category=m["category"], allocation_pct=m["pct"]))
        made_maps += 1

    db.commit()
    return {"sov": len(sov_by_name), "phases": len(phase_by_code),
            "maps": made_maps, "maps_skipped": skipped_maps}
