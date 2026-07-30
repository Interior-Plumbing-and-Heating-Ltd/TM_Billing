"""Seed a rate set (from the IPH rate-builder workbooks) + a demo project, and
load the sample import files.

Run:  python -m app.seed            (seed if empty)
      python -m app.seed --reset    (drop demo project + reseed)
"""
from __future__ import annotations

import sys
from pathlib import Path

from .database import SessionLocal, init_db
from .ingest.importers import import_file
from .ingest.job_setup import import_job_setup
from .ingest.rate_builder import load_rate_set
from .models import CostEntry, PhaseCode, PhaseSOVMap, Project, RateSet, SOVItem

ROOT = Path(__file__).resolve().parent.parent
SAMPLES = ROOT / "samples"
RATE_SHEETS = ROOT / "rate_sheets"
JOB_SETUPS = ROOT / "job_setups"

HVC_LABOUR = RATE_SHEETS / "HVC_Industrial_Labour_Rates_2026.xlsx"
HVC_EQUIP = RATE_SHEETS / "IPH_Equipment_Rates_2026.xlsx"
DC_LABOUR = RATE_SHEETS / "DataCentre_Vancouver_Rates_2026.xlsx"
HILLSIDE_SETUP = JOB_SETUPS / "Hillside_DC_TI_261036_TM_Budget.xlsm"

SOV = [
    ("1", "Plumbing", 250000.0, 1),
    ("2", "HVAC", 400000.0, 2),
    ("3", "Fire Protection", 120000.0, 3),
    ("4", "General Conditions / Other", 30000.0, 4),
]

PHASES = [
    ("01-100", "Underground Plumbing", "L", 400, 40000.0),
    ("01-200", "Above Ground Plumbing", "L", 900, 90000.0),
    ("02-100", "HVAC Ductwork", "L", 700, 70000.0),
    ("02-200", "HVAC Piping", "L", 600, 60000.0),
    ("03-100", "Fire Protection", "L", 300, 30000.0),
    ("M-100", "Plumbing Material", "M", 0, 15000.0),
    ("M-200", "HVAC Material", "M", 0, 20000.0),
    ("E-100", "Equipment", "E", 0, 8000.0),
    ("S-100", "Insulation / Fire-stopping Sub", "S", 0, 12000.0),
    ("O-100", "Other / Consumables", "O", 0, 3000.0),
]

MAPS = {
    "01-100": [("1", 100)], "01-200": [("1", 100)], "M-100": [("1", 100)],
    "02-100": [("2", 100)], "02-200": [("2", 100)], "M-200": [("2", 100)],
    "03-100": [("3", 100)],
    "S-100": [("2", 60), ("3", 40)],
    "E-100": [("1", 50), ("2", 50)],
    "O-100": [("4", 100)],
}

SAMPLE_IMPORTS = [
    ("procore_time", "procore_time.csv"),
    ("procore_equipment", "procore_equipment.csv"),
    ("procore_dailylog", "procore_daily_logs.csv"),
    ("kojo", "kojo_materials.csv"),
    ("spectrum", "spectrum_costs.csv"),
]


def seed_rate_sets(db) -> RateSet:
    """Load the HVC Industrial rate set from the rate-builder workbooks."""
    hvc = db.query(RateSet).filter(RateSet.name == "HVC Industrial 2026").first()
    if not hvc:
        if not HVC_LABOUR.exists():
            # fall back to an empty default set so the app still runs
            hvc = RateSet(name="HVC Industrial 2026", division="Mechanical",
                          basis="Industrial", is_default=True)
            db.add(hvc); db.commit(); db.refresh(hvc)
            print("  ! rate-sheet workbooks not found; created empty default rate set")
            return hvc
        hvc = load_rate_set(
            db, name="HVC Industrial 2026", division="Mechanical", basis="Industrial",
            labour_path=str(HVC_LABOUR), equip_path=str(HVC_EQUIP), is_default=True,
        )
        c = getattr(hvc, "_load_counts", {})
        print(f"  loaded 'HVC Industrial 2026': {c.get('labour',0)} labour, "
              f"{c.get('equipment',0)} equipment, {c.get('markups',0)} markups")
    # Data-centre rate set (first live job) — RATE BUILDER 2026 format
    if not db.query(RateSet).filter(RateSet.name == "Vancouver DC 2026").first() and DC_LABOUR.exists():
        dc = load_rate_set(
            db, name="Vancouver DC 2026", division="Mechanical", basis="Commercial",
            labour_path=str(DC_LABOUR), equip_path=str(HVC_EQUIP), is_default=False,
        )
        c = getattr(dc, "_load_counts", {})
        print(f"  loaded 'Vancouver DC 2026' (client {dc.client}): {c.get('labour',0)} labour, "
              f"{c.get('equipment',0)} equipment, {c.get('markups',0)} markups")
    return hvc


