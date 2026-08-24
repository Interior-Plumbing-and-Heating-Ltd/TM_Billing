"""Resource Planning sheets in and out of Excel — reading side.

Self-contained on purpose. It carries its own CSV/XLSX reader, its own date and
number parsing, and its own column map, so that dropping the Resource Planning
tool into Flo Connect needs no edit to `ingest/readers.py` or
`ingest/column_maps.py`. The reader adds one thing the shared one doesn't: it can
find the real header row under a branded title band, which the workbook this tool
generates has.

Two jobs, one column vocabulary:

* :func:`import_export` — read a **Procore Resource Planning list export**
  (CSV/XLSX). The path that works with no API access at all. What Procore
  exported is treated as the truth, so rows land ``synced``.

* :func:`import_roundtrip` — read back **our own** workbook after a PM has edited
  its *Push-Back* sheet. Each row is diffed against the stored row; only genuinely
  changed, pushable fields are staged (``push_state='pending'``) for review and an
  explicit confirmed push. Nothing is sent to Procore here. Note that Push-Back
  carries no shift/rotation column, so a round-trip cannot lose a rotation.

Both are import-only against the local database. Sending anything to Procore is
:func:`app.rp_client.push`, and only after a human confirms.
"""
from __future__ import annotations

import csv
import io
import json
from datetime import date, datetime
from pathlib import Path

from openpyxl import load_workbook
from sqlalchemy.orm import Session

from .models import ImportBatch, Project
from .rp_models import Assignment, ResourcePerson


def read_rows(path: str | Path, sheet: str | None = None,
              header_contains: list[str] | None = None) -> list[dict]:
    """Return list of {header: value} dicts from a .csv/.xlsx/.xlsm file.

    First non-empty row is treated as the header. Header names are stripped.

    `header_contains` names columns that the real header row must contain — use
    it for sheets that open with a title/logo band above the table (an IPH
    branded workbook does), so the title line isn't mistaken for the header.
    """
    path = Path(path)
    ext = path.suffix.lower()
    if ext in (".xlsx", ".xlsm", ".xltx"):
        return _read_xlsx(path, sheet, header_contains)
    return _read_csv(path, header_contains)


def _has_all(cells: list[str], needed: list[str]) -> bool:
    lowered = {c.strip().lower() for c in cells if c}
    return all(n.strip().lower() in lowered for n in needed)


def _header_index(raw: list[list], header_contains: list[str] | None):
    """Index of the header row in a list of raw rows, or None if there isn't one."""
    for i, row in enumerate(raw):
        if not any(str(c).strip() for c in row):
            continue
        cells = [str(c).strip() for c in row]
        if header_contains and not _has_all(cells, header_contains):
            continue
        return i
    return None


def _read_csv(path: Path, header_contains: list[str] | None = None) -> list[dict]:
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        sample = f.read()
    # sniff delimiter, fall back to comma
    try:
        dialect = csv.Sniffer().sniff(sample.splitlines()[0] if sample else ",", delimiters=",;\t|")
    except Exception:
        dialect = csv.excel
    raw = list(csv.reader(io.StringIO(sample), dialect=dialect))
    start = _header_index(raw, header_contains)
    if start is None:
        return []
    headers = [str(c).strip() for c in raw[start]]
    rows = []
    for r in raw[start + 1:]:
        if not any(str(c).strip() for c in r):
            continue
        rows.append({headers[i]: (r[i].strip() if isinstance(r[i], str) else r[i])
                     for i in range(min(len(headers), len(r)))})
    return rows


def _read_xlsx(path: Path, sheet: str | None,
               header_contains: list[str] | None = None) -> list[dict]:
    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb[sheet] if sheet else wb.active
    it = ws.iter_rows(values_only=True)
    headers: list[str] = []
    for row in it:
        if not row or not any(c is not None and str(c).strip() for c in row):
            continue
        cells = [str(c).strip() if c is not None else "" for c in row]
        if header_contains and not _has_all(cells, header_contains):
            continue          # a title/subtitle band above the real header
        headers = cells
        break
    rows = []
    for row in it:
        if row is None or all(c is None or str(c).strip() == "" for c in row):
            continue
        rows.append({headers[i]: row[i] for i in range(min(len(headers), len(row)))})
    wb.close()
    return rows


def parse_date(value) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    s = str(value).strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y", "%m/%d/%y", "%Y/%m/%d",
                "%b %d, %Y", "%d-%b-%Y", "%m-%d-%Y", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def parse_num(value) -> float:
    if value is None or value == "":
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip().replace("$", "").replace(",", "")
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()").replace("%", "")
    try:
        n = float(s)
    except ValueError:
        return 0.0
    return -n if neg else n


