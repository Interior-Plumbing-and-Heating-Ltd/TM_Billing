"""Turn a source file into CostEntry / DailyLog rows, with dedupe + audit batch.

All file sources funnel through import_file(). The canonical field set is
resolved from column_maps, then each row becomes a typed record. Duplicate
rows (same source + external_id, or a content hash when no id) are skipped so
re-importing the same export is safe.
"""
from __future__ import annotations

from datetime import date

from sqlalchemy import func
from sqlalchemy.orm import Session

from .. import billing
from ..models import CostEntry, DailyLog, EquipmentRate, ImportBatch, LaborRate, Project
from . import column_maps as cm
from .readers import parse_date, parse_num, pick, read_rows


def _content_key(source: str, parts: list) -> str:
    return source + "|" + "|".join(str(p) for p in parts)


# cost multiplier applied to the straight-time base cost rate
RATE_MULT = {"ST": 1.0, "OT": 1.5, "DT": 2.0, "BL": 1.0}


def _labour_splits(row: dict, cols: dict) -> list[tuple[str, float]]:
    """Return [(rate_type, hours)] for a timesheet row.

    1) An explicit time-type column ("Time Type" = Regular/Overtime/Double-time)
       -> a single entry of that type for the row's hours.
    2) Separate Reg/OT/DT hour columns -> one entry per non-zero bucket.
    3) Neither -> all hours as straight time.
    """
    total = parse_num(pick(row, cols.get("quantity", [])))
    rt_text = str(pick(row, cols.get("rate_type", []))).strip().lower()
    if rt_text:
        return [(cm.RATE_TYPE_TEXT.get(rt_text, "ST"), total)]

    ot = parse_num(pick(row, cols.get("hours_ot", []))) if "hours_ot" in cols else 0.0
    dt = parse_num(pick(row, cols.get("hours_dt", []))) if "hours_dt" in cols else 0.0
    reg = parse_num(pick(row, cols.get("hours_reg", []))) if "hours_reg" in cols else 0.0
    if ot or dt or reg:
        st = reg if reg else max(total - ot - dt, 0.0)  # derive ST if only a total was given
        out = [(rt, h) for rt, h in (("ST", st), ("OT", ot), ("DT", dt)) if h]
        return out or [("ST", total)]

    return [("ST", total)]


def _lookup_cost_rate(db: Session, project_id: int, category: str, class_name: str) -> float:
    """Fall back to the project's rate set when the export has no cost rate.

    Class names are matched loosely (rate class is a word-substring of the
    imported class), same as the billing engine.
    """
    if not class_name or category not in ("L", "E"):
        return 0.0
    rs = billing.resolve_rate_set(db, db.get(Project, project_id))
    if not rs:
        return 0.0
    Model = LaborRate if category == "L" else EquipmentRate
    c = class_name.lower()
    best, best_len = None, 0
    for r in db.query(Model).filter(Model.rate_set_id == rs.id).all():
        k = (r.class_name or "").lower()
        if k and (k in c or c in k) and len(k) > best_len:
            best, best_len = r, len(k)
    return best.cost_rate if best else 0.0