def seed_hillside_project(db):
    """Hillside Data Centre TI — real SOV + phase mapping from the T&M Budget workbook."""
    p = db.query(Project).filter(Project.number == "26-1036").first()
    if not p:
        dc = db.query(RateSet).filter(RateSet.name == "Vancouver DC 2026").first()
        p = Project(number="26-1036", name="Hillside Data Centre TI — Mechanical",
                    gc="TBD", client="TNIS", status="Active",
                    spectrum_job="261036", procore_project_id="562949955378848",
                    rate_set_id=dc.id if dc else None)
        db.add(p); db.flush()
    # load SOV + phases + mapping if not already present
    if not db.query(SOVItem).filter(SOVItem.project_id == p.id).first() and HILLSIDE_SETUP.exists():
        r = import_job_setup(db, p.id, str(HILLSIDE_SETUP), replace=True)
        contract = db.query(SOVItem).filter(SOVItem.project_id == p.id).all()
        p.contract_value = round(sum(s.scheduled_value for s in contract), 2)
        db.commit()
        print(f"  created Hillside project {p.number}: {r['sov']} SOV lines, "
              f"{r['phases']} phase codes, {r['maps']} phase→SOV mappings "
              f"(contract ${p.contract_value:,.0f})")
    return p


def seed_demo(db, rate_set: RateSet):
    proj = db.query(Project).filter(Project.number == "24-1042").first()
    if proj:
        return proj
    proj = Project(number="24-1042", name="Riverside Medical Centre — Mechanical",
                   gc="Ledcor Construction", client="Interior Health",
                   spectrum_job="24-1042", status="Active", contract_value=800000.0,
                   rate_set_id=rate_set.id)
    db.add(proj); db.flush()

    sov_by_num = {}
    for num, desc, val, sort in SOV:
        s = SOVItem(project_id=proj.id, sov_number=num, description=desc,
                    scheduled_value=val, sort_order=sort)
        db.add(s); db.flush()
        sov_by_num[num] = s

    phase_by_code = {}
    for code, desc, cat, bh, bc in PHASES:
        p = PhaseCode(project_id=proj.id, code=code, description=desc,
                      cost_category=cat, budget_hours=bh, budget_cost=bc)
        db.add(p); db.flush()
        phase_by_code[code] = p

    for code, allocs in MAPS.items():
        for num, pct in allocs:
            db.add(PhaseSOVMap(project_id=proj.id, phase_code_id=phase_by_code[code].id,
                               sov_item_id=sov_by_num[num].id, allocation_pct=float(pct)))
    db.commit()
    return proj


def load_samples(db, proj):
    for source, fname in SAMPLE_IMPORTS:
        fpath = SAMPLES / fname
        if fpath.exists():
            b = import_file(db, proj.id, source, str(fpath), fname, imported_by="seed")
            print(f"  imported {fname:26s} [{source:18s}] -> {b.row_count} rows ({b.skipped} skipped)")


def reset(db):
    proj = db.query(Project).filter(Project.number == "24-1042").first()
    if proj:
        db.delete(proj); db.commit()
        print("  removed existing demo project 24-1042")


def main():
    init_db()
    db = SessionLocal()
    try:
        if "--reset" in sys.argv:
            reset(db)
        rs = seed_rate_sets(db)
        proj = seed_demo(db, rs)
        seed_hillside_project(db)
        if not db.query(CostEntry).filter(CostEntry.project_id == proj.id).first():
            print("Loading sample files:")
            load_samples(db, proj)
        print(f"\nSeed complete. Demo project: {proj.number} — {proj.name} "
              f"(id={proj.id}, rate set: {rs.name})")
    finally:
        db.close()


if __name__ == "__main__":
    main()