def pick(row: dict, candidates: list[str]) -> str:
    """Case-insensitive header lookup. Returns first matching value as str ('' if none)."""
    lowered = {str(k).strip().lower(): v for k, v in row.items()}
    for cand in candidates:
        v = lowered.get(cand.strip().lower())
        if v is not None and str(v).strip() != "":
            return str(v).strip() if isinstance(v, str) else v
    return ""


# Header variants seen on a Procore Resource Planning list export. Matched
# case-insensitively; add variants here if an export names a column differently.
RP_COLUMNS: dict[str, list[str]] = {
    "external_id": ["ID", "Assignment ID", "Request ID", "Record ID"],
    "kind": ["Type", "Record Type", "Assignment Type", "Assignment/Request"],
    "project_name": ["Project", "Project Name", "Job", "Job Name"],
    "project_number": ["Project Number", "Project #", "Job Number", "Job #", "Number"],
    "procore_project_id": ["Procore Project ID", "Project ID"],
    "person_name": ["Person", "Name", "Resource", "Employee", "Assigned To",
                    "Worker", "Full Name"],
    "person_external_id": ["Person ID", "Resource ID", "Employee ID"],
    "employee_number": ["Employee Number", "Payroll ID", "Employee No"],
    "job_title": ["Job Title", "Position", "Classification", "Role", "Craft", "Title"],
    "trade_group": ["Group", "Groups", "Trade", "Category", "Team"],
    "status": ["Status", "Assignment Status", "Request Status"],
    "start_date": ["Start Date", "Start", "From", "Starts", "Start Day"],
    "end_date": ["End Date", "End", "To", "Ends", "End Day"],
    "hours_per_day": ["Hours Per Day", "Hours/Day", "Daily Hours", "Hours"],
    "percent_allocation": ["Percent Allocation", "Allocation", "% Allocation",
                           "Percent", "Allocation %"],
    "workers": ["Quantity", "Qty", "Workers", "# Workers", "Requested",
                "Number of Workers"],
    "notes": ["Notes", "Note", "Comment", "Comments", "Description"],
}


# Fields a PM may edit in the workbook and push back to Procore.
EDITABLE = ("person_name", "job_title", "status", "start_date", "end_date",
            "hours_per_day", "percent_allocation", "workers", "notes")

_KIND_TEXT = {
    "assignment": "assignment", "assigned": "assignment", "a": "assignment",
    "request": "request", "requested": "request", "r": "request",
    "open request": "request", "resource request": "request",
}


def _kind_of(value, default: str = "assignment") -> str:
    return _KIND_TEXT.get(str(value or "").strip().lower(), default)


def _norm(v):
    """Comparable form of a field value, so 8 vs 8.0 vs ' 8 ' aren't 'changes'."""
    if isinstance(v, float):
        return round(v, 4)
    if isinstance(v, date):
        return v.isoformat()
    if v is None:
        return ""
    return str(v).strip()


def _work_days_ok(a: Assignment) -> str:
    return a.work_days if (a.work_days and len(a.work_days) == 7) else "1111100"


def _upsert_person(db: Session, by_name: dict, by_ext: dict, name: str, ext: str,
                   job_title: str, group: str, emp_no: str) -> ResourcePerson | None:
    """Find or create the ResourcePerson behind an imported row.

    Keyed on Procore's person id when the export carries one, else on the name.
    Only planning fields are stored — no contact, pay or performance data.
    """
    name = (name or "").strip()
    if not name:
        return None
    p = (by_ext.get(ext) if ext else None) or by_name.get(name.lower())
    if p is None:
        p = ResourcePerson(external_id=ext, name=name, source="excel")
        db.add(p)
        db.flush()
        by_name[name.lower()] = p
        if ext:
            by_ext[ext] = p
    if ext and not p.external_id:
        p.external_id = ext
        by_ext[ext] = p
    p.name = name or p.name
    p.job_title = job_title or p.job_title
    p.trade_group = group or p.trade_group
    p.employee_number = emp_no or p.employee_number
    p.synced_at = datetime.utcnow()
    return p