def import_file(db: Session, project_id: int, source: str, path: str, filename: str,
                imported_by: str = "", sheet: str | None = None) -> ImportBatch:
    maps = cm.get_maps()
    if source not in maps:
        source = "generic"
    cfg = maps[source]
    cols = cfg["columns"]
    kind = cfg.get("kind", "material")

    rows = read_rows(path, sheet)
    batch = ImportBatch(project_id=project_id, source=source, kind=kind,
                        filename=filename, imported_by=imported_by, status="ok")
    db.add(batch)
    db.flush()  # get batch.id

    made = skipped = 0

    # Existing keys for dedupe (per project + source)
    if kind == "dailylog":
        existing = {
            d.external_id for d in db.query(DailyLog.external_id)
            .filter(DailyLog.project_id == project_id, DailyLog.source == source).all() if d.external_id
        }
    else:
        existing = {
            e.external_id for e in db.query(CostEntry.external_id)
            .filter(CostEntry.project_id == project_id, CostEntry.source == source).all() if e.external_id
        }

    for row in rows:
        if kind == "dailylog":
            log_date = parse_date(pick(row, cols["log_date"]))
            ext = str(pick(row, cols.get("external_id", []))) or _content_key(
                source, [log_date, pick(row, cols["author"]), pick(row, cols["notes"])[:40]])
            if ext in existing:
                skipped += 1
                continue
            existing.add(ext)
            db.add(DailyLog(
                project_id=project_id, log_date=log_date,
                author=str(pick(row, cols["author"])),
                manpower=int(parse_num(pick(row, cols["manpower"]))),
                weather=str(pick(row, cols["weather"])),
                notes=str(pick(row, cols["notes"])),
                source=source, external_id=ext,
            ))
            made += 1
            continue

        # ---- common fields ----
        category = _category_for(kind, row, cols)
        class_name = str(pick(row, cols.get("class_name", [])))
        wdate = parse_date(pick(row, cols.get("work_date", [])))
        phase = str(pick(row, cols.get("phase_code", [])))
        desc = str(pick(row, cols.get("description", [])))
        resource = str(pick(row, cols.get("resource", [])))
        unit = str(pick(row, cols.get("unit", [])))
        vendor = str(pick(row, cols.get("vendor", [])))
        reference = str(pick(row, cols.get("reference", [])))
        file_ext = str(pick(row, cols.get("external_id", [])))
        base_ext = file_ext or _content_key(source, [wdate, phase, resource])

        # ---- labour with straight/overtime/double-time splitting ----
        if kind == "time":
            file_rate = parse_num(pick(row, cols.get("cost_rate", [])))
            base_rate = file_rate or _lookup_cost_rate(db, project_id, "L", class_name)
            basis = "actual" if file_rate else "estimated"  # timesheet hours w/o cost = estimated
            splits = _labour_splits(row, cols)
            if not any(h > 0 for _, h in splits):
                skipped += 1
                continue
            for rt, hours in splits:
                if hours <= 0:
                    continue
                rate = round(base_rate * RATE_MULT.get(rt, 1.0), 4)
                ext = f"{base_ext}|{rt}"
                if ext in existing:
                    skipped += 1
                    continue
                existing.add(ext)
                db.add(CostEntry(
                    project_id=project_id, batch_id=batch.id, category="L", rate_type=rt,
                    cost_basis=basis, source=source, work_date=wdate, phase_code=phase,
                    description=desc, resource=resource, class_name=class_name, quantity=hours,
                    unit="hr", cost_rate=rate, cost_amount=round(hours * rate, 2),
                    reference=reference, external_id=ext, billable=True,
                ))
                made += 1
            continue

        # ---- Spectrum labour ACTUALS (cost-only; reconciles the estimate) ----
        if kind == "labour_actual":
            qty = parse_num(pick(row, cols.get("quantity", [])))
            amount = parse_num(pick(row, cols.get("cost_amount", [])))
            ext = f"{base_ext}|LA-ACT"
            if ext in existing:
                skipped += 1
                continue
            if amount == 0 and qty == 0:
                skipped += 1
                continue
            existing.add(ext)
            db.add(CostEntry(
                project_id=project_id, batch_id=batch.id, category="L", rate_type="ST",
                cost_basis="actual", source=source, work_date=wdate, phase_code=phase,
                description=desc, resource=resource, class_name=class_name, quantity=qty, unit="hr",
                cost_rate=round(amount / qty, 4) if qty else 0.0, cost_amount=amount,
                reference=reference, external_id=ext, billable=False,  # cost-only, never bills
            ))
            made += 1
            continue

        # ---- equipment / material / sub / other ----
        qty = parse_num(pick(row, cols.get("quantity", [])))
        rate = parse_num(pick(row, cols.get("cost_rate", [])))
        amount = parse_num(pick(row, cols.get("cost_amount", []))) if "cost_amount" in cols else 0.0
        basis = "actual" if (rate or amount) else "estimated"  # from file vs rate-lookup
        if rate == 0 and amount == 0 and qty:
            rate = _lookup_cost_rate(db, project_id, category, class_name)
        if amount == 0:
            amount = round(qty * rate, 2)
        elif rate == 0 and qty:
            rate = round(amount / qty, 4)

        ext = file_ext or _content_key(source, [wdate, phase, resource, qty, amount])
        if ext in existing:
            skipped += 1
            continue
        if not phase and not resource and not desc and qty == 0 and amount == 0:
            skipped += 1
            continue
        existing.add(ext)
        db.add(CostEntry(
            project_id=project_id, batch_id=batch.id, category=category, cost_basis=basis,
            source=source, work_date=wdate, phase_code=phase, description=desc, resource=resource,
            class_name=class_name, quantity=qty, unit=unit,
            cost_rate=rate, cost_amount=amount, vendor=vendor, reference=reference,
            external_id=ext, billable=True,
        ))
        made += 1

    # Reconcile: when labour actuals land, supersede the estimated Procore labour
    # cost for the same phase over the actuals' date range (kept for billing, dropped from cost).
    superseded = 0
    if kind == "labour_actual" and made:
        db.flush()  # session autoflush is off — make the new actual rows visible to the query below
        rng = (db.query(CostEntry.phase_code, func.min(CostEntry.work_date), func.max(CostEntry.work_date))
               .filter(CostEntry.batch_id == batch.id).group_by(CostEntry.phase_code).all())
        for phase, dmin, dmax in rng:
            q = db.query(CostEntry).filter(
                CostEntry.project_id == project_id, CostEntry.category == "L",
                CostEntry.cost_basis == "estimated", CostEntry.billable.is_(True),
                CostEntry.superseded.is_(False), CostEntry.phase_code == phase)
            if dmin:
                q = q.filter(CostEntry.work_date >= dmin)
            if dmax:
                q = q.filter(CostEntry.work_date <= dmax)
            superseded += q.update({CostEntry.superseded: True}, synchronize_session=False)

    batch.row_count = made
    batch.skipped = skipped
    batch.notes = f"{made} imported, {skipped} skipped/duplicate"
    if superseded:
        batch.notes += f"; {superseded} estimated labour line(s) superseded by actuals"
    db.commit()
    db.refresh(batch)
    return batch


def _category_for(kind: str, row: dict, cols: dict) -> str:
    if kind == "time":
        return "L"
    if kind == "equipment":
        return "E"
    # material-ish: honour an explicit category column if present (Spectrum/generic)
    if "category" in cols:
        raw = str(pick(row, cols["category"])).strip().lower()
        if raw:
            return cm.SPECTRUM_CATEGORY.get(raw, raw[:1].upper() if raw[:1].upper() in "LMESO" else "M")
    return "M"