# --------------------------------------------------------------------------- #
# 1. Procore Resource Planning export -> local rows
# --------------------------------------------------------------------------- #
def import_export(db: Session, path, imported_by: str = "", default_kind: str = "assignment",
                  source_name: str = "procore_resource_planning") -> ImportBatch:
    """Load a Procore Resource Planning assignments/requests export.

    Matches existing rows on Procore's row id when the export carries one,
    otherwise on (kind, job, person, start date) so re-importing a refreshed
    export updates rather than duplicates. A row a PM has edited locally and not
    yet pushed is left alone.
    """
    cols = RP_COLUMNS
    rows = read_rows(path)
    batch = ImportBatch(source=source_name, kind="assignment",
                        filename=getattr(path, "name", str(path)),
                        imported_by=imported_by, status="ok")
    db.add(batch)
    db.flush()

    projects = {(p.procore_project_id or "").strip(): p for p in db.query(Project).all()
                if (p.procore_project_id or "").strip()}
    by_number = {(p.number or "").strip().lower(): p for p in db.query(Project).all() if p.number}
    people_by_name = {(p.name or "").strip().lower(): p for p in db.query(ResourcePerson).all()}
    people_by_ext = {p.external_id: p for p in db.query(ResourcePerson).all() if p.external_id}
    existing = db.query(Assignment).all()
    by_ext = {(a.kind, a.external_id): a for a in existing if a.external_id}
    by_shape: dict[tuple, Assignment] = {}
    for a in existing:
        by_shape.setdefault(
            (a.kind, (a.project_number or a.procore_project_id or "").lower(),
             (a.person_name or a.job_title or "").lower(),
             a.start_date.isoformat() if a.start_date else ""), a)

    made = updated = held = skipped = 0
    problems: list[str] = []

    def g(row, field):
        return pick(row, cols.get(field, [field]))

    for i, row in enumerate(rows, start=2):
        kind = _kind_of(g(row, "kind"), default_kind)
        ext = str(g(row, "external_id") or "").strip()
        person_name = str(g(row, "person_name") or "").strip()
        job_title = str(g(row, "job_title") or "").strip()
        pnum = str(g(row, "project_number") or "").strip()
        pname = str(g(row, "project_name") or "").strip()
        ppid = str(g(row, "procore_project_id") or "").strip()
        start = parse_date(g(row, "start_date"))
        end = parse_date(g(row, "end_date"))

        if not (person_name or job_title) or not (pnum or pname or ppid):
            skipped += 1
            if len(problems) < 12:
                problems.append(f"row {i}: needs a person or job title, and a project")
            continue
        if start and end and end < start:
            skipped += 1
            if len(problems) < 12:
                problems.append(f"row {i}: end date {end} is before start date {start}")
            continue

        a = by_ext.get((kind, ext)) if ext else None
        if a is None:
            a = by_shape.get((kind, (pnum or ppid).lower(),
                              (person_name or job_title).lower(),
                              start.isoformat() if start else ""))
        if a is not None and a.push_state == "pending":
            held += 1
            continue

        new = a is None
        if new:
            a = Assignment(kind=kind, external_id=ext)
            db.add(a)

        proj = projects.get(ppid) or by_number.get(pnum.lower())
        a.external_id = ext or a.external_id
        a.procore_project_id = ppid or (proj.procore_project_id if proj else a.procore_project_id)
        a.project_number = pnum or (proj.number if proj else a.project_number)
        a.project_name = pname or (proj.name if proj else a.project_name)
        a.project_id = proj.id if proj else None
        a.person_name = person_name
        a.person_external_id = (str(g(row, "person_external_id") or "").strip()
                                or a.person_external_id)
        # In drop-in mode there is no /people pull, so the export is also where the
        # people list comes from — without it the workbook's Person dropdown is
        # empty and a reassignment has no person id to send back.
        person = _upsert_person(db, people_by_name, people_by_ext, person_name,
                                str(g(row, "person_external_id") or "").strip(),
                                job_title, str(g(row, "trade_group") or "").strip(),
                                str(g(row, "employee_number") or "").strip())
        a.person_id = person.id if person else None
        a.job_title = job_title or (person.job_title if person else "")
        a.trade_group = str(g(row, "trade_group") or "").strip() or (person.trade_group if person else "")
        a.status = str(g(row, "status") or "").strip() or a.status
        a.start_date, a.end_date = start, end
        a.hours_per_day = parse_num(g(row, "hours_per_day")) or 8.0
        a.percent_allocation = parse_num(g(row, "percent_allocation")) or 100.0
        a.workers = int(parse_num(g(row, "workers")) or 1) or 1
        a.notes = str(g(row, "notes") or "").strip()
        a.work_days = _work_days_ok(a)
        a.source = "excel"
        # An export IS Procore's current state — nothing to push back from it.
        a.push_state = "synced" if ext else "local"
        a.push_action, a.push_diff, a.push_error = "", "", ""
        a.synced_at = datetime.utcnow()
        if new:
            made += 1
            if ext:
                by_ext[(kind, ext)] = a
        else:
            updated += 1

    notes = f"{made} new, {updated} updated"
    if held:
        notes += f", {held} held (edited locally, not yet pushed)"
    if skipped:
        notes += f", {skipped} skipped"
    if problems:
        notes += " — " + "; ".join(problems)
    batch.row_count, batch.skipped, batch.notes = made + updated, skipped, notes
    batch.status = "warn" if skipped else "ok"
    db.commit()
    return batch


# --------------------------------------------------------------------------- #
# 2. Our workbook's Push-Back sheet -> staged changes
# --------------------------------------------------------------------------- #
# Push-Back sheet headers -> assignment fields. Kept verbose because PMs read them.
SHEET_COLUMNS = {
    "row_id": ["Row ID", "RowID", "Local ID"],
    "external_id": ["Procore ID", "External ID", "Assignment ID"],
    "kind": ["Type", "Kind"],
    "project_number": ["Job #", "Project #", "Project Number", "Job Number"],
    "project_name": ["Job", "Project", "Project Name"],
    "procore_project_id": ["Procore Project ID"],
    "person_name": ["Person", "Name", "Assigned To"],
    "job_title": ["Job Title", "Classification", "Position"],
    "trade_group": ["Group", "Trade"],
    "status": ["Status"],
    "start_date": ["Start", "Start Date"],
    "end_date": ["End", "End Date"],
    "hours_per_day": ["Hrs/Day", "Hours Per Day", "Hours/Day"],
    "percent_allocation": ["% Alloc", "Percent Allocation", "Allocation %"],
    "workers": ["Workers", "Qty", "Quantity"],
    "notes": ["Notes", "Note"],
    "action": ["Action", "Push?", "Change"],
}


def import_roundtrip(db: Session, path, imported_by: str = "",
                     sheet: str = "Push-Back") -> dict:
    """Read the edited Push-Back sheet and stage what changed.

    Returns a review summary: ``{"updates": [...], "creates": [...],
    "unchanged": n, "problems": [...]}``. Rows are only marked ``pending`` —
    nothing reaches Procore until a human confirms the push.

    A row with no Row ID is a **new** manpower need the PM typed in; it is
    created locally and staged as a ``create``.
    """
    # The Push-Back sheet opens with a branded title band, so the header row has
    # to be found by its columns, not by "first non-empty row".
    marker = ["Row ID", "Person", "Start"]
    try:
        rows = read_rows(path, sheet=sheet, header_contains=marker)
    except KeyError:
        rows = read_rows(path, header_contains=marker)  # tab renamed / single-sheet file

    people_by_name = {(p.name or "").strip().lower(): p for p in db.query(ResourcePerson).all()}
    projects = db.query(Project).all()
    by_ppid = {(p.procore_project_id or "").strip(): p for p in projects if (p.procore_project_id or "").strip()}
    by_number = {(p.number or "").strip().lower(): p for p in projects if p.number}

    out: dict = {"updates": [], "creates": [], "unchanged": 0, "problems": [],
                 "skipped": 0, "sheet": sheet}

    def g(row, field):
        return pick(row, SHEET_COLUMNS.get(field, [field]))

    for i, row in enumerate(rows, start=2):
        # An explicit "no"/"skip" in the Action column takes the row out of play.
        action_cell = str(g(row, "action") or "").strip().lower()
        if action_cell in ("no", "skip", "ignore", "hold", "x"):
            out["skipped"] += 1
            continue

        rid = str(g(row, "row_id") or "").strip()
        person_name = str(g(row, "person_name") or "").strip()
        job_title = str(g(row, "job_title") or "").strip()
        start = parse_date(g(row, "start_date"))
        end = parse_date(g(row, "end_date"))
        hpd = parse_num(g(row, "hours_per_day"))
        pct = parse_num(g(row, "percent_allocation"))
        workers = int(parse_num(g(row, "workers")) or 0)
        status = str(g(row, "status") or "").strip()
        notes = str(g(row, "notes") or "").strip()

        # ---- validation the PM sees before anything is staged --------------
        bad = []
        if start and end and end < start:
            bad.append(f"end date {end} is before start {start}")
        if hpd and not (0 < hpd <= 24):
            bad.append(f"hours/day {hpd:g} is outside 0–24")
        if pct and not (0 < pct <= 100):
            bad.append(f"% allocation {pct:g} is outside 0–100")
        if bad:
            out["problems"].append(f"row {i}: " + "; ".join(bad))
            continue

        if not rid:
            # ------- brand-new manpower need typed into the sheet ----------
            if not (person_name or job_title):
                if any(str(v or "").strip() for v in row.values()):
                    out["problems"].append(f"row {i}: new row needs a person or a job title")
                continue
            pnum = str(g(row, "project_number") or "").strip()
            ppid = str(g(row, "procore_project_id") or "").strip()
            proj = by_ppid.get(ppid) or by_number.get(pnum.lower())
            if not (ppid or proj):
                out["problems"].append(
                    f"row {i}: new row for job '{pnum or g(row, 'project_name')}' — no Procore "
                    "project id, so it can't be created in Procore")
                continue
            if not start:
                out["problems"].append(f"row {i}: new row needs a start date")
                continue
            person = people_by_name.get(person_name.lower()) if person_name else None
            a = Assignment(
                kind=_kind_of(g(row, "kind"), "request" if not person_name else "assignment"),
                external_id="",
                procore_project_id=ppid or (proj.procore_project_id if proj else ""),
                project_id=proj.id if proj else None,
                project_number=pnum or (proj.number if proj else ""),
                project_name=str(g(row, "project_name") or "").strip() or (proj.name if proj else ""),
                person_name=person_name,
                person_external_id=person.external_id if person else "",
                person_id=person.id if person else None,
                job_title=job_title or (person.job_title if person else ""),
                trade_group=str(g(row, "trade_group") or "").strip() or (person.trade_group if person else ""),
                status=status,
                start_date=start, end_date=end or start,
                hours_per_day=hpd or 8.0,
                percent_allocation=pct or 100.0,
                workers=max(workers, 1),
                notes=notes,
                source="excel",
                push_state="pending", push_action="create",
                edited_by=imported_by, edited_at=datetime.utcnow(),
            )
            db.add(a)
            db.flush()
            out["creates"].append({"id": a.id, "who": a.label, "job": a.job_label,
                                   "start": start.isoformat() if start else "",
                                   "end": (end or start).isoformat() if (end or start) else ""})
            continue

        # ------- an existing row: diff it -------------------------------------
        try:
            a = db.get(Assignment, int(float(rid)))
        except (TypeError, ValueError):
            # Stray text in the Row ID column (a note somebody typed under the
            # table). Only worth flagging if the row also carries real plan data.
            if person_name or job_title or start:
                out["problems"].append(
                    f"row {i}: Row ID '{str(rid)[:40]}' isn't a number — leave that column alone")
            else:
                out["skipped"] += 1
            continue
        if a is None:
            out["problems"].append(f"row {i}: Row ID {rid} no longer exists (re-export the workbook)")
            continue

        incoming = {
            "person_name": person_name,
            "job_title": job_title,
            "status": status,
            "start_date": start,
            "end_date": end,
            "hours_per_day": hpd or a.hours_per_day,
            "percent_allocation": pct or a.percent_allocation,
            "workers": workers or a.workers,
            "notes": notes,
        }
        diff = {}
        for f in EDITABLE:
            new = incoming.get(f)
            if new is None or (isinstance(new, str) and new == "" and f in ("start_date", "end_date")):
                continue
            if _norm(new) != _norm(getattr(a, f)):
                diff[f] = [_norm(getattr(a, f)), _norm(new)]

        if not diff:
            out["unchanged"] += 1
            continue

        for f in diff:
            setattr(a, f, incoming[f])
        if "person_name" in diff:
            person = people_by_name.get(person_name.lower()) if person_name else None
            a.person_id = person.id if person else None
            a.person_external_id = person.external_id if person else ""
            if not person and person_name:
                out["problems"].append(
                    f"row {i}: '{person_name}' isn't in Resource Planning people — the name will "
                    "show locally but Procore needs a matching person to reassign")
        a.push_state = "pending"
        a.push_action = "update" if a.external_id else "create"
        a.push_diff = json.dumps(diff, default=str)
        a.push_error = ""
        a.edited_by, a.edited_at = imported_by, datetime.utcnow()
        out["updates"].append({"id": a.id, "who": a.label, "job": a.job_label,
                               "changes": {k: v for k, v in diff.items()}})

    db.commit()
    return out
